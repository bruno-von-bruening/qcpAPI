import gzip
import json
import lzma
import os
from contextlib import contextmanager, nullcontext
from hashlib import file_digest
from pathlib import Path
from shutil import copy2, copyfileobj, rmtree
from uuid import UUID, uuid4

from orm_import.database_declaration import DNS_ESP_SRF, FCHK_File
from receiver.get_request import get_file, get_row
from util.sql_util import get_primary_key


@contextmanager
def registry_directory(scratch_dir, worker_id=None):
    # A resumed chain can start before its first new worker is assigned.
    name = f"worker-{UUID(str(worker_id))}" if worker_id is not None else f"resumed-chain-{uuid4()}"
    directory = Path(scratch_dir) / "worker_registries" / name
    directory.mkdir(mode=0o700, parents=True)

    # Remove only this chain's files when the client leaves the context.
    try:
        yield directory
    finally:
        rmtree(directory)


def esp_grid_directory(scratch_dir, chain):
    # Only the sampled quadrature survives between surface batches of this client.
    return registry_directory(scratch_dir) if DNS_ESP_SRF in chain else nullcontext()


def trim_esp_grids(directory, budget=1024**3):
    # All subprocesses have finished this batch. Keep recent grids within the scratch budget.
    if directory is None:
        return
    for entry in sorted(directory.iterdir(), key=lambda path: path.stat().st_mtime_ns, reverse=True):
        budget -= sum(path.stat().st_size for path in entry.iterdir())
        if budget < 0:
            rmtree(entry)


class ChainRegistry:
    """Cache records and files shared by dependent jobs in one batch."""

    def __init__(self, address, staging: Path, *, commands=None, join_kld=False, join_maps=False, density_key=None,
                 esp_grids=None):
        self.address = address
        self.staging = staging
        self.commands = commands if commands is not None else {}
        self.records = {}
        self.producer_tags = {}
        self.completed_ids = {}

        # Checkpoints move between jobs. Prefetched downloads stay in place.
        self.files = {}
        self.downloads = {}
        self.join_maps = join_maps
        self.store_map = True
        self.store_surface_density = True
        self.trial_sources = set()
        self.replay_tag = None
        self.replay_options = ()
        self.join_kld = join_kld
        self.keep_density = join_kld
        self.sampled_densities = {}
        self.esp_grids = esp_grids or Path(staging) / "esp_grids"
        self.density_key = density_key
        self.density_source = None

    def register(self, record):
        self.records[type(record), get_primary_key(record)] = record

    def register_completed(self, record):
        self.register(record)
        self.completed_ids[type(record)] = get_primary_key(record)

    def completed_record(self, model):
        if model not in self.completed_ids:
            raise LookupError(f"No completed {model.__name__} in this property chain")
        return self.records[model, self.completed_ids[model]]

    def resolve(self, model, record_id):
        # Prefer records supplied with the claim to avoid a server round trip.
        key = (model, record_id)
        if key not in self.records:
            response = get_row(self.address, model.__name__, ids=record_id)
            rows = json.loads(response["json"])["record"]
            if len(rows) != 1:
                raise LookupError(f"Expected one {model.__name__} row for {record_id}")
            record = model(**rows[0])
            if get_primary_key(record) != record_id:
                raise ValueError(f"Unexpected {model.__name__} ID for {record_id}")
            self.register(record)
        return self.records[key]

    def download(self, model, key, destination):
        # Give each consumer its own link to a prefetched file.
        source = self.downloads.get((model, key))
        if source is None:
            return Path(get_file(self.address, model.__name__, key, drop_name=str(destination)))
        path = destination.with_name(destination.name + "".join(source.suffixes))
        path.hardlink_to(source)
        return path

    def checkpoint(self, wave_function_id, directory: Path):
        """Reuse the extracted checkpoint across successive jobs on this wave function."""
        record = self.resolve(FCHK_File, wave_function_id)
        key = (FCHK_File, record.id)
        path = self.files.get(key)
        if path is None or not path.is_file():
            path = self.download(FCHK_File, record.id, directory / "partition_input")
            if path.suffix in {".gz", ".xz"}:
                opener = lzma.open if path.suffix == ".xz" else gzip.open
                extracted = path.with_suffix("")
                with opener(path, "rb") as source, extracted.open("wb") as target:
                    copyfileobj(source, target)
                path = extracted
        elif path.parent != directory:
            path = self.transfer_file(path, directory)
        self.files[key] = path
        return path

    def surface_input(self, model, key, directory):
        # Cache by parent identity across the child processes of this surface chain.
        target = self.staging / model.__name__ / str(key) if self.join_maps else directory / "inputs"
        target.mkdir(parents=True, exist_ok=True)
        if self.join_maps:
            cached = list(target.glob("input.*"))
            if cached:
                path, = cached
                return path
        if model is FCHK_File:
            path = self.checkpoint(key, target)
        else:
            path = self.download(model, key, target / model.__name__)
            # Decode legacy JSON once before the registry hands inputs to subprocesses.
            if self.join_maps and path.name.endswith((".json", ".json.xz", ".json.gz")):
                from qcp_objects.objects.surface_files import read_surface_file, write_surface_file

                path = write_surface_file(target / f"{model.__name__}.npz", read_surface_file(path))
        if self.join_maps:
            return path.rename(target / ("input" + "".join(path.suffixes)))
        return path

    def surface_output(self, directory, stem, *, temporary=False):
        # The batch owns scratch files, even when individual job directories are kept.
        if not temporary:
            return directory / (stem + ".json.xz")
        scratch = self.staging / "outputs" / directory.name
        scratch.mkdir(parents=True, exist_ok=True)
        return scratch.resolve() / (stem + ".npz")

    def series_directory(self, trial):
        # Ranks and distributed/molecular variants are scoped to this source and mesh.
        return self.staging / "series" / type(trial).__name__ / str(trial.id)

    def retain_map_output(self, model, key, path):
        # Link before the normal uploader removes the worker directory.
        target = self.staging / model / str(key)
        target.mkdir(parents=True, exist_ok=True)
        (target / ("input" + "".join(Path(path).suffixes))).hardlink_to(path)

    def esp_grid(self, checkpoint, record, sample):
        # A replaced checkpoint must invalidate the samples even if the wave function ID is unchanged.
        from fcntl import LOCK_EX, flock
        with checkpoint.open("rb") as source:
            digest = file_digest(source, "sha256").hexdigest()
        entry = self.esp_grids / f"{digest}-{record.grid_id}"
        entry.mkdir(parents=True, exist_ok=True)
        grid = entry / "grid.npz"
        key = (record.wave_function_id, record.grid_id)
        kld = entry / "kld.npz" if self.join_kld and key not in self.sampled_densities else None

        # Spawned subprocesses share scratch. Only the first consumer samples this quadrature.
        with (entry / "lock").open("a") as lock:
            flock(lock, LOCK_EX)
            if not grid.exists() or (kld and not kld.exists()):
                pending = entry / "pending.npz"
                sample(pending, kld)
                pending.replace(grid)
            os.utime(entry)

        # KLD needs atomic shells as well as the ESP arrays. Preserve the existing per-map handoff.
        if kld:
            (self.staging / f"density-{record.id}.npz").hardlink_to(kld)
        return grid

    def retain_esp_density(self, record):
        # A map computed from an existing checkpoint has no new samples to retain.
        sampled = self.staging / f"density-{record.id}.npz"
        if sampled.is_file():
            self.sampled_densities[record.wave_function_id, record.grid_id] = sampled
            self.density_source = "density ESP"

    @staticmethod
    def transfer_file(path, directory, *, keep_source=False):
        destination = directory / path.name
        if destination.exists():
            raise FileExistsError(destination)
        if keep_source:
            return copy2(path, destination)
        return path.rename(destination)

    def stage_density(self, wave_function_id, grid_hash, path):
        # Transfer the temporary density to the chain and discard its cache-only report.
        staged = self.transfer_file(path, self.staging)
        self.sampled_densities[wave_function_id, grid_hash] = staged
        path.with_suffix(".resources.yml").unlink(missing_ok=True)

    def density_for_kld(self, partition, grid_hash, inputs):
        return self.density_for(partition.wave_function_id, grid_hash, inputs)

    def density_for(self, wave_function_id, grid_hash, inputs):
        # Samples belong to a density and quadrature, independently of the consuming job.
        path = self.sampled_densities.get((wave_function_id, grid_hash))
        if path is None:
            return None
        checkpoint = inputs / path.name
        checkpoint.hardlink_to(path)
        return checkpoint

    def stage_files(self, *, keep_sources=False):
        # Keep inspectable inputs in their job directory while passing them to the next worker.
        for key, path in self.files.items():
            # A job that left its checkpoint staged has nothing to transfer.
            if path.parent == self.staging and path.is_file():
                continue
            self.files[key] = self.transfer_file(path, self.staging, keep_source=keep_sources)

        # Retained inputs are still omitted from the producing job's archive.
        return [path.name for path in self.files.values()] if keep_sources else []

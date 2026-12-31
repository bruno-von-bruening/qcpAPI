"""Run queued stockholder and ESP jobs sharing a wave function and integration grid."""

from pathlib import Path

import requests

from orm_import.database_declaration import DNS_ESP_SRF, FCHK_File, grid_setup
from orm_import.qcAPI_database import RecordStatus
from server_internal.get.get_ext import return_data
from util.http_util import retry_connect
from util.job_warnings import capture_job_warnings

from .registry import ChainRegistry, registry_directory


DENSITY_EVAL = "density_eval"


def claim_density(address, size, wave_ids=None, keys=None):
    # A continuation asks only for the pairs still cached by this client.
    response = retry_connect(requests.post, f"{address}/job_batch/density_eval",
                             params={"limit": size, "include_esp": True},
                             json={"keys": keys, "wave_ids": wave_ids}, timeout=60)
    response.raise_for_status()
    return [return_data(**item) for item in response.json()]


def density_key(job):
    # The server sends the evaluation wave function, including DMP checkpoint overrides.
    wave = job.sub_entries[FCHK_File.__name__].id
    return wave, job.record.grid_id or grid_setup.from_horton_grid().grid_hash


class DensityGroup:
    """Assign one private scratch directory to each simultaneous density."""

    def __init__(self, address, commands, staging, size, keep_workdir):
        self.address = address
        self.commands = commands
        self.staging = staging
        self.size = size
        self.keep_workdir = keep_workdir
        self.registries = {}

    def registry_for(self, job):
        key = density_key(job)
        if key not in self.registries:
            directory = self.staging / job.worker_id
            directory.mkdir()
            self.registries[key] = ChainRegistry(self.address, directory, commands=self.commands, join_kld=True,
                                                density_key=key)
        return self.registries[key]

    def retain(self, registry, tracker, result):
        # Preparation can fail before checkout. Keep staged inputs across that failure.
        if result.record.status != RecordStatus.succeeded:
            registry.files = {key: path for key, path in registry.files.items()
                              if path.parent == registry.staging and path.is_file()}
            return

        # Preserve the input checkpoint before the uploader removes the work directory.
        tracker.archive_exclusions.extend(registry.stage_files(keep_sources=self.keep_workdir))
        if path := result.run_data.files.get("density"):
            registry.stage_density(*registry.density_key, Path(path))
            registry.density_source = tracker.record_type.__name__
        elif isinstance(result.record, DNS_ESP_SRF):
            # An ESP can be the first job if a fit becomes ready later or needs a retry.
            registry.retain_esp_density(result.record)


def density_batches(address, commands, settings, size, record_ids, keep_workdir):
    # Different pairs may run concurrently. Never prepare two consumers of one density at once.
    wave_ids = None if record_ids == ["all"] else record_ids
    while True:
        with capture_job_warnings() as messages:
            jobs = claim_density(address, size, wave_ids)
        if not jobs:
            return

        # Upload each round before looking for newly eligible KLD jobs.
        with registry_directory(settings.scratch_dir) as staging:
            group = DensityGroup(address, commands, staging, size, keep_workdir)
            while jobs:
                yield jobs, group, messages
                with capture_job_warnings() as messages:
                    jobs = claim_density(address, size, keys=list(group.registries))

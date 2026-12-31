from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from orm_import.database_declaration import DNS_ESP_SRF, FCHK_File
from orm_import.qcAPI_database import RecordStatus
from server_external.client.density import DensityGroup
from server_external.client.registry import ChainRegistry, esp_grid_directory, registry_directory, trim_esp_grids


@pytest.mark.parametrize("keep", [False, True])
def test_repeated_checkpoint_staging(tmp_path, keep):
    # A later job can leave its checkpoint in the registry.
    source = tmp_path / "partition_input.fchk"
    source.write_bytes(b"checkpoint")
    key = (FCHK_File, "wave")
    with registry_directory(tmp_path) as staging:
        registry = ChainRegistry("unused", staging)
        registry.files[key] = source
        registry.stage_files(keep_sources=keep)
        registry.stage_files(keep_sources=keep)
        assert registry.files[key].read_bytes() == b"checkpoint"
        assert source.exists() == keep

        # A different input with the same basename must still be rejected.
        source.write_bytes(b"other")
        registry.files[key] = source
        with pytest.raises(FileExistsError):
            registry.stage_files(keep_sources=keep)
        assert (staging / source.name).read_bytes() == b"checkpoint"


@pytest.mark.parametrize("claimed", [False, True])
def test_density_checkpoint_after_failed_job(tmp_path, claimed):
    # Prime the registry with the first successful job's checkpoint.
    group = DensityGroup("unused", {}, tmp_path, 1, False)
    key = FCHK_File, "wave"
    source = tmp_path / "download.fchk"
    source.write_bytes(b"checkpoint")
    with registry_directory(tmp_path) as staging:
        registry = ChainRegistry("unused", staging)
        registry.records[key] = SimpleNamespace(id="wave")
        registry.downloads[key] = source
        registry.checkpoint("wave", tmp_path)
        registry.stage_files()

        # Preparation can fail before or after taking the staged file.
        if claimed:
            registry.checkpoint("wave", tmp_path).unlink()
        failure = SimpleNamespace(record=SimpleNamespace(status=RecordStatus.failed))
        group.retain(registry, None, failure)

        # The next job must be able to return its input to the same registry.
        registry.checkpoint("wave", tmp_path)
        registry.stage_files()
        assert registry.files[key].read_bytes() == b"checkpoint"


def test_grid_reused_between_surface_batches(tmp_path):
    # Each batch gets a fresh registry, even for the same checkpoint and grid.
    checkpoint = tmp_path / "input.fchk"
    checkpoint.write_bytes(b"first")
    calls = []

    def sample(grid, kld):
        calls.append(grid)
        grid.write_bytes(checkpoint.read_bytes())
        kld.write_bytes(b"atomic shells")

    with esp_grid_directory(tmp_path, [DNS_ESP_SRF]) as grids:
        for key, grid_id in enumerate(("a", "a", "b", "a"), start=1):
            with registry_directory(tmp_path) as batch:
                registry = ChainRegistry("unused", batch, join_kld=True, esp_grids=grids)
                if key == 4:
                    checkpoint.write_bytes(b"replacement")
                record = SimpleNamespace(id=key, grid_id=grid_id, wave_function_id="wave")
                path = registry.esp_grid(checkpoint, record, sample)
                assert path.read_bytes() == checkpoint.read_bytes()
                assert (batch / f"density-{key}.npz").read_bytes() == b"atomic shells"
            trim_esp_grids(grids)

        # A new grid or replacement checkpoint must trigger another evaluation.
        assert len(calls) == 3
        trim_esp_grids(grids, budget=0)
        assert not list(grids.iterdir())
    assert not grids.exists()


def test_concurrent_maps_share_one_grid(tmp_path):
    checkpoint = tmp_path / "input.fchk"
    checkpoint.write_bytes(b"wave function")
    start = Barrier(2)
    calls = []

    def sample(grid, kld):
        assert kld is None
        calls.append(grid)
        grid.write_bytes(b"complete")

    def evaluate(key):
        # Independent registries mimic workers with no shared Python objects.
        registry = ChainRegistry("unused", tmp_path)
        start.wait(timeout=5)
        row = SimpleNamespace(id=key, grid_id="a", wave_function_id="wave")
        return registry.esp_grid(checkpoint, row, sample).read_bytes()

    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(evaluate, [1, 2])) == [b"complete", b"complete"]
    assert len(calls) == 1


def test_failed_sampling_is_retried(tmp_path):
    checkpoint = tmp_path / "input.fchk"
    checkpoint.write_bytes(b"wave function")
    registry = ChainRegistry("unused", tmp_path)
    row = SimpleNamespace(id=1, grid_id="a", wave_function_id="wave")

    def fail(grid, kld):
        grid.write_bytes(b"incomplete")
        raise ValueError("sampling failed")

    with pytest.raises(ValueError, match="sampling failed"):
        registry.esp_grid(checkpoint, row, fail)
    path = registry.esp_grid(checkpoint, row, lambda grid, kld: grid.write_bytes(b"complete"))
    assert path.read_bytes() == b"complete"

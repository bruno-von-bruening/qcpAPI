from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from orm_import.database_declaration import DNS_ESP_SRF
from server_external.client.registry import ChainRegistry, esp_grid_directory, registry_directory, trim_esp_grids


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

import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from qcp_objects.objects.properties import geometry

from orm_import.database_declaration import ElectrostaticPartitioning
from orm_import.qcAPI_database import RecordStatus
from run_routines.part import run_partitioning_camcasp as runner
from run_routines.part.run_partitioning import read_distributed_moments
from util.producers import PartitionMethod


def test_compact_gdma_restores_checkpoint_sites(tmp_path):
    # GDMA classifies the slightly off-axis carbonyl sulfide in job 1731 as linear.
    xyz = [[0, -0.0000051215, 1.9582030179], [0, -0.0000138767, -3.1715794178],
           [0, 0.0000321595, -0.9931021572]]
    sites = geometry(atom_types=["S", "O", "C"], coordinates=xyz, length_units="BOHR")
    path = tmp_path / "DMA_Z0_L5.mom"
    blocks = [f"{element}_01 {z:.8f} Rank 5\n 1\n 2\n 3\n 4\n 5\n 6\n"
              for element, (_, _, z) in zip(sites.atom_types, xyz)]
    path.write_text("! dma\n\n" + "\n".join(blocks))
    result = read_distributed_moments(path, 1731, site_geometry=sites)

    # Keep the original z values from the punch, restoring only the missing columns.
    expected = np.array(xyz)
    expected[:, 2] = expected[:, 2].round(8)
    np.testing.assert_array_equal(result.site_coordinates, expected)
    assert result.site_types == ["S", "O", "C"]
    assert result.ranks == list(range(6))
    moments = np.zeros((3, 36))
    moments[:, np.arange(6) ** 2] = np.arange(1, 7)
    np.testing.assert_array_equal(json.loads(result.multipoles), moments)


@pytest.mark.parametrize("compact,offset,z", [
    (True, 1e-3, 1.0),     # The checkpoint is outside GDMA's linearity criterion.
    (True, 1e-5, 1.001),   # A compact file still specifies z.
    (False, 1e-5, 1.0),    # An explicit zero in the full format must be respected.
])
def test_gdma_rejects_site_mismatch(tmp_path, compact, offset, z):
    sites = geometry(atom_types=["H", "H"], coordinates=[[0, 0, -1], [offset, 0, z]], length_units="BOHR")
    path = tmp_path / "DMA_Z0_L5.mom"
    prefix = "" if compact else "0 0 "
    path.write_text(f"H_01 {prefix}-1 Rank 0\n 0\n\nH_02 {prefix}1 Rank 0\n 0\n\n")
    with pytest.raises(ValueError, match="checkpoint"):
        read_distributed_moments(path, 1731, site_geometry=sites)


def test_gdma_failure_keeps_reader_cause(tmp_path, monkeypatch):
    # Simulate the wrapped error from the pinned reader after a successful CamCASP run.
    def read_moments(path, *args, **kwargs):
        try:
            raise Exception("Atom lines not found")
        except Exception as cause:
            raise Exception(f"Cannot read data from {path}:") from cause

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner, "worker_example", lambda *args, **kwargs: {})
    monkeypatch.setattr(runner, "partition_input", lambda *args, **kwargs: {"multipoles": {}})
    monkeypatch.setattr(runner, "run_shell_command", lambda *args, **kwargs: None)
    monkeypatch.setattr(runner, "geometry", lambda path: None)
    monkeypatch.setattr(runner, "read_distributed_moments", read_moments)
    Path("camcasp.err").write_text("Original stderr\n")
    Path("STORAGE_partition_input_dma.yaml").write_text(
        "timings: {}\nresource_usage: {}\nfiles: {multipoles: DMA_Z0_L5.mom}\n"
    )

    # The summary must explain the failure and the archive must retain both exceptions.
    errors = []
    tracker = SimpleNamespace(working_dir=str(tmp_path), num_threads=1, add_error=errors.append)
    record = ElectrostaticPartitioning(id=1731, method=PartitionMethod.GDMA, wave_function_id="wfn", code_tag="cam@1")
    _, result = runner.run_camcasp("python", "driver", tracker, record,
                                   checkpoint=Path("partition_input.fchk"), wfn=None, grid=None)
    assert result.record.status == RecordStatus.failed
    assert not result.sub_entries and not result.files_for_entries
    assert errors[0].endswith("DMA_Z0_L5.mom: Atom lines not found")
    log = Path("camcasp.err").read_text()
    assert log.startswith("Original stderr\n") and "Atom lines not found" in log and "Cannot read data" in log

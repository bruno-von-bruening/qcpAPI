import json
from pathlib import Path
import tarfile
from types import SimpleNamespace

import pytest

from orm_import.database_declaration import DNS_ESP_SRF, FCHK_File, Molecular_Polarizability
from orm_import.qcAPI_database import RecordStatus
from server_external.client.push_results import batch, generic


@pytest.mark.parametrize("status", [RecordStatus.succeeded, RecordStatus.failed])
def test_staged_map_archive(tmp_path, monkeypatch, status):
    # Keep an unrelated file with the same basename and a separate worker exclusion.
    work = tmp_path / "work"
    (work / "output").mkdir(parents=True)
    original = work / "output/density.json.xz"
    original.write_bytes(b"potential")
    (work / original.name).write_bytes(b"other")
    (work / "scratch").write_text("temporary")
    tracker = SimpleNamespace(working_dir=work, worker_id="worker", archive_exclusions=["scratch"])
    result = SimpleNamespace(record=DNS_ESP_SRF(id=5, status=status),
                             files_for_entries={"DNS_ESP_SRF_File": str(original.relative_to(work))})
    monkeypatch.setattr(batch, "finalize_diagnostics", lambda *args: None)
    monkeypatch.setattr(batch, "prepare_standard_results", lambda *args: {})

    # The ready marker covers the standalone payload only after a successful calculation.
    batch.UploadQueue(tmp_path).stage(tracker, result, [])
    staged = tmp_path / tracker.worker_id
    names = json.loads((staged / "ready.json").read_text())["files"]
    with tarfile.open(staged / names[0]) as bundle:
        files = {item.name.split("/", 1)[1]: bundle.extractfile(item).read() for item in bundle if item.isfile()}
    assert files.pop(original.name) == b"other"
    assert original.read_bytes() == b"potential"
    if status == RecordStatus.succeeded:
        assert not files and names[1:] == [original.name]
        assert (staged / original.name).samefile(original)
    else:
        assert files == {"output/density.json.xz": b"potential"} and len(names) == 1


def test_side_result_upload(tmp_path, monkeypatch):
    # The checkpoint belongs to a different record from the run archive.
    checkpoint = tmp_path / "side.fchk.xz"
    checkpoint.write_bytes(b"checkpoint")
    output = FCHK_File(id="wave", path_to_container="", path_in_container="", file_name=str(checkpoint))
    record = Molecular_Polarizability(id=3, status=RecordStatus.succeeded)
    tracker = SimpleNamespace(working_dir=tmp_path, worker_id="worker", server_address="unused")
    calls = []

    def upload(address, model, key, file, worker_id):
        calls.append((model.__name__, key))
        if model is FCHK_File:
            assert Path(file).read_bytes() == b"checkpoint"
        else:
            with tarfile.open(file) as bundle:
                assert not any(member.isfile() for member in bundle)

    monkeypatch.setattr(generic, "upload_file", upload)
    monkeypatch.setattr(generic, "retry_connect", lambda *args, **kwargs: SimpleNamespace(status_code=200))
    generic.push_results_generic(tracker, record, "unused", {}, files_for_entries={"FCHK_File": output},
                                 delete_local=False)
    assert calls == [("Molecular_Polarizability_Run_Files", 3), ("FCHK_File", "wave")]

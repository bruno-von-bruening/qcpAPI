from contextlib import closing
import json
import sqlite3

from fastapi.testclient import TestClient
import pytest
import requests

from qcpAPI.cli import main
from server_external.launch_server import app_setup
from util.config import qcAPI_storage_info
from util.storage_info import storage_report


def test_record_payloads_and_indexes(tmp_path):
    # Include overflow pages, internal B-tree nodes and an empty table.
    path = tmp_path / "with # and ?.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            PRAGMA page_size=512;
            CREATE TABLE samples(data BLOB);
            CREATE INDEX samples_index ON samples(data);
            CREATE TABLE empty(id INTEGER PRIMARY KEY);
            CREATE TABLE pairs(k INTEGER PRIMARY KEY, v TEXT) WITHOUT ROWID;
            INSERT INTO samples VALUES (zeroblob(10)), (zeroblob(5000));
        """)
        db.executemany("INSERT INTO pairs VALUES (?, 'abc')", [(i,) for i in range(500)])
        db.commit()
    before = path.read_bytes()
    report = storage_report(path)["database"]
    tables = {row["name"]: row for row in report["tables"]}
    assert report["total_bytes"] == len(before)
    assert report["index_bytes"] == tables["samples"]["index_bytes"] > 5000
    assert tables["samples"]["instances"] == 2
    # The SQLite header uses two bytes for the small blob and three for the large one.
    assert tables["samples"]["max_bytes"] == 5003
    assert tables["samples"]["average_bytes"] == (12 + 5003) / 2
    assert tables["pairs"]["instances"] == 500
    assert tables["empty"]["instances"] == 0
    assert tables["empty"]["max_bytes"] is tables["empty"]["average_bytes"] is None
    assert path.read_bytes() == before


@pytest.fixture
def storage(tmp_path):
    # The stored metadata intentionally differs from the current file lengths.
    root = tmp_path / "storage"
    folder = root / "files"
    folder.mkdir(parents=True)
    (folder / "a").write_bytes(b"abc")
    (folder / "b").write_bytes(b"12345")
    (folder / "alias").hardlink_to(folder / "a")
    (folder / "outside").symlink_to(tmp_path / "data.db")
    path = tmp_path / "data.db"
    with closing(sqlite3.connect(path)) as db:
        for table in ("archive", "side_result"):
            db.execute(f"CREATE TABLE {table}(path_to_container, path_in_container, file_name, size, size_unit)")
        db.executemany("INSERT INTO archive VALUES (?, 'files', ?, ?, ?)", [
            (str(root), "a", 0.5, "KB"), (str(root), "b", 1, "mb"),
            (str(root), "missing", None, None), (str(root), "outside", 0, "B"),
        ])
        db.executemany("INSERT INTO side_result VALUES (?, 'files', ?, 3, 'B')",
                       [(str(root), "a"), (str(root), "alias")])
        db.commit()
    return path, root


def test_server_storage_info(storage, capsys, monkeypatch):
    # Exercise the actual HTTP route and the CLI without starting a network listener.
    path, root = storage
    app = app_setup(path, qcAPI_storage_info(storage_root_directory=str(root)))
    with TestClient(app) as client:
        capsys.readouterr()
        monkeypatch.setattr(requests, "get", lambda url, **kwargs: client.get(url))
        main(["storage_info", "-a", "localhost:8080", "--json"])
        output = capsys.readouterr().out
    files = json.loads(output)["files"]
    assert str(root) not in output
    archive, side = files["tables"][:2]
    assert archive["references"] == 4
    assert archive["recorded"]["instances"] == 3
    assert archive["recorded"]["total_bytes"] == 1024**2 + 512
    assert archive["unavailable"] == 2
    assert side["disk"]["instances"] == 1
    assert files["disk"] == archive["disk"]
    allocated = sum((root / "files" / name).stat().st_blocks * 512 for name in ("a", "b"))
    assert files["disk"] == dict(instances=2, total_bytes=8, average_bytes=4, max_bytes=5,
                                 allocated_bytes=allocated)


def test_offline_storage_info(storage, capsys):
    path, root = storage
    args = ["storage_info", "--file", str(path)]
    main(args)
    output = capsys.readouterr().out
    assert "Recorded files" in output and "Disk sizes not checked" in output

    # A backup can be mounted in a different location.
    moved = root.rename(root.parent / "relocated")
    main([*args, "--storage-root", str(moved)])
    output = capsys.readouterr().out
    assert "On disk 8 B across 2 distinct files" in output
    assert "Unavailable" in output


def test_missing_database_is_never_created(tmp_path):
    path = tmp_path / "missing.db"
    with pytest.raises(SystemExit) as exc:
        main(["storage_info", "--file", str(path)])
    assert exc.value.code == 1
    assert not path.exists()

"""Configuration edits follow the installed worker's example."""
import pytest
import yaml

from run_routines import worker_config


def test_fresh_example_each_job(tmp_path, monkeypatch):
    # Simulate the worker changing defaults independent of the client.
    monkeypatch.chdir(tmp_path)
    calls = []

    def generate(command, **logs):
        calls.append(command)
        (tmp_path / "DMP.yml").write_text(yaml.safe_dump({
            "job": "DMP", "hardware": {"threads": None}, "job_execution": {"tile_size": 1024},
        }))

    monkeypatch.setattr(worker_config, "run_shell_command", generate)
    command = [str(tmp_path / "qcp_dens")]
    first = worker_config.density_config(command, "DMP", hardware={"threads": 4})
    second = worker_config.density_config(command, "DMP")
    assert len(calls) == 1
    assert first["hardware"]["threads"] == 4
    assert second["hardware"]["threads"] is None
    assert first["job_execution"] == second["job_execution"] == {"tile_size": 1024}

    # A renamed worker field must fail before any calculation command is run.
    with pytest.raises(ValueError, match="hardware.memory_limit"):
        worker_config.density_config(command, "DMP", hardware={"memory_limit": 1024})
    with pytest.raises(ValueError, match="job"):
        worker_config.worker_example([*command, "DMP"], "DMP.yml", job="KLD")
    assert len(calls) == 1

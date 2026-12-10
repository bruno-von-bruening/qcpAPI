"""Check local qcpAPI producer versions from the qcpAPI Conda environment."""

from pathlib import Path

from util.dependency_envo import main

if __name__ == "__main__":
    raise SystemExit(main(Path(__file__).with_name("env_setup.yaml")))

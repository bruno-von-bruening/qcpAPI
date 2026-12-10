"""Compare the configured Code executables with their reference versions."""

from pathlib import Path
import sysconfig
from warnings import warn

from server_external.client.util import DENSITY_OPERATIONS, PROPERTY_WORKERS, configured_command
from util.code_version import executable_version
from util.config import load_worker_config


def reference_config():
    # Use the checkout during development and the installed data file in a wheel.
    source = Path(__file__).resolve().parents[2] / "install" / "env_setup.yaml"
    if source.is_file():
        return source
    return Path(sysconfig.get_path("data")) / "share" / "qcpAPI" / "env_setup.yaml"


def check_dependencies(config_file, reference=None, *, model=None):
    """Check configured producers for one property, or all entries for the standalone audit."""
    entries = load_worker_config(str(config_file)).environment
    if model is not None:
        # A dedicated density worker overrides the shared qcp_dens entry for that operation.
        workers = PROPERTY_WORKERS.get(model, ())
        names = {"qcp_dens" if name in DENSITY_OPERATIONS and name not in entries else name for name in workers}
        entries = {name: entry for name, entry in entries.items() if name in names}

    if not entries:
        return []
    expected = load_worker_config(str(reference or reference_config())).environment

    # Probe the same command used to identify a producer when populating a Code row.
    issues = []
    for name, entry in entries.items():
        pin = expected.get(name, entry).expected_version
        try:
            _, actual = executable_version(configured_command(entry))
            if pin is None or actual == pin:
                continue
            detail = f"expects {pin}, found {actual}"
        except Exception as error:
            detail = f"could not check the executable ({error})"

        # Report all discrepancies so one missing environment cannot mask another.
        message = f"{name} ({entry.python_env}, {'/'.join(entry.script)}) {detail}"
        warn(message, stacklevel=2)
        issues.append(message)
    return issues


def main(reference=None):
    # The standalone audit can also check a locally configured subset of producers.
    from argparse import ArgumentParser

    reference = reference or reference_config()
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("-c", "--config", default=reference, help="Local worker or server YAML")
    args = parser.parse_args()
    return int(bool(check_dependencies(args.config, reference)))

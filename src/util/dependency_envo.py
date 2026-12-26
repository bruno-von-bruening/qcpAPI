"""Compare the configured Code executables with their reference versions."""

from util.producers import Producer
from warnings import warn

from server_external.client.util import DENSITY_OPERATIONS, PROPERTY_WORKERS, configured_command
from util.code_version import executable_version
from util.config import load_worker_config, reference_config, resolve_worker_entries


def check_dependencies(config_file, reference=None, *, model=None, workers=None):
    """Audit the selected producers, a whole property, or all configured workers."""
    if workers is None and model is None:
        entries = load_worker_config(str(config_file)).environment
    else:
        # Surface operations use the qcp_dens environment.
        if workers is None:
            workers = PROPERTY_WORKERS.get(model, ())
        names = {Producer.DENSITY if name in DENSITY_OPERATIONS else name for name in workers}
        entries = resolve_worker_entries(config_file, names)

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

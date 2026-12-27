"""Edit only fields exposed by the configured worker's example."""
from functools import lru_cache
from pathlib import Path
from shlex import join

import yaml
from qcp_global_utils.shell_processes.execution import run_shell_command


@lru_cache(maxsize=32)
def example_text(command, filename):
    # Cache pristine text per subprocess so a batch generates each example just once.
    run_shell_command(join(command), stdout_file="template.out", stderr_file="template.err")
    return Path(filename).read_text()


def worker_example(command, filename, **expected):
    # Parse a fresh copy for each job and check the worker's discriminator.
    config = yaml.safe_load(example_text(tuple(command), filename))
    if not isinstance(config, dict):
        raise ValueError(f"{filename} must contain a YAML mapping")
    for field, value in expected.items():
        if config.get(field) != value:
            raise ValueError(f"Unexpected {filename} field {field}, expected {value!r}")
    return config


def edit_config(config, changes, prefix=""):
    # Reject renamed keys and changed section layouts before invoking the calculation.
    if not isinstance(config, dict):
        raise ValueError(f"Expected worker mapping at {prefix or 'root'}")
    for key, value in changes.items():
        field = prefix + key
        if key not in config:
            raise ValueError(f"Worker example is missing {field}")
        if isinstance(config[key], dict) and isinstance(value, dict):
            edit_config(config[key], value, field + ".")
        elif isinstance(config[key], dict) != isinstance(value, dict) and None not in (config[key], value):
            raise ValueError(f"Unexpected worker configuration layout at {field}")
        else:
            config[key] = value
    return config


def density_config(command, job, **changes):
    # The dispatcher writes its example when invoked without --execute.
    config = worker_example([*command, job], job + ".yml", job=job)
    return edit_config(config, changes)


def evaluation_solution(weights, method, tracker):
    from util.producers import PartitionMethod

    # Match run_horton's Fortran moment kernel at the nonnegative quadprog boundary.
    # Work on a fresh object so the fitted coefficients in the database remain exact.
    solution = weights.to_object()
    if method != PartitionMethod.GISA:
        return solution

    rounded = []
    for site in solution.basis_expansions:
        for index, coefficient in enumerate(site.coefficients):
            if -1e-14 <= coefficient < 0:
                rounded.append(coefficient)
                site.coefficients[index] = 0.0
    if rounded:
        tracker.add_warning(f"Rounded {len(rounded)} GISA coefficients to zero for integration "
                            f"(minimum {min(rounded):.6g}).")
    return solution


def stockholder_config(command, job, tracker, grid, checkpoint, density, output, **targets):
    directory = Path(tracker.working_dir)
    hardware = {"threads": tracker.num_threads or 1}
    if tracker.memory_GB is not None:
        hardware["memory_limit"] = str(int(tracker.memory_GB * 1024**3))

    # Both jobs use the same fitted solution and checkpoint provenance.
    evaluation = dict(wave_function=str(checkpoint.relative_to(directory)),
                      density_file=str(density.relative_to(directory)) if density else None,
                      save_density=targets.pop("save_density", None))
    config = density_config(command, job, hardware=hardware, output_file=output,
                            density_evaluation=evaluation,
                            job_targets=dict(stockholder_weights="solution.json", grid=grid.to_horton_grid(), **targets))
    (directory / f"{job}.yaml").write_text(yaml.safe_dump(config, sort_keys=False))
    return config

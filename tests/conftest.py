from contextlib import contextmanager, ExitStack
from functools import lru_cache
from pathlib import Path

import pytest
import yaml

from workflow_warnings import capture_python_warnings


_timing_phases = pytest.StashKey[dict]()

collect_ignore = ["grand_test", "scratch"]


@pytest.fixture(scope="module")
def workflow_workers():
    from server_external.client import main as client
    from util import code_version

    # The installed commands stay fixed for these live workflows. Keep registration
    # and per-job identity checks, and leave the separate console scripts untouched.
    create = client.worker_pool
    pools = {}
    with ExitStack() as stack, pytest.MonkeyPatch.context() as patch:
        patch.setattr(code_version, "probe_version", lru_cache(maxsize=32)(code_version.probe_version))

        @contextmanager
        def borrow(size):
            # Reuse imports and pristine example YAML between synchronous CLI calls.
            if size not in pools:
                pools[size] = stack.enter_context(create(size))
            try:
                yield pools[size]
            except BaseException:
                # A failed block may already have terminated its pool.
                pools.pop(size).terminate()
                raise

        patch.setattr(client, "worker_pool", borrow)
        yield


def pytest_addoption(parser):
    parser.addoption("--full", action="store_true", help="Include extended scientific and workflow regression tests")
    # The grand workflow owns its client scratch until module teardown.
    parser.addoption("--inspect", action="store_true",
                     help="Keep grand workflow client intermediates in tests/grand_test/scratch after the run")


def pytest_collection_modifyitems(config, items):
    # Keep each family of dependent stages together under xdist --dist loadgroup.
    for item in items:
        if item.path.name != "test_grand_workflow.py" or item.get_closest_marker("xdist_group"):
            continue
        if "water_workflow" in item.fixturenames:
            group = "water"
        elif "shared_esp" in item.fixturenames:
            group = "surface"
        else:
            group = "hydrogen"
        item.add_marker(pytest.mark.xdist_group(group))

    # Keep worker smoke tests in the default suite and add extended cases on request.
    if config.getoption("--full"):
        return
    extended = [item for item in items if item.get_closest_marker("extended")]
    config.hook.pytest_deselected(items=extended)
    items[:] = [item for item in items if not item.get_closest_marker("extended")]


@pytest.hookimpl(wrapper=True, trylast=True)
def pytest_runtest_protocol(item, nextitem):
    # Capture setup, execution and teardown inside pytest's usual warning handling.
    if item.path == Path(__file__).with_name("test_grand_workflow.py"):
        with capture_python_warnings():
            return (yield)
    return (yield)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    if item.path != Path(__file__).with_name("test_grand_workflow.py"):
        return report

    # Keep pytest's measured durations, including failed and skipped phases.
    phases = item.stash.setdefault(_timing_phases, {})
    phases[report.when] = report
    if report.when == "teardown" and "grand_run_dir" in item.funcargs:
        path = item.funcargs["grand_run_dir"] / "timings.yml"
        if path.is_file():
            # Append a complete mapping entry so completed timings are readable during the run.
            seconds = {name: round(phase.duration, 6) for name, phase in phases.items()}
            seconds["total"] = round(sum(phase.duration for phase in phases.values()), 6)
            outcomes = {phase.outcome for phase in phases.values()}
            outcome = "failed" if "failed" in outcomes else "skipped" if "skipped" in outcomes else "passed"
            entry = {item.nodeid: {"outcome": outcome, "seconds": seconds}}
            with path.open("a") as stream:
                stream.write(yaml.safe_dump(entry, sort_keys=False))
    return report

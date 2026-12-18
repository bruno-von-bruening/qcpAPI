from pathlib import Path

import pytest
import yaml

from workflow_warnings import capture_python_warnings


_timing_phases = pytest.StashKey[dict]()

collect_ignore = ["grand_test", "scratch"]


def pytest_addoption(parser):
    parser.addoption("--full", action="store_true", help="Include extended scientific and workflow regression tests")
    # The grand workflow owns its client scratch until module teardown.
    parser.addoption("--inspect", action="store_true",
                     help="Keep grand workflow client intermediates in tests/grand_test/scratch after the run")


def pytest_collection_modifyitems(config, items):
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
    if report.when == "teardown":
        path = item.path.with_name("grand_test") / "timings.yml"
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

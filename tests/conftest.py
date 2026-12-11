from pathlib import Path

import pytest

from workflow_warnings import capture_python_warnings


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

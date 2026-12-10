from pathlib import Path

import pytest

from workflow_warnings import capture_python_warnings


collect_ignore = ["grand_test", "scratch"]


def pytest_addoption(parser):
    # The grand workflow owns its client scratch until module teardown.
    parser.addoption("--inspect", action="store_true",
                     help="Keep grand workflow client intermediates in tests/grand_test/scratch after the run")


@pytest.hookimpl(wrapper=True, trylast=True)
def pytest_runtest_protocol(item, nextitem):
    # Capture setup, execution and teardown inside pytest's usual warning handling.
    if item.path == Path(__file__).with_name("test_grand_workflow.py"):
        with capture_python_warnings():
            return (yield)
    return (yield)

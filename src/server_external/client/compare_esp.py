"""Expose the qcp_objects map comparison CLI and its producer version."""
from importlib.util import find_spec
import sys


if __name__ == "__main__":
    # Report the package imported by this worker's interpreter.
    if sys.argv[1:] == ["--version"]:
        from qcp_objects import __version__

        print("qcp_objects", __version__)
    elif find_spec("qcp_objects.cli") is not None:
        from qcp_objects.cli import main

        raise SystemExit(main(["ESP", *sys.argv[1:]]))
    else:
        from qcp_objects.exe.compare_esp import main_par

        main_par()

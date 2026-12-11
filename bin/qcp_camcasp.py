#!/usr/bin/env python3
"""Run the configured CamCASP installation with the worker environment's Python."""

from importlib.metadata import version
import os
from pathlib import Path
import sys


def main(args):
    # Identify the installed worker used to pin the Conda recipe.
    if args == ["--version"]:
        print(f"camcasp {version('run_camcasp')}")
        return

    # Keep native GDMA files and scratch under the current job directory.
    if args and args[0] in {"runcamcasp", "readfchk"}:
        root = Path(os.environ["CAMCASP"]).resolve()
        script = root / "bin" / (args[0] + ".py")
        args = args[1:]
        os.environ["CAMCASP_SCRATCH"] = str(Path.cwd())
        os.environ["PATH"] = str(root / "bin") + os.pathsep + os.environ["PATH"]
    else:
        # The other CamCASP job types use the worker environment's high-level CLI.
        script = Path(sys.executable).with_name("my_runcamcasp.py")
    os.execv(sys.executable, [sys.executable, str(script), *args])


if __name__ == "__main__":
    main(sys.argv[1:])

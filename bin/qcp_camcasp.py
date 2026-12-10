#!/usr/bin/env python3
"""Run the configured CamCASP installation with the worker environment's Python."""

import os
from pathlib import Path
import sys


def main(args):
    root = Path(os.environ["CAMCASP"]).resolve()
    if args == ["--version"]:
        # CamCASP builds its release identifier from VERSION and PATCHLEVEL.
        release = {}
        for line in (root / "VERSION").read_text().splitlines():
            key, separator, value = line.partition("=")
            if separator:
                release[key.strip()] = value.strip()
        print(f"camcasp {release['VERSION']}.{release['PATCHLEVEL']}")
        return

    # Keep native GDMA files and scratch under the current job directory.
    if args and args[0] in {"runcamcasp", "readfchk"}:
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

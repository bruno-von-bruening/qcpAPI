"""Expose the qcp_objects map comparison CLI and its producer version."""
import argparse
from importlib.util import find_spec
import sys


if __name__ == "__main__":
    # Report the package imported by this worker's interpreter.
    if sys.argv[1:] == ["--version"]:
        from qcp_objects import __version__

        print("qcp_objects", __version__)
    elif "--surface" in sys.argv:
        from qcp_objects.objects.grids import interaction_map, TriangulatedSurface
        from qcp_global_utils.environment.file_handling import load_json_or_yaml

        # Resolve compact maps against their shared mesh, checking the vertex, triangle, and weight hashes.
        parser = argparse.ArgumentParser()
        for flag in ("--surface", "--trial", "--ref", "-o"):
            parser.add_argument(flag, required=True)
        args = parser.parse_args()
        mesh = TriangulatedSurface(args.surface)

        def read_map(path):
            data = load_json_or_yaml(path)
            if "vertices" in data:
                return interaction_map(data)
            return interaction_map.from_values_file(path, mesh)

        read_map(args.trial).sub(read_map(args.ref)).to_values_file(args.o)
    elif find_spec("qcp_objects.cli") is not None:
        from qcp_objects.cli import main

        raise SystemExit(main(["ESP", *sys.argv[1:]]))
    else:
        from qcp_objects.exe.compare_esp import main_par

        main_par()

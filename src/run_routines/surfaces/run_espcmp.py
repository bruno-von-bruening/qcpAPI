"""Expose the qcp_objects map comparison CLI and its producer version."""
import argparse
from importlib.util import find_spec
from pathlib import Path
import sys


def compare_esp(surface, trial, reference, output, statistics=None):
    from qcp_global_utils.environment.file_handling import load_json_or_yaml
    from qcp_objects.objects.grids import interaction_map, TriangulatedSurface

    # Resolve both compact maps against the same mesh.
    mesh = TriangulatedSurface(surface)

    def read_map(path):
        data = load_json_or_yaml(path)
        if "vertices" in data:
            mapped = interaction_map(data)
            mesh._verify_hashes(mapped.model_dump(include={"grid_points_sha256", "triangles_sha256", "weights_sha256"}))
            return mapped
        return interaction_map.from_values_file(path, mesh)

    # Subtraction also computes the weighted statistics.
    difference = read_map(trial).sub(read_map(reference))
    difference.to_values_file(output)
    if statistics is not None:
        Path(statistics).write_text(difference.statistics.model_dump_json())


if __name__ == "__main__":
    # Report the package imported by this worker's interpreter.
    if sys.argv[1:] == ["--version"]:
        from qcp_objects import __version__

        print("qcp_objects", __version__)
    elif "--surface" in sys.argv:
        parser = argparse.ArgumentParser()
        for flag in ("--surface", "--trial", "--ref", "-o"):
            parser.add_argument(flag, required=True)
        parser.add_argument("--statistics")
        args = parser.parse_args()
        compare_esp(args.surface, args.trial, args.ref, args.o, args.statistics)
    elif find_spec("qcp_objects.cli") is not None:
        from qcp_objects.cli import main

        raise SystemExit(main(["ESP", *sys.argv[1:]]))
    else:
        from qcp_objects.exe.compare_esp import main_par

        main_par()

"""Shared density grid for LISA and independent stockholder evaluations."""

from orm_import.database_declaration import grid_setup


def default_evaluation_grid():
    # Match the registered LISA and MBIS quadrature, including its rotation seed.
    return grid_setup.from_horton_grid({
        "radial": {"scheme": "treutler-ahlrichs", "points": 300},
        "angular": {"scheme": "pruned", "preset": "insane"},
        "rotate": 37,
    })

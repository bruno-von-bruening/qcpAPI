"""Shared density grid for LISA and independent stockholder evaluations."""

from orm_import.database_declaration import grid_setup


def lisa_default_grid():
    return grid_setup.from_horton_grid({
        "radial": {"scheme": "treutler-ahlrichs", "points": 150},
        "angular": {"scheme": "pruned", "preset": "fine"},
    })

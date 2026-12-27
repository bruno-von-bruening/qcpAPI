"""Scientific inputs shared by CamCASP population and execution."""

from util.producers import PartitionMethod, partition_method
import json
from typing import Annotated, Literal

from pydantic import Field, validate_call


# These are database identity fields. The worker supplies the YAML layout and all other defaults.
@validate_call(config={"allow_inf_nan": False})
def dma_settings(*, switch: Annotated[float, Field(ge=0, strict=True)] = 3.0,
                 becke_smoothing: Annotated[int, Field(ge=0)] = 3,
                 radii: Annotated[dict[Annotated[str, Field(pattern=r"^[A-Za-z0-9_+-]+$")],
                                       Annotated[float, Field(gt=0)]], Field(min_length=1)] | None = None,
                 max_rank: Annotated[int, Field(ge=0, strict=True)] = 5):
    return dict(switch=switch, becke_smoothing=becke_smoothing, radii=radii, max_rank=max_rank)


def check_dma_grid(settings, grid):
    if settings["switch"] == 0 and grid is not None:
        raise ValueError("DMA0 (switch=0) requires grid_id: null")
    if settings["switch"] > 0 and grid is None:
        raise ValueError("Numerical DMA (switch>0) requires a CamCASP grid")


@validate_call(config={"allow_inf_nan": False})
def bsisa_settings(*, aux_basis: Annotated[str, Field(min_length=1)] | None = None,
                   atom_aux_basis: Annotated[str, Field(min_length=1)] | None = None,
                   algorithms: dict[Literal["isa"], Literal[0, 1]] = {"isa": 0},
                   compute_on_grid: Annotated[bool, Field(strict=True)] = False,
                   grid_algorithm: Literal[0, 1] = 0,
                   basis: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]+$")] = "set2",
                   min_s_exp_h: Annotated[float, Field(ge=0)] = 0.0,
                   df_weight: Literal[0.0] = 0.0, max_rank: Literal[4] = 4):
    return dict(aux_basis=aux_basis, atom_aux_basis=atom_aux_basis, algorithms={"isa": algorithms.get("isa", 0)},
                compute_on_grid=compute_on_grid, grid_algorithm=grid_algorithm, basis=basis,
                min_s_exp_h=min_s_exp_h, df_weight=df_weight, max_rank=max_rank)


def default_camcasp_grid(method, **options):
    from orm_import.database_declaration import grid_setup

    # Keep the BS-ISA defaults independent of the numerical DMA grid.
    if method == PartitionMethod.GDMA:
        options.update(radial_points=80, angular_points=590)
    return grid_setup.from_camcasp_grid(**options)


def camcasp_settings(method, settings, basis=None):
    # Store a single spelling of the ISA basis even when given as a CLI option.
    values = json.loads(settings) if isinstance(settings, str) else settings
    if not isinstance(values, dict):
        raise ValueError("CamCASP settings must be an object")
    values = values.copy()
    if partition_method(method) == PartitionMethod.BSISA:
        if isinstance(values.get("basis"), str):
            values["basis"] = values["basis"].lower()
        for choice in (basis, values.pop("isa_basis", None)):
            if isinstance(choice, str):
                choice = choice.lower()
            if choice is not None and values.setdefault("basis", choice) != choice:
                raise ValueError("Conflicting BS-ISA basis sets")
        return bsisa_settings(**values)
    if basis is not None:
        raise ValueError("DMA does not accept a basis")
    return dma_settings(**values)

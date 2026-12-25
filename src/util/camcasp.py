"""Scientific inputs shared by CamCASP population and execution."""

import json
from typing import Annotated, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field
from qcp_orm.util.partitioning_settings import partitioning_settings_hash


class CamCASPSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    @property
    def settings_hash(self):
        return partitioning_settings_hash(self.model_dump())


class DMASettings(CamCASPSettings):
    switch: float = Field(default=3.0, ge=0, strict=True)
    becke_smoothing: int = Field(default=3, ge=0)
    radii: dict[Annotated[str, Field(pattern=r"^[A-Za-z0-9_+-]+$")],
                Annotated[float, Field(gt=0)]] | None = Field(default=None, min_length=1)
    max_rank: int = Field(default=5, ge=0, strict=True)

    def check_grid(self, grid):
        if self.switch == 0 and grid is not None:
            raise ValueError("DMA0 (switch=0) requires grid_id: null")
        if self.switch > 0 and grid is None:
            raise ValueError("Numerical DMA (switch>0) requires a CamCASP grid")


class BSISAGridAlgorithms(BaseModel):
    # CamCASP selects molecular integration with 0 and local atomic integration with 1.
    model_config = ConfigDict(extra="forbid")
    isa: Literal[0, 1] = 0


class BSISASettings(CamCASPSettings):
    aux_basis: str | None = Field(default=None, min_length=1)
    atom_aux_basis: str | None = Field(default=None, min_length=1)
    algorithms: BSISAGridAlgorithms = Field(default_factory=BSISAGridAlgorithms)
    compute_on_grid: bool = Field(default=False, strict=True)
    grid_algorithm: Literal[0, 1] = 0
    basis: str = Field(default="set2", pattern=r"^[a-zA-Z0-9_-]+$",
                       validation_alias=AliasChoices("basis", "isa_basis"))
    min_s_exp_h: float = Field(default=0.0, ge=0)
    df_weight: Literal[0.0] = 0.0
    max_rank: Literal[4] = 4


def partition_method(method):
    name = method.strip().upper()
    return {"DMA": "GDMA", "BS-ISA": "BSISA", "BS_ISA": "BSISA"}.get(name, name)


def default_camcasp_grid(method, **options):
    from orm_import.database_declaration import grid_setup

    # Keep the BS-ISA defaults independent of the numerical DMA grid.
    if method == "GDMA":
        options.update(radial_points=80, angular_points=590)
    return grid_setup.from_camcasp_grid(**options)


def camcasp_settings(method, settings, basis=None):
    # Store a single spelling of the ISA basis even when given as a CLI option.
    values = json.loads(settings) if isinstance(settings, str) else settings
    if not isinstance(values, dict):
        raise ValueError("CamCASP settings must be an object")
    values = values.copy()
    if partition_method(method) == "BSISA":
        # Older stored jobs always requested the numerical ISA-GRID moments.
        algorithms = values.get("algorithms")
        if isinstance(algorithms, dict) and "isa_grid_multipoles" in algorithms:
            algorithms = algorithms.copy()
            values.setdefault("compute_on_grid", True)
            values.setdefault("grid_algorithm", algorithms.pop("isa_grid_multipoles"))
            algorithms.pop("isa_multipoles", None)
            values["algorithms"] = algorithms

        for choice in (basis, values.pop("isa_basis", None)):
            if choice is not None and values.setdefault("basis", choice) != choice:
                raise ValueError("Conflicting BS-ISA basis sets")
        return BSISASettings(**values)
    if basis is not None:
        raise ValueError("DMA does not accept a basis")
    return DMASettings(**values)

"""Canonical partitioning methods and producer keys used in the worker configuration."""
from enum import Enum


class Producer(str, Enum):
    HORTON = "horton"
    CAMCASP = "camcasp"
    DENSITY = "qcp_dens"
    PSI4 = "run_psi4"

    __str__ = str.__str__


class PartitionMethod(str, Enum):
    LISA = "LISA"
    GISA = "GISA"
    MBIS = "MBIS"
    GDMA = "GDMA"
    BSISA = "BSISA"

    __str__ = str.__str__


class PartitionFamily(str, Enum):
    STOCKHOLDER = "stockholder"
    DMA = "DMA"

    __str__ = str.__str__


# Keep the routing decision identical for population, worker selection and execution.
PARTITION_CODES = {
    PartitionMethod.LISA: Producer.HORTON,
    PartitionMethod.GISA: Producer.HORTON,
    PartitionMethod.MBIS: Producer.HORTON,
    PartitionMethod.GDMA: Producer.CAMCASP,
    PartitionMethod.BSISA: Producer.CAMCASP,
}
HORTON_METHODS = frozenset(method for method, code in PARTITION_CODES.items() if code == Producer.HORTON)
CAMCASP_METHODS = frozenset(method for method, code in PARTITION_CODES.items() if code == Producer.CAMCASP)


def partition_method(method: str) -> PartitionMethod:
    # CamCASP calls GDMA "DMA". Store all spellings of BS-ISA as BSISA.
    name = method.strip().upper()
    aliases = {"DMA": PartitionMethod.GDMA, "BS-ISA": PartitionMethod.BSISA, "BS_ISA": PartitionMethod.BSISA}
    return aliases.get(name) or PartitionMethod(name)


def choose_partition_code(method: str) -> Producer:
    """Select the configured producer. Its executable supplies the versioned code tag."""
    return PARTITION_CODES[partition_method(method)]

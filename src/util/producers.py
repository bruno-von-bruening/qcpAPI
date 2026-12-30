"""Canonical partitioning methods and producer keys used in the worker configuration."""
from enum import Enum


class Producer(str, Enum):
    HORTON = "horton"
    CAMCASP = "camcasp"
    DENSITY = "qcp_dens"
    PSI4 = "run_psi4"

    __str__ = str.__str__


class PartitionMethod(str, Enum):
    ISA = "isa"
    LISA = "lisa"
    GISA = "gisa"
    MBIS = "mbis"
    GDMA = "gdma"
    BSISA = "bsisa"

    __str__ = str.__str__


class PartitionFamily(str, Enum):
    STOCKHOLDER = "stockholder"
    DMA = "DMA"

    __str__ = str.__str__


# Keep the routing decision identical for population, worker selection and execution.
PARTITION_CODES = {
    PartitionMethod.ISA: Producer.HORTON,
    PartitionMethod.LISA: Producer.HORTON,
    PartitionMethod.GISA: Producer.HORTON,
    PartitionMethod.MBIS: Producer.HORTON,
    PartitionMethod.GDMA: Producer.CAMCASP,
    PartitionMethod.BSISA: Producer.CAMCASP,
}
HORTON_METHODS = frozenset(method for method, code in PARTITION_CODES.items() if code == Producer.HORTON)
CAMCASP_METHODS = frozenset(method for method, code in PARTITION_CODES.items() if code == Producer.CAMCASP)


def partition_method(method: str) -> PartitionMethod:
    # CamCASP calls GDMA "DMA". Store all spellings of BS-ISA as bsisa.
    name = method.strip().lower()
    aliases = {"dma": PartitionMethod.GDMA, "bs-isa": PartitionMethod.BSISA, "bs_isa": PartitionMethod.BSISA}
    return aliases.get(name) or PartitionMethod(name)


def choose_partition_code(method: str) -> Producer:
    """Select the configured producer. Its executable supplies the versioned code tag."""
    return PARTITION_CODES[partition_method(method)]

import pytest

from util.producers import PARTITION_CODES, PartitionMethod, Producer, choose_partition_code


def test_partition_codes():
    # Every supported method must have a producer. Typos must fail before claiming work.
    assert set(PARTITION_CODES) == set(PartitionMethod)
    for alias in ("DMA", "GDMA", "bs-isa", "BS_ISA", "BSISA"):
        assert choose_partition_code(alias) is Producer.CAMCASP
    for alias in ("lisa", "MBIS", "gisa"):
        assert choose_partition_code(alias) is Producer.HORTON
    with pytest.raises(ValueError):
        choose_partition_code("MISB")

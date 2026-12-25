"""Cross-check packed site tensors against independent point-charge moments."""
import json
from math import prod

import numpy as np
import pytest
from qcp_objects.convention.multipolar_ordering import CartesianComponentOrder
from qcp_objects.math_objects.multipoles import point_charge_spherical_moments
from qcp_objects.objects.properties import convert_multipoles

from orm_import.database_declaration import Distributed_Multipoles


@pytest.mark.parametrize("convention", ["Stone", "lower_triangular", "upper_triangular"])
@pytest.mark.parametrize("traceless", [False, True])
def test_molecular_moments_across_conventions(convention, traceless):
    # A displaced unit charge has known raw components in every rank.
    offset = np.array([0.3, -0.5, 0.7])
    site = np.array([0.2, 0.4, -0.3])
    center = np.array([-0.7, 0.3, 0.2])
    order = CartesianComponentOrder(convention.lower())
    local = point_charge_spherical_moments([1.0], [tuple(offset)])
    packed = []
    factors = [1, 1, 3/2, 5/2, 35/8, 63/8]
    for rank, factor in enumerate(factors):
        # Trace removal and Stone scaling are independent operations.
        if traceless:
            block = convert_multipoles.spherical_to_cartesian(rank, local[rank], ordering=order) / factor
        else:
            block = np.array([prod(offset["xyz".index(axis)] for axis in label) if rank else 1.0
                              for label in order.labels(rank)])
        if rank == 2:
            xx = offset[0]**2 - (offset @ offset / 3 if traceless else 0)
            assert block[order.labels(rank).index("xx")] == pytest.approx(xx)
            assert block[order.labels(rank).index("xy")] == pytest.approx(offset[0] * offset[1])
        packed.extend(block * (factor if convention == "Stone" else 1))

    # Translate the decoded site and compare each molecular rank with the charge itself.
    row = Distributed_Multipoles(id=1, representation="CARTESIAN", convention=convention,
        site_types=["H"], site_coordinates=[site.tolist()], ranks=list(range(6)),
        multipoles=json.dumps([packed]), traceless=traceless)
    total = row.to_object().get_total_moments(tuple(center), center_units="BOHR", max_rank=5)
    reference = point_charge_spherical_moments([1.0], [tuple(site + offset)], tuple(center))
    for rank, (start, end) in zip(total.ranks, total.slices, strict=True):
        values = np.asarray(total.tensor_elements[start:end])
        if total.representation == "C":
            values = convert_multipoles.cartesian_to_spherical(rank, values, ordering=total.ordering)
        np.testing.assert_allclose(values, reference[rank], atol=1e-12, rtol=1e-12)

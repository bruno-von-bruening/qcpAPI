"""Compare independent distributed moments at the Psi4 expansion center."""
import numpy as np
from qcp_objects.objects.properties import MolecularMultipoleMoments, convert_multipoles
from orm_import.database_declaration import Distributed_Multipoles


def molecular_errors(density, rows):
    # Psi4 stores primitive Cartesian tensors. Use the same Stone normalization for both totals.
    direct = MolecularMultipoleMoments(ranks=density["ranks"], tensor_elements=density["multipoles"],
        expansion_center=density["expansion_center"], representation="C", symmetrized=True)
    reference = {}
    for rank, (start, stop) in zip(direct.ranks, direct.slices):
        primitive = np.array(direct.tensor_elements[start:stop])
        factor = {1: 1, 2: 1.5, 3: 2.5, 4: 35/8}[rank]
        reference[rank] = convert_multipoles.cartesian_to_spherical(rank, factor * primitive,
                                                                    ordering=direct.ordering)

    # Measure each rank independently in e bohr^l, including all real spherical components.
    errors = []
    for row in rows:
        sites = Distributed_Multipoles(**row).to_object()
        total = sites.get_total_moments(density["expansion_center"], center_units=density["length_units"], max_rank=4)
        assert total.ranks == list(range(5))
        deviations = []
        for k in range(1, 5):
            block = np.asarray(total.tensor_elements[slice(*total.slices[k])])
            if total.representation == "C":
                block = convert_multipoles.cartesian_to_spherical(k, block, ordering=total.ordering)
            deviations.append(max(abs(block - np.asarray(reference[k]))))
        errors.append(deviations)
    return np.asarray(errors)

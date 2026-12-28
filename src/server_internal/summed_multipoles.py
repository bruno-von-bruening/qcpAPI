"""Maintain a molecular tensor per distributed result and expansion center."""
from orm_import.database_declaration import Molecular_Multipoles
from orm_import.result_provenance import record_result_version


def store_sum(session, source, center, *, version_key=None, refresh=False):
    """Reuse a stored center or reserve it while its distributed calculation runs."""
    # A numerical tuple also matches equivalent JSON spellings and signed zero.
    point = tuple(map(float, center))
    row = next((item for item in source.molecular_multipoles if tuple(item.expansion_center) == point), None)
    if row is not None and not refresh:
        return row

    # Keep the molecular ID across replacements so existing maps remain linked.
    default = source.wave_function.conformation.center_of_nuclear_charge()
    total = Molecular_Multipoles.from_distributed(source, point, center_type="CONC" if point == default else "custom")
    if row is None:
        row = total
        source.molecular_multipoles.append(row)
    else:
        row.sqlmodel_update(total.model_dump(exclude={"id"}))

    # A reserved center has no scientific result to attribute until its parent succeeds.
    version_key = version_key or session.info.get("version_key")
    if row.multipoles and version_key:
        record_result_version(session, row, version_key)
    else:
        session.flush()
    return row


def refresh_sums(session, source, version_key):
    """Write the default sum and refresh custom centers in the same fill transaction."""
    points = {tuple(row.expansion_center) for row in source.molecular_multipoles}
    points.add(source.wave_function.conformation.center_of_nuclear_charge())
    for center in points:
        store_sum(session, source, center, version_key=version_key, refresh=True)

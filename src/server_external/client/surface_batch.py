"""Input caching and selection for surface jobs."""
import requests

from util.http_util import retry_connect
from orm_import.database_declaration import (
    ISD_SRF, ISD_SRF_File, FCHK_File, DNS_ESP_SRF, DNS_ESP_SRF_File,
    DMP_ESP_SRF, DMP_ESP_SRF_File, DMP_vs_DNS_ESP_SRF, MOL_ESP_SRF, MOL_ESP_SRF_File,
    MOL_vs_DNS_ESP_SRF, MOM_File,
)


def surface_files(row, parents):
    # Enumerate dependencies without contacting the server.
    if not isinstance(row, ISD_SRF):
        yield ISD_SRF_File, row.surface_id
    if isinstance(row, (ISD_SRF, DNS_ESP_SRF)):
        yield FCHK_File, row.wave_function_id
    elif isinstance(row, (DMP_vs_DNS_ESP_SRF, MOL_vs_DNS_ESP_SRF)):
        yield DNS_ESP_SRF_File, row.rho_map_id
        if DMP_ESP_SRF_File.__name__ not in parents and MOL_ESP_SRF_File.__name__ not in parents and (
                DMP_ESP_SRF.__name__ in parents or MOL_ESP_SRF.__name__ in parents):
            # A registry link or the supplied trial recipe replaces the download.
            return
        if isinstance(row, DMP_vs_DNS_ESP_SRF):
            yield DMP_ESP_SRF_File, row.dmp_map_id
        else:
            yield MOL_ESP_SRF_File, row.mol_map_id
    elif isinstance(row, DMP_ESP_SRF) and row.distributed_multipoles_id is None:
        yield MOM_File, row.partitioning_id


def surface_pages(address, size):
    # Resume completed meshes without materializing the full table.
    after = 0
    while True:
        response = retry_connect(requests.get, f"{address}/job_batch/surfaces", params=dict(after=after, limit=size),
                                 timeout=30)
        response.raise_for_status()
        ids = response.json()
        if not ids:
            return
        yield ids
        after = ids[-1]

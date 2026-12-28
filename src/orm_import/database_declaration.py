from importlib import metadata as _metadata


# Load the property database and its qcpAPI model extensions.
try:
    from .orm_enhancer import (
        Molecular_Multipoles
    )
    from qcp_orm.linked_tables.linked_tables import (
        Compound,
        Conformation,
        Group, Group_to_Group, Compound_to_Group,
        #
        Wave_Function, Wave_Function_Run_Files, Wave_Function_Run_Summary,
        FCHK_File, WFN_DATA,
        #
        ElectrostaticPartitioning, ElectrostaticPartitioning_Run_Files, ElectrostaticPartitioning_Run_Summary,
        ISA_Weights, Distributed_Multipoles, MOM_File,
        Distributed_Multipoles_Run_Files, Distributed_Multipoles_Run_Summary,
        grid_setup, KLD, KLD_Run_Files, KLD_Run_Summary,
        #
        Molecular_Polarizability, Molecular_Polarizability_Run_Summary, Molecular_Polarizability_Run_Files,
        Distributed_Polarisabilities,
        Distributed_Polarisabilities_Run_Files, Distributed_Polarisabilities_Run_Summary,
        Pairwise_Polarisabilities_File,
        #
        ISD_SRF,
        ISD_SRF_File, Surface_Method, ISD_SRF_Run_Files, ISD_SRF_Run_Summary,
        ### Maps
        # The maps
        DNS_ESP_SRF, DMP_ESP_SRF, DMP_vs_DNS_ESP_SRF,
        DNS_ESP_SRF_Run_Files, DNS_ESP_SRF_Run_Summary,
        DMP_ESP_SRF_Run_Files, DMP_ESP_SRF_Run_Summary,
        DMP_vs_DNS_ESP_SRF_Run_Files, DMP_vs_DNS_ESP_SRF_Run_Summary,
        MOL_ESP_SRF, MOL_ESP_SRF_File, MOL_ESP_SRF_Stats, MOL_ESP_SRF_Run_Files, MOL_ESP_SRF_Run_Summary,
        MOL_vs_DNS_ESP_SRF, MOL_vs_DNS_ESP_SRF_File, MOL_vs_DNS_ESP_SRF_Stats,
        MOL_vs_DNS_ESP_SRF_Run_Files, MOL_vs_DNS_ESP_SRF_Run_Summary,
        # Map files
        DNS_ESP_SRF_File, DMP_ESP_SRF_File, DMP_vs_DNS_ESP_SRF_File,
        # Map statistics
        DMP_vs_DNS_ESP_SRF_Stats, DMP_ESP_SRF_Stats, DNS_ESP_SRF_Stats,
        # Polarisabilities
    )

    from qcp_orm.tables.meta import Meta, Code
except Exception as exc:
    # Read distribution metadata even when the package itself fails to import.
    try:
        _orm_version = _metadata.version("qcp_orm")
    except _metadata.PackageNotFoundError:
        _orm_version = "unknown (no distribution metadata)"

    raise ImportError(f"Error importing qcp_orm (version={_orm_version}): {exc}") from exc

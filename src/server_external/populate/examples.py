"""Editable YAML inputs for tables supported by the populate command."""

import yaml

from orm_import import database_declaration as tables


def population_example(model):
    # These inputs are interpreted by the client before it constructs the database records.
    if model is tables.Compound:
        return """# List the InChIKeys to look up in PubChem.
inchi_keys:
  - XLYOFNOQVPJJNP-UHFFFAOYSA-N
"""
    if model is tables.Conformation:
        return """# Put the XYZ file beside this YAML file. $HERE refers to its directory.
records:
  - geometry: $HERE/water.xyz
    inchikey: auto  # Or supply the compound's InChIKey.
    charge: 0
    multiplicity: 1
"""
    if model is tables.Distributed_Polarisabilities:
        return """# Use every compatible parent, or supply a list of IDs for either parent.
records:
  - wave_function_id: inherit_all
    partitioning_id: inherit_all
"""
    if model is tables.Group:
        return "records:\n  - id: 1\n    name: water\n    leaves: [XLYOFNOQVPJJNP-UHFFFAOYSA-N]\n"
    if model is tables.Wave_Function:
        return """# Select every conformation, or supply a list of conformation IDs.
ids: inherit_all
records:
- method: pbe0
  basis: aug-cc-pvtz
  # Optional Psi4 protocol settings.
  # protocol:
  #   type: df          # direct, pk, df, conv, cd
  #   reference: RHF    # RHF, UHF, ROHF
  #   frozen_core: false
  #   fno_thres: null
  #   df_basis: null
  #   cd_thres: 0.0001
  #   convergence: {e_convergence: 1.0e-6, d_convergence: 1.0e-6, r_convergence: 1.0e-6}
  #   dft_settings: {radial_points: 75, spherical_points: 302, radial_scheme: TREUTLER, spherical_scheme: LEBEDEV}
  # code_tag: <registered-producer-tag>
"""
    if model is tables.Molecular_Polarizability:
        return """# Select every completed wave function, or supply a list of wave-function IDs.
wfn_id: inherit_all
records:
  - approach: FinFie    # FinFie or LinRes
    specs:              # Finite-field step sizes
      finfie_stepsize_dip: 0.001
      finfie_stepsize_qad: 0.0001
"""

    # Setup tables generate their own IDs from the settings supplied.
    if model.__name__ == "grid_setup":
        record = model().model_dump(exclude={"grid_hash"})
        return "# Edit these defaults to define a setup. Its ID is generated.\n" + yaml.safe_dump(
            {"records": [record]}, sort_keys=False
        )

    # Versioned jobs accept parent IDs and settings under records.
    if hasattr(model, "job_key"):
        options = {
            tables.ElectrostaticPartitioning: """# Stockholder fits also queue KLD. A worker can claim it after the fit succeeds with weights.
# KLD uses the Horton fit grid, or lisa_default for BS-ISA.
# LISA and GISA support gbasis0 (HORTON-Part default) and set2-11-ravqz.
# For GISA use method: GISA and omit solver to use Horton's quadprog default.
# Plain ISA uses the grid alone. Omit basis and solver.
# For MBIS, GDMA or BSISA, change method and omit settings for defaults.
# GDMA accepts settings such as {switch: 3, max_rank: 5}.
# BSISA accepts settings such as {basis: set2, df_weight: 0.0, max_rank: 4}.
# DMA0 uses settings: {switch: 0} and grid_id: null.
# Numerical DMA defaults to 80 x 590 and BSISA to 40 x 434.
records:
  - wave_function_id: inherit_all  # Or supply a list of wave function IDs.
    method: lisa                  # Use the stockholder alias to exclude GDMA.
    # grid_id: "6ab4789d491c1bc9"  # Optional registered Horton grid for this fit and its KLD.
    settings:
      basis: gbasis0
      lmax: 5  # Set 4 for rank four or null to save weights without native moments.
""",
            tables.Distributed_Multipoles: """# Each fit supplies its wave function unless you specify wave_function_id.
records:
  - partitioning_id: inherit_all  # Or select stockholder fits, e.g. [12, 15].
    grid_id: inherit  # Default when omitted. Use each fit's grid, or lisa_default for BS-ISA.
    # Override with a density grid hash, lisa_default, or inherit_all for every compatible grid.
    # With inherit_all parents, omitting max_rank accepts native moments on the same grid.
    # max_rank: 5  # Queue rank five alongside existing rank-four results.
""",
            tables.KLD: """# Use a stockholder partitioning and an integration grid.
records:
  - partitioning_id: inherit_all  # Or supply a list of stockholder fit IDs.
    grid_id: inherit_all  # Use a single grid hash or lisa_default to match a DMP evaluation.
""",
            tables.ISD_SRF: """records:
  - wave_function_id: inherit_all
    spacing: 0.2
    relative_refinement_prc: 0.01  # Percent deviation from the target density. Use null to disable.
    dens_eval: analytic
""",
            tables.DNS_ESP_SRF: """# Queue every compatible surface and grid. Select a grid hash for a single grid.
# Maps on failed or unfinished surfaces become ready when their parents succeed.
records:
  - wave_function_id: inherit_all
    surface_id: inherit_all
    grid_id: inherit_all
    # settings: {range_sep: {switch: becke, iterations: 3, radius_bohr: 0.2}}
    # Use settings: {range_sep: null} for unswitched integration.
""",
            tables.DMP_ESP_SRF: """# Use a surface and moment set from the same wave function.
# For a recomputation use distributed_multipoles_id from its result instead of partitioning_id.
records:
  - partitioning_id: inherit_all
    surface_id: inherit_all
    # rank_mask: 63  # One map through rank 5. Omit for all cutoffs plus the stored molecular sum.
""",
            tables.MOL_ESP_SRF: """# Use standalone molecular moments. The distributed series already includes its sum.
# To select one distributed calculation, replace molecular_multipoles_id with distributed_multipoles_id.
records:
  - surface_id: inherit_all
    molecular_multipoles_id: inherit_all
    # rank_mask: 7  # One map through quadrupoles. Omit for one job covering all available cutoffs.
    # The default is the nuclear centre of charge. To override it, supply three coordinates in bohr.
    # expansion_center: [0.0, 0.0, 0.0]
""",
            tables.MOL_vs_DNS_ESP_SRF: """# Pair maps on the same surface. Both must succeed before the comparison runs.
records:
  - mol_map_id: inherit_all
    rho_map_id: inherit_all
    surface_id: inherit_all
""",
            tables.DMP_vs_DNS_ESP_SRF: """# Pair maps on the same surface. Both must succeed before the comparison runs.
records:
  - dmp_map_id: inherit_all
    rho_map_id: inherit_all
    surface_id: inherit_all
""",
        }
        if model in options:
            return ("# inherit_all selects every eligible parent. Replace it with a list of IDs to restrict that parent.\n" + options[model]
                    + "    # code_tag: <registered-producer-tag>  # Defaults to the configured worker.\n")

    raise ValueError(f"{model.__name__} has no editable YAML input supported by populate in this ORM version.")

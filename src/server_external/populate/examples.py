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
    if model is tables.Wave_Function:
        return """# List one level of theory per entry for the stored conformations.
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
        return """# Use a list of wave-function IDs or the scalar all.
ids: [<wave-function-id>]
records:
  - approach: FinFie    # FinFie or LinRes
    specs:              # Finite-field step sizes
      finfie_stepsize_dip: 0.001
      finfie_stepsize_qad: 0.0001
"""

    # Setup tables generate their own IDs from the settings supplied.
    if model.__name__ in {"grid_setup", "Isosurface_Setup"}:
        record = model().model_dump(exclude={"grid_hash", "setup_id"})
        return "# Edit these defaults to define a setup. Its ID is generated.\n" + yaml.safe_dump(
            {"records": [record]}, sort_keys=False
        )

    # Versioned jobs accept parent IDs and settings under records.
    if hasattr(model, "job_key"):
        options = {
            tables.ElectrostaticPartitioning: """# LISA bases: gbasis0 (HORTON-Part default), set2-11-ravqz.
# For MBIS or GDMA, change method and omit settings.
records:
  - wave_function_id: <wave-function-id>
    method: LISA
    settings:
      basis: gbasis0
""",
            tables.KLD_calculation: """# Use a stockholder partitioning and an integration grid.
records:
  - partitioning_id: 1
    grid_id: <grid-hash>
""",
            tables.IsoDens_Surface: """records:
  - wave_function_id: <wave-function-id>
    setup_id: <isosurface-setup-id>
""",
            tables.RHO_ESP_Map: """# Use a surface from this wave function and the default integration grid.
records:
  - wave_function_id: <wave-function-id>
    surface_id: 1
    grid_id: <grid-hash>
""",
            tables.DMP_ESP_Map: """# Use a surface and partitioning from the same wave function.
records:
  - partitioning_id: 1
    surface_id: 1
    rank_mask: 31  # 1, 3, 7, 15, 31 include ranks through 0, 1, 2, 3, 4 respectively.
""",
            tables.DMP_vs_RHO_ESP_Map: """# Both maps must use this surface.
records:
  - dmp_map_id: 1
    rho_map_id: 1
    surface_id: 1
""",
        }
        if model in options:
            return ("# Replace the example IDs with existing database IDs.\n" + options[model]
                    + "    # code_tag: <registered-producer-tag>  # Defaults to the configured worker.\n")

    raise ValueError(f"{model.__name__} has no editable YAML input supported by populate in this ORM version.")

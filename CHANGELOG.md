# v0.3.6 Compact GDMA output

- Restore omitted transverse coordinates from the checkpoint for linear GDMA sites.
- Preserve the reader error and traceback when CamCASP output cannot be loaded.

# v0.3.5 GISA scheduling

- Schedule GISA with either radial basis and run KLD on the fit density.
- Migrate the SQLite method constraint while preserving existing fits and links.
- Pin qcp_orm 0.5.1 and run_horton 0.2.3 with OpenBLAS.

# [DEV-1.0.0] Distributed Polarisabilities and Storage management

Implementd distributed Polarisabilities run (via camcasp) and improved the file managment.

## Distributed Polarisabilities
Run polarisabilities via custom run_camcasp package

REMAINING:
*Add GRAC possibility to the PBEO

## Storage managment
Push files from worker to central storage at server. Both files and whole run directory

REMAINING:
* Work on efficiency (do not store to much)
* Check file deletion system (if entry gets dropped all dependant files should be deleted)
* Allow for mutliple file download at once to limit traffic


# v0.2.0 molecular polarisabilities through finite field, new run script, some restructuring
* Implemented polarisability run (currently in a crude developmental version)
* Reorganized run script (single script with keyword for operation)
* Restructured the internals. Ideally it would be super abstract with few assumptions beyond a generic class style and
  some other cannonic fields.






# v0.4.2

- Retry SQLite writer contention before publishing a batch result. Preserve unacknowledged jobs for `--resume-batch` if the writer stays busy.
- Log blocked uploads and slow write transactions. Include lock retries, deferred entries and timed-out waits in `/timings`.
- Worker versions and database schema are unchanged from v0.4.1.

# v0.4.1

- Run all cumulative ESP cutoffs and the molecular sum together. Store one run summary per source and surface with separate statistics per cutoff.
- Use qcp_dens for signed ESP differences, sharing temporary NPZ maps. Standalone molecular inputs and additional centers remain available separately.
- Store optional Psi4 GRAC energies in WFN_DATA. Earlier calculations keep their original data.
- Report database and file sizes by table with `qcp_api storage_info` on a live server or a local snapshot.
- Drain workers and back up the offline database. Preview with `qcp_api schema_update --file data.db`, then repeat with `--apply --force`. Query multipolar statistics by `evaluation_id` after migrating.

## Release tags

| Repository and tag | Message |
|---|---|
| qcp_orm v0.6.1 | Link multiple ESP cutoffs to each evaluation and store GRAC energies by wave function. |
| qcp_density_operations v0.6.1 | Reuse tiled rank sums in MUL_ESP and compare trials on one mesh with ESP_DIFF. |
| run_psi4 v0.4.1 | Report the computed GRAC shift, IP and uncorrected HOMO energy in Hartree. |
| qcpAPI v0.4.1 | Group ESP evaluations and comparisons by source, preserve single-cutoff history and record GRAC results. |

# v0.4.0

- Add stored molecular moments from distributed sources, temporary NPZ maps and the eval_mupo_esp client workflow.
- Report progress for multiple tables and reuse checkpoints in parallel workflow tests.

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






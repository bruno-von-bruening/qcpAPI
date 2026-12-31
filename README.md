# Molecular Quantum Chemical Properties (qcpAPI)
Manage quantum chemical calculations with focus on molecular propertiesm, in particular, distributed properties like
atomic multipoles and polarizabilities.
Runs calculations through a client/server model (REST API) centered around a SQLite database.

**Warning**: This is a work in progress and no security measures for the API have been implemented yet.

## Installation

Create the qcpAPI Conda environment from the repository root.

```bash
conda env create -f install/qcpAPI_env.yml
conda activate qcpAPI_restore-run
```

To install the pinned Psi4 worker, run this command from the repository root.

```bash
conda env create -f install/run_envos/run_psi4_env.yml
```

The `environment` section in `install/env_setup.yml` locates the executables used
to identify producers in the qcpAPI `Code` table. Each entry names a Conda
environment, a script and its `expected_version`. A bare script name resolves in
that environment’s `bin/`. The qcp_dens dispatcher supplies `KLD`, `DMP`,
`ISODENS_SURF`, `ESP`, `MUL_ESP` and `ESP_DIFF`.
Each producer must support `--version`. A `name version` response supplies both
fields for the Code table. A bare version uses the executable filename without
its extension as the producer name.

Run `python install/env_setup.py generate` from the qcpAPI environment to
write each executable's reported version into `install/env_setup.yml`. Use
`-c <registry.yml>` to update a different registry. If a producer fails, its
entry keeps its previous value, successful probes are saved, and the command exits 1.

The same command generates `*_env.yml` files in `run_envos/` beside the registry.
For each worker, the generator looks for the source checkout recorded by pip in
the worker environment. If that checkout contains the pinned commit, it reads
the committed recipe locally. Otherwise it fetches the recipe from the remote.
The generated pip URL and the pre-push check still require the commit online.

Run `python install/env_setup.py check` from the qcpAPI environment to compare
installed executables with the recorded versions. Use `-c <config.yaml>` to
check the producers configured on a particular machine. For a new tagged
worker release, update `expected_version` and the full `expected_revision` in
`install/env_setup.yml` together, then regenerate the worker recipes. The checker exits
with status 1 on a mismatch or an unavailable executable. Before submission,
`populate` checks only the configured producers for the requested property. For
example, wave functions use `run_psi4`, electrostatic partitioning can use Horton
or CamCASP, and compound and conformation inputs need no producer check.
Set `QCPAPI_HOME` to the repository root to use its registry in generated configurations.

### Populating tables

Generate a population YAML file offline and submit it using your client config. In calculation
records, `inherit_all` selects every eligible parent for that field. To restrict a field, supply
a YAML list of IDs. For example, `partitioning_id: [1, 3]` with `surface_id: inherit_all`
selects the stored moment sets for those partitionings and each compatible surface.
Scalar IDs still support explicitly queued jobs. Pass multiple population files after `--files`
to submit their records together. Geometry paths beginning with `$HERE/` resolve relative to
the file that contains the record.

```bash
qcp_api populate -p ElectrostaticPartitioning --example > partitioning.yaml
qcp_api populate -p ElectrostaticPartitioning --config client.yaml --files partitioning.yaml
```

To populate several tables, list parents before comparisons. The client
submits one request per table in command-line order. Each request commits
independently. If one fails, later tables are skipped and earlier commits
remain in place.

```bash
# Queue all grouped evaluations and comparisons using the usual defaults.
qcp_api populate -c config.yaml -p DMP_ESP_SRF MOL_ESP_SRF DMP_vs_DNS_ESP_SRF MOL_vs_DNS_ESP_SRF

# Generate a commented example and edit the sections before submitting.
qcp_api populate -p DMP_ESP_SRF MOL_ESP_SRF --example > maps.yaml
qcp_api populate -c config.yaml -p DMP_ESP_SRF MOL_ESP_SRF -f maps.yaml
```

With multiple properties, use one top-level section per selected table.
Names and aliases are case-insensitive. An empty section uses the same
defaults as omitting the input file for that property. For example, this
file queues all distributed series and restricts standalone molecular
series to two meshes.

```yaml
dmp_esp_srf: {}
mol_esp_srf:
  records:
    - surface_id: [219, 220]
      molecular_multipoles_id: inherit_all
```

With a single property, keep the original input format without the outer
table name. For grouped ESP comparisons, use the no-file defaults or empty
sections. Explicit `inherit_all` comparison records can also select older
single-cutoff maps.

For the four grouped ESP tables above, the default population reads existing
jobs together and batches missing inserts within one transaction per table.
It resolves each distributed source once across compatible meshes. Repeating
the request reuses matching jobs and requeues completed series with missing
rank statistics for the requested code tag.

By default, population queues missing combinations of scientific inputs. If an
existing job differs only in its `code_tag` or `setup_tag`, the `REUSED` row
shows the existing tag followed by `->` and the requested tag. Counts in
parentheses describe subsets of the reused entries.
Pass `--force` to add the requested variant. Repeating
the same request reuses the existing job, including when `--force` is set.

Add `--preview` to see how many jobs would be populated or reused, including
differences in producer tags and extra settings, and how many KLD jobs would
be queued. For example, preview a separate weights-only ISA variant with

```bash
qcp_api populate -c config.yaml -p stockholder -f examples/isa.yaml --force-settings --preview
```

The server runs the selected tables in order under one SQLite write lock and
rolls back all changes, including worker version registrations. Other writers
may wait during a large preview. Remove `--preview` to submit the same inputs.
Counts can change if the queue changes in between. Both client and server
must support preview. An older server will reject the preview request.

For HORTON fits, the wave function, method, grid and `method_settings`
(including any basis) always distinguish jobs. The optional `extra_settings`
contain `solver` and `lmax`. The API accepts either these two sections or
the original combined `settings` mapping. It stores the combined JSON and
its original hash alongside `method_settings_hash` and `extra_settings_hash`.

| Population option | Also require a matching code tag | Also require matching extra settings |
| --- | --- | --- |
| Default | No | No |
| `--force-code` | Yes | No |
| `--force-settings` | No | Yes |
| `--force` | Yes | Yes |

An exact match always wins. For example, a weights-only fit can satisfy a
default request for rank 5. Use `--force-settings` to queue a separate fit
with native rank 5, or evaluate its saved weights with a DMP job.

With a qcp_orm schema that includes `settings_hash`, the partitioning response
includes a 32-character hexadecimal identifier derived from canonical settings.
Use it to find jobs with the same settings across wavefunctions and grids.

```bash
curl 'http://localhost:8000/get/ElectrostaticPartitioning?ids=all&settings_hash=44136fa355b3678a1146ad16f7e8649e'
```

#### CamCASP partitioning

Use the `run_camcasp` worker with `part --settings` support and a qcp_orm schema
that accepts `radial_transform: euler_maclaurin`. Existing databases with the older
grid constraint need a schema migration before inserting CamCASP grids.

```yaml
records:
  - wave_function_id: inherit_all
    method: BSISA  # Fit weights and analytical moments on a CamCASP grid.
    basis: set2
    settings: {min_s_exp_h: 0.0, df_weight: 0.0, max_rank: 4}
  - wave_function_id: inherit_all
    method: GDMA  # Numerical DMA has no stockholder weights or KLD.
    settings: {switch: 3, becke_smoothing: 3, max_rank: 5}
  - wave_function_id: inherit_all
    method: GDMA
    settings: {switch: 0}
    grid_id: null  # Switch 0 uses no integration grid.
```

Automatic population includes compatible failed and unfinished parents.
The dependency cascade marks each new calculation as blocked by failure
(`-6`), waiting (`-5`) or ready (`-1`). Rerun population without `--force`
to backfill absent jobs on the selected grid. Existing results are reused.
Wave functions marked `no_run_intended` are excluded from automatic selection.
Independent DMP jobs define their planned ranks through `max_rank`. Completed
sources use their actual ranks when populating ESP maps.

Only BS-ISA requires
a supported automatic auxiliary basis. Numerical DMA defaults
to 80 Euler–Maclaurin radial points and 590 Lebedev points. BS-ISA defaults
to 40 Euler–Maclaurin radial points and 434 Lebedev points. Both use Slater
radii. For DMA0 (`switch: 0`), omit `grid_id`
or set it to `null`. DMA0 rejects grid IDs and numerical DMA rejects explicit
`null`. For BS-ISA and numerical DMA, omit `grid_id` in a record to use the default or use
`grid_id: inherit_all` to cross all registered CamCASP grids. Supply
`grid_id` to select an existing CamCASP grid. The worker asks `run_camcasp`
for a YAML template, applies the stored grid and job settings, and passes
`partition.yaml` back to the runner for CKS generation and execution.
Only BS-ISA accepts `aux_basis` and `atom_aux_basis`. GDMA accepts site radii in bohr, for example
`radii: {H_01: 0.8}`. The BS-ISA `basis` is stored in the canonical settings
and passed as `isa_basis`. The checkpoint provides the QM basis.
BS-ISA requires `max_rank: 4`. DMA defaults to rank 5.

To register the default numerical DMA grid explicitly, save this as `native.yaml`.

```yaml
records:
  - radial_transform: euler_maclaurin
    radial_points: 80
    angular_points: 590
```

Run `qcp_api populate -p grid_setup --config client.yaml --files native.yaml`.
Use the returned hash as `grid_id` alongside `method` in the partitioning record.

Use `qcp_api client -p part_nokld --config client.yaml` for partitioning alone.
BS-ISA stores the analytical `*_ISA.mom` multipoles and fitted atomic weights.
Set `settings: {compute_on_grid: true}` when populating BS-ISA to also compute
and select the numerical `*_ISA-GRID.mom` result. DMA stores the punch file and multipoles.

BS-ISA and GDMA use the process-tree measurements and stage timings from
the runner's `STORAGE_<jobname>.yaml`. The partitioning run summary records
CPU load, memory, production time and the duration of each stage.
The worker no longer samples scratch file sizes. The archive excludes
temporary files, orbital vectors and checkpoint copies.

#### Run archives and scientific files

Successful jobs upload each registered output once, in its own file table.
Download meshes from `ISD_SRF_File`, density potentials from `DNS_ESP_SRF_File`
and native multipoles from `MOM_File`. Direct and batched uploads omit those
files from `*_Run_Files`. Surface jobs also omit local copies of parent inputs.
Archives keep the worker configuration, logs, statistics and result manifest.
Failed jobs retain partial outputs for diagnosis under the usual scratch rules.
Existing archives stay unchanged.

#### Reevaluate distributed multipoles

Horton and explicit `Distributed_Multipoles` evaluations store full Stone-normalized Cartesian tensors
in `distributed_multipoles` with `traceless = false`. Through rank five this
preserves 56 coefficients per site. The downloadable Horton MOM file contains
the 36 spherical coefficients. Native CamCASP jobs and older Horton runs
without `files.aim_moments` use the spherical MOM data. Existing spherical
rows cannot recover traces by conversion. Reevaluate the saved stockholder
weights to obtain a separate Cartesian result.

The `convention` column records both scaling and component order. Spherical
rows use `Stone`. Cartesian `Stone` uses Stone order and the rank factor
(2ℓ choose ℓ)/2^ℓ. Cartesian `lower_triangular` (default) and
`upper_triangular` store unscaled components. At rank two the lower order
is xx, xy, yy, xz, yz, zz and the upper order is xx, xy, xz, yy, yz, zz.
The xx component represents x² for full moments and x² − r²/3 for traceless
moments. The ORM converts these to Stone scaling for qcp_objects.
SQLite stores site labels as space-separated text in site
order. The API returns a list.

The CamCASP molecular grid controls numerical GDMA integration. For BS-ISA,
qcpAPI uses the molecular grid with overlap-selected neighbors for fitting
and for optional numerical moments. Set `algorithms: {isa: 1}` under `settings`
to fit on local atomic grids, or `grid_algorithm: 1` for local numerical moments.
The settings hash includes these choices. The independent DMP and KLD stages
reuse fitted weights regardless of the native `compute_on_grid` setting.

The partitioning CLI queues a KLD for each stockholder fit during population,
including reused fits missing a KLD. It registers the density worker separately
and sends its `kld_code_tag` at the top level of the population request.
Direct API callers should supply the same field to queue KLD during population.
KLD waits (`-5`) for the fit and its ISA weights. Once ready, it becomes
pending (`-1`). A fit-only client leaves this job queued.

### Run plain ISA and evaluate the multipoles separately

Plain ISA uses tabulated radial densities. Select a HORTON grid and omit
`basis` and `solver`. Every HORTON method saves stockholder weights.
For plain ISA the database stores the fitted densities as binary float64
samples and records the radial grid settings once per fit. DMP and KLD
rebuild the radial points and quadrature weights from those settings and
the element at each site, even when integrating on a different grid.
Omit `lmax` for native ranks 0–5, set it to 4 for ranks 0–4, or use YAML
`null` to skip both native moment calculations and the MOM file.
The [ISA example](examples/isa.yaml) uses `extra_settings: {lmax: null}`.
The original `settings: {lmax: null}` form works too.

Use the updated qcp_orm, qcp_objects, run_horton and qcp_dens with matching
qcpAPI clients and server. For existing SQLite databases, back up the file,
stop workers and the server, preview `qcp_api schema_update --file path/to/database.db`,
then apply the reviewed migration with `--apply --force`. It preserves fit IDs
and analytical weights and adds the two hashes and radial grid storage.
For LISA and MBIS jobs from qcp_run_horton 0.2.0 and 0.2.1, the migration
records the old default of rank 4 when the settings omit `lmax`.

```bash
qcp_api populate -c config.yaml -p grid_setup -f examples/stockholder_grid.yaml
qcp_api populate -c config.yaml -p stockholder -f examples/isa.yaml --force-settings
qcp_api client -c config.yaml -p part --method ISA
qcp_api populate -c config.yaml -p Distributed_Multipoles -f examples/isa_dmp.yaml
qcp_api client -c config.yaml -p Distributed_Multipoles
```

The fit also queues KLD. Use `part_nokld` to leave it queued.
The [DMP example](examples/isa_dmp.yaml) selects all eligible plain ISA fits.
To target a single fit, replace `inherit_all` with its partitioning ID and
remove the method filter.

### Run GISA with both radial bases

Use the qcp_orm revision pinned in `install/qcpAPI_env.yml` with run_horton 0.2.4
and qcp_dens 0.6.2. Install the same qcpAPI revision on server and clients.
Older SQLite databases restrict the allowed methods. Back up the database,
drain workers and stop the server before applying the structural update.
Preview with `qcp_api schema_update --file path/to/database.db` and review
the plan before repeating it with `--apply --force`. Then start the updated server.

Run these commands from the repository root. The [GISA input](examples/gisa.yaml)
queues two independent fits per checkpoint, one with `gbasis0` and one with
`set2-11-ravqz`. Both use `quadprog`, the only GISA solver supported here.

```bash
# Register the 300-point radial grid with insane pruning and rotation seed 37.
qcp_api populate -c config.yaml -p grid_setup -f examples/stockholder_grid.yaml
# Queue both fits and their KLDs. Repeating this reuses matching jobs.
qcp_api populate -c config.yaml -p stockholder -f examples/gisa.yaml
# Queue KLD for all BS-ISA fits, including blocked jobs.
qcp_api populate -c config.yaml -p KLD -f examples/bsisa_kld.yaml
# Evaluate rank five for all eligible fits on the same grid as GISA.
qcp_api populate -c config.yaml -p Distributed_Multipoles -f examples/rank5_dmp.yaml
```

The KLD selector `method` filters the stockholder parents of `partitioning_id: inherit_all`.
All three examples select grid `6ab4789d491c1bc9`. This matches the stored LISA and
MBIS fits and leaves the CamCASP fitting grid and native rank-four moments intact.
To use another grid, replace the hash in all three files.

### Share the density across queued jobs

```bash
# Optional. Queue reference ESPs for all matching surfaces on the same grid.
qcp_api populate -c config.yaml -p esprho -f examples/density_esp.yaml
# Check the queues before starting the grouped client.
qcp_api progress_info -c config.yaml -p KLD --refresh 0
# Work on two independent wave function and grid pairs at a time.
qcp_api client -c config.yaml -p density_eval --batch-size 2 --num-subworkers 2 --num_threads 4
```

The client runs queued Horton fits, independent DMPs, KLDs and grid-based density
ESP maps. It checks for newly eligible jobs after uploading each round. The first
job samples the density. Jobs on the same wave function and grid reuse it while
the group remains on this client, including with `--batch-size 1`.
A different grid or checkpoint requires another evaluation. Scratch files are
removed when the batch finishes. No new fits or evaluations are populated by this command.

Use `--record-id` with wave function IDs to restrict the run. Batch size limits the
number of simultaneous pairs. Thread and memory limits apply per subprocess.
For maximum reuse, run one grouped client with multiple subprocesses. Separate
clients can split a group between uploads and repeat the sampling.

GISA supplies native moments through rank five. As in Horton's moment kernel,
GISA coefficients between −10⁻¹⁴ and zero are rounded to zero for integration.
The client records a warning and preserves the fitted coefficients in the database.

### Choosing a partitioning client

The `part`, `partitioning` and `ElectrostaticPartitioning` clients run the
following stages by default.

| Method | After the native calculation |
|---|---|
| BS-ISA | Distributed_Multipoles followed by KLD |
| LISA, GISA or MBIS | KLD |
| GDMA | None |

Use `stockholder` or `electrostatic_partitioning_only_stockholder` to exclude
GDMA. Both names also work for population with stockholder methods. Client
filters apply to the first table before the server reserves any jobs. Repeating
a field accepts any listed value. Different fields must all match.

```bash
# Equivalent selections for all pending stockholder fits.
qcp_api client -p stockholder --config client.yaml
qcp_api client -p part --filters part_type__stockholder --config client.yaml

# Select only the two Horton methods. The ORM field for part_type is family.
qcp_api client -p part --filters family__stockholder method__LISA method__MBIS --config client.yaml
```

Use `-p part Distributed_Multipoles kld` to request both evaluations explicitly. The registry
reuses the density only for a matching wavefunction and grid. The density worker
verifies the checkpoint digest and quadrature. BS-ISA follow-ups default to a
300-point Treutler–Ahlrichs grid with the `insane` angular preset and rotation
seed 37 (`6ab4789d491c1bc9`). Use
`--evaluation-grid GRID_HASH` to select an existing qcp_dens grid.

Use `grid_id: lisa_default` when populating either DMP or KLD to register and
select the LISA workflow grid automatically. The client also accepts
`--evaluation-grid lisa_default`. To customize the grid, save this as `density.yaml`.

```yaml
records:
  - radial_transform: treutler-ahlrichs
    radial_points: 300
    angular_scheme: pruned
    angular_preset: insane
    rotate: 37
```

```bash
qcp_api populate -p grid_setup --config client.yaml --files density.yaml
qcp_api client -p part --method BSISA --config client.yaml --evaluation-grid GRID_HASH
```

Replace `GRID_HASH` with the density grid's hash. This option leaves the native
CamCASP grid unchanged.

To evaluate a saved solution independently, put the following in `dmp.yaml`.
Omitting `grid_id` from a DMP record is equivalent to `grid_id: inherit`.
For BS-ISA this selects `lisa_default` because its native CamCASP grid cannot
be used by the density worker. Supply a registered density grid hash to override it.

```yaml
records:
  - partitioning_id: 12  # Replace with the ID of the completed fit.
    grid_id: inherit     # Use the fit's grid, or lisa_default for BS-ISA.
    max_rank: 5          # Keep native moments and compute through rank five.
```

```bash
qcp_api populate -p Distributed_Multipoles --config client.yaml --files dmp.yaml
qcp_api client -p Distributed_Multipoles --config client.yaml
```

Population without a records file and explicit `grid_id: inherit_all` pair stockholder fits with
their own checkpoint and compatible density grids. On the original grid, an
existing native result satisfies the request if you omit `max_rank` or specify
its exact rank. This includes migrated LISA and MBIS results. For example, to
request rank five wherever it is missing, use

```yaml
records:
  - partitioning_id: inherit_all  # Select all stockholder fits.
    grid_id: inherit_all          # Cross each fit with every compatible density grid.
    max_rank: 5                   # Require rank five even for migrated rank-four fits.
```

New evaluations default to rank 5. Use explicit parent IDs without
`inherit_all` or pass `--force` to request an independent evaluation even
when native moments match. Repeating an identical independent request reuses
the job. A scalar `wave_function_id` can select a different checkpoint
on the same conformation. Rank limits range from 0 to 5.

Each `Distributed_Multipoles` row has its own positive ID. The partitioning
stores its native moments as a side result with
`side_result_from = 'ElectrostaticPartitioning%<id>'`. The native archive
belongs to that partitioning. An explicit evaluation uses
`side_result_from = 'none'` and owns its run summary and archive.
The worker fills the queued row in place. Only successful rows supply ESP maps.
For ESP, use the result ID
and a surface from the evaluated wavefunction. For result 7, save this as
`map.yaml`.

```yaml
records:
  - distributed_multipoles_id: 7
    surface_id: 3
    rank_mask: max
```

```bash
qcp_api populate -p DMP_ESP_SRF --config client.yaml --files map.yaml
qcp_api client -p DMP_ESP_SRF --config client.yaml
```

Using only `partitioning_id` selects native moments. The two maps have distinct
job keys even if their surface and ranks match.

Automatic distributed ESP maps and comparisons prefer completed Cartesian
moments for each partitioning and wave function, falling back to spherical
moments. The worker converts Cartesian moments to spherical form for ESP
evaluation. Stored tensors and existing maps are preserved. Select a specific
`distributed_multipoles_id` or `dmp_map_id` to override the automatic choice.

#### Conformation coordinates

When a geometry is imported as a `Conformation`, the database preserves atom order
and stores Cartesian coordinates in bohr. It places the origin at the **center of
nuclear charge**, weighting each atom by its atomic number. It then diagonalizes
the charge-weighted second moment of the centered coordinates. The **x, y, and z**
axes follow the directions of smallest, intermediate, and largest spread,
respectively. For a planar, nonlinear molecule, x is perpendicular to the molecular plane.

The eigensolver determines the signs of the axes, and the current implementation
can produce either handedness. Equal spreads leave the corresponding axes
undetermined. Nearly equal spreads make those axes sensitive to small changes in
the geometry.

With the updated qcp_orm precision rules, a new conformation stores the normalized
coordinates to **10 decimal places in bohr** by default. Set `coordinate_decimals`
on an inline conformation record to choose another storage precision. qcp_orm
generates the ID from the ordered elements and a copy of the **stored** coordinates
rounded to **5 decimal places in bohr**. For example, `-0.42291194` and
`-0.42291195` both contribute `-0.42291` to the hash. A value crossing a rounding
boundary can still change the ID.

When importing coordinates with a conformation ID, the constructor verifies
the supplied ID in that coordinate frame. A match preserves the coordinates.
A mismatch raises an error. Omit the ID when creating a new conformation from
edited coordinates. The population client sends the generated ID alongside
the normalized geometry so the server can verify and store it directly.

Workers load serialized rows with `Conformation(**row)`, which checks each
conformation ID against the stored coordinates in their existing frame.

The pinned `run_psi4` optimization worker uses `nocom` and `noreorient` and writes
the optimized XYZ in the calculation frame. Importing that XYZ applies the database
convention to the optimized geometry.

### Looking up the qcpAPI version for a result

A successful result submission records the accepting qcpAPI and qcp_orm versions for
each result row in the fill transaction. The pair `(table_name, row_id)` identifies
the result. A successful rerun updates its link. Databases opened by older servers
can contain missing or stale links because those servers do not record submissions.

Each row in `qcpapi_version` records a version pair's first and latest accepted server
startups as Unix timestamps. Legacy rows have NULL for unrecorded values.
Position zero in the query below is the most recently started pair.

```sql
WITH versions AS (
    SELECT version_key, reported_version, qcp_orm_version, first_used, last_started,
           row_number() OVER (ORDER BY last_started DESC, version_key) - 1 AS versions_back
    FROM qcpapi_version
)
SELECT table_name, row_id, reported_version, qcp_orm_version, first_used, last_started, versions_back
FROM qcpapi_result_provenance JOIN versions USING (version_key)
ORDER BY table_name, row_id;
```

## Usage example
Use `qcp_api` from the installed Conda environment or run `python -m qcpAPI`.
Use `qcp_api --help` to list commands and `qcp_api --version` to identify the
installed build.

### Starting the server
Generate a configuration and set the host and port before starting the server.
The template leaves the port empty.
```bash
  qcp_api run -e # Generate and edit config.yaml
  qcp_api run -c config.yaml
  # Override the server's max_threads setting for this run.
  qcp_api run -c config.yaml --max-threads 8
```

Use `qcp_api restart -c config.yaml` for a compatible upgrade. The launcher
finishes in-flight requests, replaces its Python interpreter, and reloads the
installed packages and configuration. It keeps the process ID and any
`--max-threads` override. When reopening the same database, it checks the
schema and updates the version metadata. Use the same database, storage
directory and server address for workers that are still running.

Worker IDs and running jobs survive startup. Updated clients retry connection
failures before delivery with up to 30 seconds of backoff. A lost response
after a claim or upload may mean the server already committed it. Check the
queue before retrying manually. The first upgrade from a launcher that clears
workers requires a manual stop and start after draining jobs. Older clients
can also fail if they contact the server during the interruption.

If workers have stopped permanently, `qcp_api restart -c config.yaml --reset-workers`
invalidates **all** claims and requeues running jobs according to their parent
states. Stop the workers first. Resetting claims leaves their processes running.

### Updating an older SQLite database

Back up the database before applying schema changes. For direct file access,
stop the server and use `--file`. Run the preview before applying.

```bash
qcp_api schema_update --file path/to/database.db
qcp_api schema_update --file path/to/database.db --apply
```

The command creates missing tables, recreates empty tables with outdated
definitions, and removes the empty legacy `partitioning` tables. After
verifying the schema, it records the installed qcpAPI and qcp_orm versions in
`Meta`.

The update adds nullable `num_bodies` and `genus` columns to `isd_srf` in
place. This change alone needs only `--apply`. Older surfaces keep their IDs
and ESP links. Their topology stays `NULL` until measured, since the vertex
and face counts alone cannot determine both values.

When the preview lists a data migration, use both flags with the updated ORM.

```bash
qcp_api schema_update --file path/to/database.db --apply --force
```

Install the matching qcp_orm and qcpAPI changes together. The partitioning
migration stores method and basis names in lowercase, including named auxiliary
bases. Basis file paths keep their case. The migration preserves wave-function
and partitioning IDs and recalculates settings hashes. If two rows would become
the same job, the preview reports their IDs and the update stops without merging
them. Use the new settings hash for any affected lookup.

The migration preserves native moment and ESP map IDs and records each
partitioning as the producer of its native moments. It copies the wave function,
grid and code tag, and updates the grid constraints for CamCASP. Intermediate
databases with separate evaluation jobs are merged once. Their run summaries
and archive references move to the corresponding result IDs. Unsupported changes
to populated tables remain blocked even with both flags. The update rolls back
if validation fails.

For databases with signed result IDs, migration assigns positive IDs to
reevaluations and updates ESP references and provenance. Older Cartesian
quadrupoles are reordered to lower triangular order. Rows explicitly marked
with historical Cartesian scaling require conversion before migration.

With a running server, the preview uses the versions loaded by that server.
Metadata-only changes apply online. Structural updates require an empty worker
registry. The server checks again after shutdown, applies changes in a transaction
and starts again. Check the server log for the outcome. Add `--force` alongside
`--apply` when the preview requires it. For upgrades that need a different
schema than the running code, drain jobs and use the new installation's
offline `--file` command before starting it.

```bash
qcp_api schema_update -c config.yaml
qcp_api schema_update -c config.yaml --apply
```

### Populating the server
The population script is called through
```bash
  qcp_api populate --property <property> <args>
```
where the properties to add to the database is defined by the ```property``` keyword. 
The script will then create entries for the tables associated to the property and either fill based on provided files or implicitly by inheriting information from existing tables (e.g. a wave functions can inherit molecular or distributed properties).


### Job status and dependencies

| Value | RecordStatus | Meaning |
|---|---|---|
| 2 | filled_by_another | Another calculation supplied the result |
| 1 | succeeded | Calculation completed successfully |
| 0 | failed | Calculation failed |
| -1 | pending | Ready to claim |
| -2 | running | Claimed by a worker |
| -3 | ressources_unsufficient | Insufficient resources for this job |
| -4 | no_run_intended | Placeholder with no independent run planned |
| -5 | waiting_for_parent | A parent is unfinished or required ISA weights are outstanding |
| -6 | failed_parent | A required parent failed, is absent or is itself missing a prerequisite |
| -7 | worker_lost | The previous worker stopped responding or released an interrupted single job |

When the server commits a parent change, it rechecks the affected children
and propagates status changes through their descendants. A failed or missing
parent takes precedence over unfinished parents. All calculation parents must
have positive status before the child can run. The server rechecks rows in
states `-1`, `-5`, `-6` and `-7` at startup and when their parents change.
An eligible retry keeps its lower priority.

Single and batch requests claim matching pending jobs first. Any remaining
batch slots can take matching `worker_lost` jobs. The server checks for stale
heartbeats every minute or sooner if the timeout is shorter. Set
`worker_timeout: 600` in the server YAML to use the default ten minutes.
The monitor runs even if no clients are connected. It waits its turn
behind active writers before checking for expired claims. If SQLite still
reports a busy lock, the monitor retries after at most five seconds. It logs
one warning if the retry is also blocked. It rechecks heartbeats before
releasing stale claims.
Allow enough time for several client heartbeats (`--delay`, default 60 seconds)
and temporary disconnects. Expiration invalidates the old claim. It cannot
stop a calculation on a disconnected machine. Older single claims without a
job identifier require a manual reset after confirming the worker stopped.

### Request timings

The server runs blocking database routes in FastAPI's thread pool. Set
`max_threads` in the server YAML (default 4) or pass `--max-threads`.
This limits concurrent pool work. Scientific worker settings are independent.
Each request has its own SQLModel session.

One server queues its writes, including job claims, heartbeats and the worker
expiry check. Waiting for a turn takes no request thread or SQLite connection.
Uploads stage files before joining the queue and take a separate turn per
result. Population keeps its turn for the whole table. A long queue can
still exceed a client's HTTP timeout. Ordinary reads, previews and file
transfers bypass the queue.

Keep a single server process per database. Other processes bypass this queue.
SQLite retries busy locks for up to ten seconds per lock acquisition on server
and maintenance connections. A persistent lock can still time out. SQLite may
also return busy immediately to avoid deadlock. The server allows an extra
ten seconds during startup and leaves SQLite's journal mode unchanged.
Run schema maintenance with workers stopped.

Each server connection can use about 16 MiB of SQLite page cache on demand.
This reduces early writes during large population requests. In rollback
journal mode those writes can block reads until commit. Very large requests
can still exceed the cache. The setting lasts only for the connection.

Run `curl http://127.0.0.1:8000/timings` to see the current minute and the
previous 59 minutes, grouped by HTTP method, route and model. Each server
process keeps its own counters in memory and starts fresh on restart.

Each group reports request and error counts, bytes received and sent, SQL
statement count and the mean, root mean square and maximum duration in
milliseconds for each phase. Total time starts when the ASGI app receives
the request. Dispatch measures time to database session setup excluding body
reads. Receive and send measure time in the ASGI stream calls. Execute covers
the remaining time. The `writer_queue` metric sums time awaiting a turn inside
the server. The `begin_immediate` metric measures time acquiring SQLite's
writer lock. Both metrics, SQL and dependency cascade times overlap the
request phases. Upstream queuing and client network time are outside the
measurement.

For `POST /job_batch/submit`, `upload_lock_retries` counts extra attempts to
acquire the SQLite writer. `uploads_deferred` counts batch entries left in
the upload queue after those retries ran out. These can occur even when the
HTTP request succeeds. Server logs identify the blocked table and row, wait
duration, and recovery or deferral. Requests holding a write transaction for
at least five seconds also log their route and longest write duration.
These logs can help identify overlapping requests. Writers outside this
server process are invisible to the request tracker.

Uploads stream from the client. The server copies each result to a private
staging directory before acquiring the SQLite writer. The `stage_files` timing
measures this copy within execution. Replacement uploads use a fresh path so
an existing download or a linked side result can still read the old file.
Earlier files can therefore remain on disk after a rerun.

### Previewing a reset

Count running density ESP jobs without changing their status. Operations, progress,
restart and online schema updates require either `-a HOST:PORT` or `-c config.yaml`.
The CLI checks the server once with a two-second timeout before sending the request.

```bash
qcp_api operations reset -c config.yaml -p dns_esp_srf --filters status__-2
qcp_api operations reset -c config.yaml -p electrostatic_partitioning --filters method__bsisa status__-2
```

Table aliases, methods and named wave-function bases accept either case.
Status `-2` means running. Check that the selected jobs have stopped before
resetting them to pending. Applying a reset requires an explicit server and
`--force`. Different filter fields must all match. Repeating a field matches
any of its supplied values.

### Spawning workers
```bash
  qcp_api spawn_workers --config <config_file> --scratch-dir <scratch_directory> --property <property> --num_processes <num_processes>
```
Since the worker is spawned



Start a client to process the pending calculations:
```bash
  python client.py --address 127.0.0.1:8000 --num_threads 4
```
This will start a psi4 client with 4 threads that will process the pending calculations in the database.
You can run this command multiple times to start multiple clients, and on different machines to distribute the calculations (provided the server is accessible from the client).

Check progress in another terminal. Give `-p` one or more table names or aliases.
Each table has its own row. Omit `--refresh 0` for live updates.
```bash
qcp_api progress_info -c config.yaml -p KLD --refresh 0
qcp_api progress_info -c config.yaml -p espdmp MOL_ESP_SRF espcmp MOL_vs_DNS_ESP_SRF
```

`probe_server` remains an alias. Progress counts successes and failures.
`r,f,w` gives remaining jobs (pending, running and retries), failed jobs and
workers active across the server in the last ten minutes. The second group
`wait_prnt,fail_prnt,lost_wrkr` counts jobs waiting for a parent, jobs blocked
by a failed or missing parent and retries after a worker was lost. Live updates
stop when every selected table runs out of remaining jobs.

### Storage by table

```bash
# Inspect the running server's database and measure files under its storage root.
qcp_api storage_info -c config.yaml

# Read a local database snapshot and its recorded file sizes.
qcp_api storage_info --file snapshot.db

# Measure files in a copied storage tree and export exact byte counts.
qcp_api storage_info --file snapshot.db --storage-root ./storage --json
```

The SQLite section lists every application table by allocated size, including
indexes and page overhead. Average and maximum measure the stored row payload,
including overflow pages. The database total includes free pages and SQLite
metadata. This requires SQLite with `dbstat` support.

The recorded file section counts references. Unknown sizes are excluded from
the averages. The disk section measures current file lengths in bytes, including
any compression already applied. `Allocated` gives the filesystem block space
where available. Shared archives and hard links count once per
table and once in the overall disk total. Missing, inaccessible and out-of-root
references appear under `Unavailable`. Unreferenced files are excluded.
The server releases the SQLite snapshot before checking files, so concurrent
uploads or deletes can affect the measurements.

## Accessing server from a different machine
In case the server runs on a machine that requires ssh access one can bind the remote server under a port at the local host:
```bash
ssh -L <port_local_host>:<remote_ip>:<port_remote_host> <username>@<remote_ip>
```
Assuming port 8080 has been bound at local machine we can reach the server via "http://localhost:8080"




# CI tests
Run `pytest` for the essential suite and `pytest --full` to include the extended
regressions. The essential suite exercises both LISA and GISA on `gbasis0`.
The full suite also checks both fits on `set2-11-ravqz`.

Local pytest, CI and the pre-push hook share the default
`-n 3 --dist loadgroup` from `pyproject.toml`. Install `pytest-xdist` in
older environments. To see the slowest phases or override the worker count, run

```sh
pytest --durations=20
pytest --full -n 5 --durations=20
pytest -n 0 tests/test_grand_workflow.py
```

`loadgroup` keeps related stages together so they can reuse their checkpoints.
Reduce the process count on machines with fewer cores or less memory. Individual
scientific jobs can use several threads each. Parallel workers write separate
databases, warning reports and `timings.yml` files under
`tests/scratch/grand_test/gw*/`. A serial run keeps a single database in
`tests/grand_test/`.

Both modes use the active qcpAPI Conda environment. The essential
suite uses density-fitted RHF/STO-3G with the def2-universal-JKFIT auxiliary basis
for H₂O and H₂. It checks the H₂O dipole magnitude and direction against a reference to catch
unit and frame errors, and compares stored multipoles with the worker’s labelled
Cartesian components to verify their order. It also runs a shared H₂ workflow using STO-3G wave functions, a
finite-field polarizability calculation, Horton MBIS, LISA and GISA partitioning,
CamCASP GDMA and BS-ISA, and density, KLD and ESP workers. Surface and map jobs share a
coarse mesh with spacing 0.6. The grand workflow uses 80 Treutler–Ahlrichs
radial shells, 194 Lebedev points per shell, four threads and a 4 GiB
memory limit for each of the Horton and KLD workers. LISA uses `global-cvxopt_custom`. The joined `part` client
keeps Horton's sampled density and passes it to qcp_dens for KLD on the same grid.
The registry holds the density checkpoint for the joined run. The partitioning
archive includes `store_results.yml`.
The partitioning and KLD run summaries record stage timings, sampled idle,
serial and parallel fractions, CPU load and memory usage. Density-derived ESP uses the registered
atom-centred quadrature and samples the potential at the stored mesh vertices.

Deletion includes dependent rows by default. Preview the affected row count with
`POST /delete/ISD_SRF?filters=id--1`. Add `force=true` to apply the deletion.
qcpAPI follows the foreign keys declared by qcp_orm. After the database commit, qcpAPI
removes files inside server storage once their last database reference is gone.
To disable the cascade, pass `--no-cascade` to the operations CLI or `cascade=false` to the API.

### Worker configuration

For YAML jobs, the client asks the installed Psi4, CamCASP, Horton or
qcp_dens worker to generate an example. Each job edits a fresh copy.
An unexpected job type or missing field stops the calculation during
input preparation. The run archive contains the edited worker input.

### Surface maps

Back up existing SQLite databases before upgrading. For a database with `rho_esp_map`,
follow the migration sequence in the pinned qcp_orm README, including schema creation for
the molecular maps. For a complete `_SURF` schema, run
`python install/migrate_surface_names.py DATABASE` followed by
`python install/migrate_kld.py DATABASE` from that checkout. A database already using
`_SRF` with `kld_calculation` needs only the KLD migration.

The physical table families are `DNS_ESP_SRF`, `DMP_ESP_SRF`, `MOL_ESP_SRF`,
`DMP_vs_DNS_ESP_SRF` and `MOL_vs_DNS_ESP_SRF`. In API requests and CLI commands,
the `SRF` component also accepts `SURF` and `SURFACE`, and `DNS` accepts `DENS`, `DENSITY`
and `RHO`. The same spellings work with `_File`, `_Stats`, `_Run_Files` and `_Run_Summary`
suffixes. Use `STA` for `Stats`, for example `DMP_vs_RHO_ESP_SRF_STA`.
The mesh accepts `ISD_SRF`, `IsoDens_Surface` and `isosurf`. Use `KLD`, `KLD_CLC` or
`KLD_calculation` for KLD jobs and append `_Run_Files` or `_Run_Summary` for their children.

Populate an `ISD_SRF` for a completed wave function with a checkpoint. Each row stores
`iso_density`, `spacing` in bohr, `algorithm` and `relative_refinement_prc` directly. The default value of 0.01 allows a maximum
vertex density deviation of 0.01% of the target isodensity. qcpAPI passes this number directly to the
qcp_dens job target `refinement_tol_perc`. NULL disables edge refinement. The worker chooses the bounding box. The settings hash is `setup_id`. Surface and map files use
`.json.xz`; each values-only map references the shared mesh through its vertex, triangle, and normalized-weight hashes.
Population reuses a surface for the same wave function, setup and evaluator.
Since qcp_dens 0.5.1, the worker stores the measured number of connected surfaces
in `num_bodies` and their total genus in `genus`. A closed surface with
through-holes is valid. Version 0.5.2 follows narrow features beyond the initially
refined region at the requested spacing. Resetting a job keeps its existing worker
version. To retry with the new worker while preserving the original, populate
only the affected wave functions and surface settings with `--force`.

You can populate ESP maps as soon as the surface rows exist. This includes failed
and unfinished surfaces. Automatic distributed and molecular maps still need stored
moments to determine the available ranks. Once both map rows exist, you can populate
their comparison on the same surface before either map finishes.

For example, rerun `qcp_api populate -c config.yaml -p esprho -f examples/density_esp.yaml`
to backfill maps skipped by earlier versions. A failed surface gives its maps
`failed_parent` (`-6`). Resetting the surface moves them to `waiting_for_parent`
(`-5`). They become `pending` (`-1`) when all parents succeed. Comparisons follow
the same rules for their two maps. Retry the original surface ID to release its
children automatically. A replacement surface with a new ID needs its own maps.

Once the moment sources exist, the client can generate the mesh and all its eligible maps in one invocation.

```bash
qcp_api CLIENT --config config.yaml --record-id 1 -p isosurf esprho espdmp MOL_ESP_SRF espcmp MOL_vs_DNS_ESP_SRF
```

For completed meshes with existing density references, fill in missing
distributed ESP maps and signed differences across all available cumulative
rank selections. Each mesh uses moments from its own wave function.

```bash
qcp_api client -c config.yaml -p esp_cmp --surface-id 219 220 --batch-size 10 --num-subworkers 2
```

Use `--surface-id all` for all completed meshes. Include `esprho` in the
longer chain above to generate missing density maps too.

### ESP output and temporary maps

Use matching local builds of qcpAPI, qcp_dens, qcp_objects and qcp_global_utils
for these output settings. The density worker must support `MUL_ESP` batches
and `ESP_DIFF`. Each database row retains its own status, timings and statistics.
Downloaded inputs are decoded once into temporary NPZ arrays in the client registry.

```bash
# Compare distributed and molecular moments with an existing reference ESP.
qcp_api client -c config.yaml -p eval_mupo_esp --surface-id 219 --batch-size 10 --num-subworkers 2

# An explicitly populated single-mask job can keep its portable map.
qcp_api client -c config.yaml -p espdmp --record-id 220 --store-map

# Compute statistics for individual distributed maps without writing their values.
qcp_api client -c config.yaml -p espdmp --no-store-map
```

`eval_mupo_esp` expands to `-p isosurf espdmp MOL_ESP_SRF espcmp MOL_vs_DNS_ESP_SRF`
and always keeps only statistics for trials and differences. Use multiple
mesh IDs or `--surface-id all` for all completed meshes. Run density ESP first.
The aliases `multipolar_esp` and `espdmp` select just the distributed-map table.

Each distributed source and mesh gets one job for all cumulative cutoffs,
including the stored molecular sum at the center of nuclear charge.
Standalone molecular moments from the wave function or finite fields get
their own jobs. A comparison uses one such evaluation and one density map.
Grouped jobs store only statistics and run diagnostics. Use an explicit
single mask for a downloadable map.

`--batch-size` limits both the number of surfaces sharing the registry and
the number of evaluations claimed per table at once. Even a batch of one
keeps every cutoff together. Within a batch, evaluations sharing a table
and surface can share a `MUL_ESP` invocation. `ESP_DIFF` also groups by
density reference. Separate groups can run on different subworkers.

Each timing report includes the group's `evaluations`, `batch_size` (number
of individual potentials), `batch_seconds` and
`shared_seconds`, plus the row's incremental `map_seconds` or `comparison_seconds`.
Group timings repeat across rows. Count them once per `batch_id`. After a successful
statistics-only rerun, a previous map file is no longer linked to that row.

### Molecular moments summed from distributed sites

`Molecular_Multipoles` holds Psi4 results (`evaluated_through` equal to
`density` or `energy`) and sums of distributed sites (`distributed`).
Every successful native or independent DMP calculation stores the sum at
the center of nuclear charge. It includes all available ranks, including
the monopole, and retains Cartesian traces when available.

Each standalone `MOL_ESP_SRF` row references a single `molecular_multipoles_id`.
Requesting another center in bohr during population adds one sum per
distributed source at that center. All meshes and rank selections share
it. For an unfinished source, the reserved row has an empty tensor and
its maps wait for the calculation. A successful rerun refreshes every
stored center. Deleting the source deletes its sums.

For an existing database, finish active claims, stop the server and use
matching updated qcpAPI and qcp_orm builds. Back up the database before
applying the migration. It preserves Psi4 IDs, computes the missing sums
and updates map links in place while preserving map and comparison IDs.

```bash
# Inspect the changes first, then migrate the offline database.
qcp_api schema_update --file data.db
qcp_api schema_update --file data.db --apply --force
```

### Map storage settings

The server and client can share one YAML file. Put execution defaults in
the optional `client` section. Explicit command-line switches override the
file. Omitted values use the workflow defaults. The `eval_mupo_esp` shortcut
ignores a configured `store_map: true` and rejects an explicit `--store-map`.

```yaml
# Add these keys alongside host, port and the server settings.
max_threads: 4             # Server request threads
client:
  num_threads: 2           # Threads per calculation
  memory_GB: 4             # Memory per calculation
  batch_size: 4            # Maximum jobs per claim
  num_subworkers: 2        # At most batch_size concurrent calculations
  scratch_dir: /tmp       # Existing directory on the client
  keep_workdir: false
  test: false
  max_iter: 150
  delay: 60                # Seconds between pings
  output:
    store_map: false
    store_surface_density: false
```

The previous top-level `output` section still works. If both are present,
`client.output` takes precedence for each option. Use `--no-store-map`,
`--no-store-surface-density`, `--no-keep-workdir` or `--no-test` to turn
off individual settings for one invocation.

The mesh always retains vertices, faces, normalized weights and metadata.
Use `--no-store-surface-density` to omit the optional vertex densities.
The density ESP contains values, units and mesh hashes. All permanent files
use JSON/XZ. Temporary NPZ maps live in the batch registry, outside individual
work directories. The client removes the registry after the batch, including
on errors and with `--keep-workdir`. Statistics-only differences write no map.

A later comparison can regenerate a trial from its moments, rank mask and
expansion center with the matching qcp_dens version. A statistics-only
rerun detaches any previous download to avoid serving stale values.

To share the integration grid with DMP and KLD, populate `esprho` and finish the
meshes before starting `density_eval` as shown above. Run `esp_cmp` after
the reference maps and moments finish. Mesh generation and the local ESP
correction at the surface vertices still evaluate their own points.

Standalone `esprho` and chained surface clients also cache integration grids
in scratch. Maps with matching checkpoint contents and grid IDs can reuse
the samples across batches. The client keeps up to 1 GiB of recent grids
between batches and removes them on exit.

### Client batching

Batching applies to any supported calculation. For example, one client
can run up to ten queued MBIS fits at a time and evaluate KLD for each
successful fit.

```bash
qcp_api client -c config.yaml -p part --method MBIS --batch-size 10
qcp_api client -c config.yaml -p wfn --batch-size 10 --num-subworkers 2
```

Use `--scratch-dir PATH` to select an existing local directory for job files,
cached inputs and pending uploads. The client defaults to the current directory.
Use `--keep-workdir` to retain each job’s working directory after upload.

The default batch size is 1, with direct result delivery. For sizes 2 through
100 the client claims a block from one table, fetches missing files together,
and prepares every input before dispatch. One subprocess runs the jobs
sequentially by default. Threads and memory are per subprocess.
Use `--record-id ID [ID ...]` to select jobs in the first table.

Each completed result is staged on disk. The client uploads the block in
one request, and the server commits each result separately. Acknowledged
results leave the upload queue. The job registry keeps dependencies for
the next stage until the group finishes.

If SQLite is busy when a batch upload starts a write transaction, the server
retries before publishing files. The batch shares two extra attempts, each
with a ten-second SQLite wait. If the writer stays busy, the queue
retains the unacknowledged results. The `begin_immediate` timing includes
waits that timed out.

After an interrupted upload, stop the original client and run
`qcp_api client -c config.yaml --resume-batch PATH` using the printed queue
directory. This submits saved results and releases unfinished reservations.
Rerun the original command to continue processing pending work.

Each queue contains a `recover.py` script. Run one of these commands with
the qcpAPI environment active after the original client has stopped.

```bash
python PATH/recover.py retry
python PATH/recover.py retry --wait
python PATH/recover.py discard
python PATH/recover.py discard --offline
```

The wait option retries connection failures every 30 seconds. Discard
releases this client's claims and removes the queued copies. Offline
discard deletes the local queue immediately and leaves server claims
to expire. Neither command deletes input files or committed results.

### Surface map sources

Each follow-up uses the same surface and stores its own statistics and run summary. Each stage
also runs independently by selecting its table and pending record ID. For a molecular map, supply
`molecular_multipoles_id` for any stored source. Population also accepts
`distributed_multipoles_id` to select the sum at the nuclear center of charge.
An explicitly selected sum defaults to its own center. Set `expansion_center` to three
coordinates in bohr to override it. `qcp_dens MUL_ESP` evaluates the stored sum
directly and translates Psi4 inputs as needed. Bit `l` in `rank_mask` selects multipole rank `l`.
The API requests `settings.lmax: 5` for new Horton MBIS, LISA and GISA partitionings and keeps that
setting in the partitioning identity. To populate rank five for an older rank-four fit, submit
the original partitioning inputs with `lmax: 5` in `settings`. An explicit `lmax: 4` still
requests rank four. A rank-five MOM file stores 36 spherical coefficients per site.
Omitting `rank_mask` creates a single job with `series=true` through the highest recorded rank up to five. A source with
ranks 0–5 gives masks 1, 3, 7, 15, 31 and 63. Use `rank_mask: max` to request just the highest available cutoff. An integer mask requests
a single map and must select at least one available rank. For example,
`rank_mask: 63` uses ranks 0–5 and `rank_mask: 32` uses only the 32-pole contribution.

Query the four multipolar `_Stats` tables by `evaluation_id`. Each row has a
separate primary key and a `rank_mask`. On the distributed tables,
`molecular=false` selects the site expansion and `molecular=true` selects
the sum. A rank-five distributed job produces 12 rows, and its comparison
produces another 12. The reference `DNS_ESP_SRF_Stats` still uses the map ID.

The migration preserves historical single-mask jobs, statistics IDs, run
summaries and file links. Automatic population creates new grouped jobs
alongside them. To compare a historical individual map, explicitly select
its trial ID. New calculations reporting GRAC energies store `IP`, the
uncorrected `HOMO` and `AC_SHIFT` in Hartree in `WFN_DATA`, keyed by
`wave_function_id`. Existing checkpoints are not retroactively assigned values.

The mesh stores `weight_type` and dimensionless per-vertex weights that sum to one in
`_weights[weight_type]`. `get_areas()` returns one area per triangle in squared mesh units.
`vertix_area_part(i)` returns one third of the summed areas of the triangles incident on vertex
`i`. For `triangle_surfaces`, `get_weights()` divides each vertex's area share by the total
surface area. For `explicit`, it normalizes the supplied weights. ESP means, RMS deviations and regional statistics
use those weights. The minimum and maximum include every vertex, including vertices with
zero weight. The weighted 95th percentile is the smallest deviation covering 95%
of the relevant area. Grouped workers return one statistics record per
potential in `results.yml`. The schema upgrade from `avr` to `mean`
preserves historical values. Recompute older maps to obtain area-weighted summaries. Both comparison run routines compute
the signed trial potential minus the density potential in kJ/mol and summarize those differences.

Each grid-based `DNS_ESP_SRF` row stores its resolved kernel settings. The default
uses a three-iteration Becke switch with an outer radius of 0.2 bohr.
To override it, include `settings: {range_sep: {iterations: 2, radius_bohr: 0.3}}`
in a population record, or use `settings: {range_sep: null}` for unswitched
integration. The evaluator reads this recipe from the row. Changing the switch,
integration grid, or evaluation method changes its SHA-256 `eval_hash`.

Append `kld` to a chain containing `esprho` to evaluate each compatible stockholder partition on the
density ESP integration grid. A newly computed ESP passes its sampled density directly to KLD.
When resuming from a completed density ESP record, the client uses its stored grid ID.

Both suites use a small HF/STO-3G water checkpoint. The full suite checks the
site moments against the worker files and their reconstruction from database rows.
MBIS, LISA, density ESP and KLD share an 80 × 194 test grid in both suites.
The full suite adds distributed water multipoles, alternative basis sets and independent
end-to-end runs, including failed jobs and retained worker directories. Workflow
tests use `install/env_setup.yml` by default. To use a different worker registry,
set `QCPAPI_WORKER_CONFIG`. The macOS workflow runs the essential suite with its
Psi4-only registry when the pushed tip commit contains `[run-tests]`.

### Grand workflow coverage

The grand workflow builds a shared database of scientific results. Exercise different
inputs at the stage where they change the result, such as wave-function methods or
partitioning settings. When several completed parents are interchangeable for a
downstream operation, select one parent by ID and carry that case forward.

Test parent-dependent choices at the population boundary. For example, the ranks
actually stored in a distributed multipole set determine the cumulative cutoffs
available to both distributed and molecular ESP maps. `tests/test_surface_rank_population.py`
checks which rows are queued for each parent and that an unavailable rank is rejected.
Grid catalog and grid-selection tests use their own temporary databases, so candidate
grids from those tests never become inputs to the grand workflow. Register every named
grid, then run the numerical workflow only on the shared test grid. Test the alternative
molecular ESP sources and centers during population and compute one displaced-center case
on the grand workflow mesh. Replay the comparison from its stored inputs and run destructive
cascade checks on a private copy of the populated database.

For the end-to-end ESP check, compute one density reference on one mesh and one GDMA
potential through rank five on that mesh. Compute their signed difference once and
verify it against trial minus reference at every vertex. Additional parent settings
merit a downstream calculation when they exercise different behavior in that calculation.

### Grand workflow results

Running `pytest -n 0 tests/test_grand_workflow.py` replaces `tests/grand_test/`.
Repeated workflow commands call the CLI entry point in the pytest process.
Within each live workflow module, the tests reuse version probes for fixed
commands and a process pool for each requested worker count. Scientific workers
still run in separate processes. Standalone workflow tests also exercise the
installed console script. Two H₂ integration tests start from private copies of
the same completed checkpoint and storage tree.
Open `grand.db` there for the scientific jobs, including the standalone HF and PBE
archives in `Wave_Function_Run_Files`. When a calculation produces another job's
result, both `Run_Files` rows point to the producing calculation's stored archive.
The population and producer-conflict tests use separate databases alongside it.
All uploaded files remain in `storage/`.

The extended water tests share one PBE0/aug-cc-pVDZ checkpoint in `grand.db`.
`test_water_gdma_from_stored_checkpoint` stores native GDMA moments.
`test_water_bsisa_dmp` stores the BS-ISA weights and analytical moments, then
evaluates DMP and KLD on a separate grid. Both fits use a 20 × 50 CamCASP
test grid. The DMP and KLD calculations share a 60 × 110 density grid.
To regenerate just these branches and retain the server configuration, run

```sh
pytest -n 0 --full --inspect tests/test_grand_workflow.py -k 'water_gdma or water_bsisa'
```

`ALL_WARNINGS.txt` groups pytest, client and worker warnings by test and command.
`timings.yml` maps each completed pytest test ID to its outcome and seconds spent
in setup, call and teardown, plus their total. Use these totals to identify slow
tests. A job's `Run_Summary.production_time` measures worker production within
the larger `total_time` interval. Their difference includes per-job overhead and
does not measure idle time separately. Density workers report `job_imports`
for loading the selected controller and `worker_imports` when a separate
interpreter loads that controller under hardware limits. Both are in seconds
in the job's `timing_list`. The latter overlaps the whole-job resource monitor.
Pass `--inspect` to also keep the clients' working files in `scratch/` until the next run.

For LISA, pass `--method LISA --basis gbasis0` to use HORTON-Part's built-in
GISA Gaussian pro-atom basis, or `--basis set2-11-ravqz` for the CamCASP-derived
basis. The `ElectrostaticPartitioning` record stores the selected name in `settings.basis`.

The H and O exponents in `gbasis0` come from [Table 1 of the GISA paper](https://backoffice.biblio.ugent.be/download/2996580/2997710#page=13).

## Dependency checks before pushing

Enable the local hooks in a fresh clone with `git config core.hooksPath .githooks`.
Activate the environment named in `install/qcpAPI_env.yml` before committing
(`conda activate qcpAPI_restore-run`). The pre-commit hook checks this before writing files.
When the installed `qcp_global_utils` provides the shared Git hooks, pre-commit
checks checkout imports and pre-push validates the local Conda recipe through
those helpers.
Before a commit, the refresh hook runs the project's `qcp_api export`
in the environment named by its Conda recipe. It applies the exported Git pins
to the recipe. For qcpAPI it then runs `install/env_setup.py generate` to
refresh the registry and worker recipes. After a successful refresh the hook
stages the project recipe, registry, and generated worker YAMLs together for
the current commit. The reusable refresh command accepts `--recipe` and
`--exporter` for projects with different layouts.

When pushing tags, the pre-push hook queries the destination once. It skips
environment builds and pytest for commits already reachable from a branch
or tag there. For a release tag such as `v0.3.4`, the exact tag reported by
Git must also match. If the hook cannot verify publication or the release
name, it runs the full checks. Branch updates always get the full checks,
including in a push that also creates tags.

The full pre-push check uses a temporary checkout for each distinct commit.
It reports each repository’s Git pin check, each pip availability check,
and each environment install. In a terminal, each check has a heading such as
`Checking run_psi4 Conda environment ...`. A spinner on the line below shows the
latest log output, then disappears as the result is appended to the heading. Redirected output uses one line per
check. The hook prints the path to the full log at startup. On failure, the hook also prints the last few lines and blocks the push.
The hook builds a fresh `test_<recipe name>` qcpAPI environment from the committed
recipe and runs the default pytest suite there. Extended regressions require an explicit local `pytest --full`. It generates a temporary `env_setup.yml`
with the `test_` environment for each scientific worker. A worker release mismatch blocks the push.
For development builds whose version includes the Git revision, the test registry accepts a different
tag-derived version only when both versions identify the same clean revision and no separate revision is pinned.
Missing worker test environments are created from their committed worker recipes.
A successful suite leaves a marker at `.qcpapi-pre-push/environments/<test-environment-hash>/pytest/<commit>`.
The hash covers the test registry and the installed qcpAPI and worker environments. A retry with
the same inputs reuses that success. Manual checks and editable installs run pytest afresh.
A failing build or pytest run blocks the push. The hook rechecks installed local versions on each push. Successful Git hash checks
are recorded under `.qcpapi-pre-push/git-pins/` by remote URL, revision, and
required upstream recipe. Later commits reuse those results. Branch and tag
references are checked on each push. Successful pip availability checks
and environment builds are recorded separately under
`.qcpapi-pre-push/environments/<recipe SHA-256>/`. A qcpAPI source commit can
reuse the qcpAPI and worker results when their YAML files are identical. Changing
a recipe checks that environment again. The registry records which recipes passed
on this machine. Earlier per-commit results are imported when their recipe matches.
Git ignores the registry. Run `git hook run pre-push` to check the working tree afresh.

Choose one flag for a lighter local push. Each mode checks installed versions,
Git pins, and pinned worker recipes.

| Command | Check pip package availability | Build qcpAPI | Build workers |
| --- | --- | --- | --- |
| `git push` | Yes | Yes | Yes |
| `QCPAPI_SKIP_WORKER_BUILDS=1 git push` | Yes | Yes | No |
| `QCPAPI_SKIP_ENV_BUILDS=1 git push` | Yes | No | No |
| `QCPAPI_SKIP_PIP_CHECKS=1 git push` | No | No | No |

Skipped checks remain pending for a later full check. GitHub Actions runs the
full dependency check.

Conda and read access to the private
dependency repositories are required. To simulate the check on your working tree:

```bash
git hook run pre-push
```

Before network access, the hook runs `install/env_setup.py check` in the Conda
environment named by the pushed recipe. A worker version mismatch or dirty build
blocks the push. The hook then runs the exporter's read-only check:

```bash
qcp_api export --check -f install/qcpAPI_env.yml
```

This verifies the running Conda environment and compares the three custom pip
dependencies with the Git revisions in the recipe. It rejects dirty builds. For
local source installs it also verifies the checkout's HEAD and reports staged,
unstaged, or untracked files.

The online checker verifies Git pins and upstream worker recipes. If those are
reachable, it checks pip package candidates for all environments. Conda solves
each recipe once during the actual installation, and `pip check` verifies the result. Other projects can supply just a Conda
YAML and omit `--registry`.

GitHub Actions runs **Install dependency environments** on pushes, pull requests,
and merge queues. Set the repository secret `GH_PAT2` to a token with read
access to the private dependencies. To enforce the result for merges, require
**Install dependency environments** in the target branch's GitHub ruleset.

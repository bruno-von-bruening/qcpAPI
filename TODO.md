

Allow multiple files at once:
Implement merging of file information

- [ ] Make specs for multipoles through finite field (inherited from FF-MolPol!)
- [ ] If server selected add storage lines and create storage directory
- [ ] Make run script that spawn multiple workers

# TODO 
- Population
  - [ ] Add `populate --preview` to report new and reused rows, tag differences and automatic dependencies without persisting jobs, prerequisites or producer registrations. Support `--preview --force` and measure the cost of expanding large requests twice before considering a default preview.
  - [ ] Organize population logic by responsibility so input templates, parent selection, validation and job creation are easy to find and maintain together.
- Client 
  - [x] Simplify the client's `main()` by moving batch selection and workflow-specific setup into helpers.
  - [x] Resolve `ClientSettings` once from the loaded config. Give explicit CLI flags priority over config values, then apply workflow defaults. Cover `eval_mupo_esp` with `store_map: true` in the config.
  - [ ] Dump yaml file 
  - [ ] What to do when no cleaning file is found
  - [ ] save load_user, load_system, load_total_avr
  - [ ] Push abort process from client (if interrupted send kill signal!)
  - [ ] give time stamp to user marker
  - [ ] folder in which every client runs in and drops information
  - [ ] read resources from file
- ORM
  - [ ] Add one shared settings table so dependent calculations inherit applicable settings from their parents by default. Allow explicit overrides and keep the resolved settings reproducible for existing runs.
    - Start with isodensity surfaces and their ESP maps. Define the spacing rule once, e.g. `max(0.10, 0.07 - 0.01 * log10(iso_density))` bohr, and have maps reuse the selected surface.
  - [ ] Make methods lowercase!
  - [ ] Individual wfn table
  - [ ] Change WFN status
  - [ ] Unique constraint in molecular multipoles
  - [ ] make functionals lower case
- Server
  - [ ] track and display timings somewhere (figure out response bottle-necks)
  - [ ] double counting in some populations (e.g. wfn)
  - [x] included wait after response timeout
- Interaction
  - [x] Do move auto_config to config when edit is chosen (and no file already exists)
- General
  - [x] Remove the dirty tag when checking verison of run_psi4!
- [ ] Migrate the local ESP comparison script to a direct qcp_dens command once a release provides it.



# Ideads
make storage, scratch automatically?



Allow multiple files at once:
Implement merging of file information

- [ ] Make specs for multipoles through finite field (inherited from FF-MolPol!)
- [ ] If server selected add storage lines and create storage directory
- [ ] Make run script that spawn multiple workers

# TODO 
- Population
  - [ ] Organize population logic by responsibility so input templates, parent selection, validation and job creation are easy to find and maintain together.
- Client 
  - [ ] Dump yaml file 
  - [ ] What to do when no cleaning file is found
  - [ ] save load_user, load_system, load_total_avr
  - [ ] Push abort process from client (if interrupted send kill signal!)
  - [ ] give time stamp to user marker
  - [ ] folder in which every client runs in and drops information
  - [ ] read resources from file
- ORM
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

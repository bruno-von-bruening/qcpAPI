# ADD
- [ ] construct the tests according to an generic structure (basically testing each command individually, and chainging
  them to step-wise build up database)
- [ ] Provide some pin (hashes) for the dependency conda environments (which should be tested in a from-scratch test!)
      Then when testing local pytest check if the versions match, and provide a warning, run anyway though.


# CLEANUPS
- [ ] avoid all the pydantic basemodel warnings!
- [ ] save KLD run_files in a directory and name it accordingly with id!!
- [ ] Tell test how to run.
- [x] cannot see progress bar for db. (multiple primary keys in KLD_calc)
- [ ] maybe I shouldn't call GDMA hirshfeld partitioning.

# Structure
- [ ] Could put sql_util largely in qcp_orm  as helper functions
- [ ] put all the client stuff into an own folder (e.g. run_routines under client)

# Possible future issues
- Currently KLD_calculation has two primary keys, is that even a good idea? (could assign id and and UNIQUE constraint)


# Wave-function results

- [ ] Have `run_psi4` report a `method_type` tag in its result metadata so qcpAPI can later store it on `Wave_Function`. HF and DFT single points are expected to deliver density-derived molecular multipoles. For other methods, establish which moments the worker actually supplies before making them a requirement.

# Population examples

- [ ] Replace the hand-written YAML templates in `src/server_external/populate/examples.py` with automatically generated examples for `populate --example`. Consider implementing the generator in `qcp_orm` so examples follow the model fields and defaults as they change.

# CI tests

- [ ] From the repository root, run `python install/env_setup.py check` in the qcpAPI Conda environment to compare installed worker versions with the expected versions in `install/env_setup.yaml`.

The macOS workflow runs `pytest` for pushes with `[run-tests]` in the commit message. See [CI tests in the README](README.md#ci-tests) for local and scientific-worker runs.

# Client
```python
    main_record, run_information, other records = compute_function(...)
```
Then process:
```python

```

# Problems
Failures when running multiple workers (likely do to worker timeout). Have to trace the current.
It's probably my timeout restriction which is applied at multiple points!


# Next

# Open-Shell
Currently all wave function are populated according to input (e.g. RHF for all)
Would need to change either the population procedure ore allow for an auto option that assigns automatically (but then
still a problem with UHF vs ROHF)

Major problem: Currently the uid is inchikey  (which only considers charge but not multiplicity!!)
Should I include multiplicity in conformation instead?

WORKAROUND:
* change multiplicity in compound
* change protocol hash.
* Compute and see error and supposed protocol hash
* Change protocol hash and id!
* Remove molecular_polarizabilitity
* Recompute


# Version matches
Maybe I should introduce a hash that describes slqmodel classes (as the package might change but not necessarily the
table that matter...)

# Code tags
For every code I run there should be a --version hash (needs to be managed locally by the code) and should have all the
information to reproduce this package:
* So for python github project use the current commit_hash!
* For run_camcasp I wonder if would also have to manage camcasp version.. leave that for now though.

# Tests
The default suite is intended to finish in under five minutes and includes real worker smoke tests.
Use `pytest --full` for the extended regressions and `QCPAPI_WORKER_CONFIG` to select a different worker registry.

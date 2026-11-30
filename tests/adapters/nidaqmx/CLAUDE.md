# NI-DAQmx adapter tests: rules for working here

- Run by name: `uv run --extra nidaqmx pytest tests/adapters/nidaqmx`.
  They run over `fake_daqmx.py`, and on an NI MAX simulated PCI-6733.
- **The simulated suite runs only on a device that is both named
  `Dev1-sim` and simulated.** Some dev machines have the physical board as
  `Dev1`; check that a test cannot reach it before opening any task.
- **Tests build their own tasks**: `saved_tasks.py` saves a pair from an
  `OutputConfig` as `stacscope_test_*` and deletes them afterwards. Never
  load the instrument's `SPIM_*` tasks from a test. (Production loads them
  from MAX by name; that is the deployment mechanism.)
- The port contract tests (`tests/contract/signal_output_contract.py`) run
  here with a `rig` of this adapter's own.

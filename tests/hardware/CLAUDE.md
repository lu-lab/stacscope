# Hardware suites: read before running anything here

These tests drive the real instrument. **Read `notes/instrument-dev-box.md`
first**: the machine, the wiring, each suite's variables, and the safety
rules as practised.

- **The user runs these**, unless they have given Claude permission for
  this session. Permission never carries over to a new session or another
  machine. When a command is blocked, give the user the exact command.
- Without that permission, Claude may run only the NI suite, and only as a
  rehearsal: `STACSCOPE_HARDWARE=Dev1-sim`.
- Analog output is only ever 0 V. Check every AO sample a script writes.
- Never load the instrument's `SPIM_*` tasks; suites save their own
  `stacscope_test_*` tasks.
- Every camera suite puts back each setting it changes. An improper DCAM
  shutdown can wedge the driver until a reboot.
- None of these runs in the default suite; each skips unless its variables
  are set, and each file's docstring has its exact command.

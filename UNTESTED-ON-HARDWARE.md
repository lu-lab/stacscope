# This branch is untested on hardware

**Branch `untested/hl1-s2-2026-12-10`. Do not merge it into `main` until
the checks below have passed on the instrument.** Read this first, whether
you are a person or a Claude session.

## What it is

It's `main` at `1d5822f` with two pieces of work merged in, both written on
2026-12-10 on a machine with no instrument, no NI-DAQmx and no camera.
The instrument could no longer be reached, and its author was handing it
over to the lab's new users.

1. **HL1, the NI re-arm fix** (branch `claude/hl1-rearm-fix-6859c3`).
   - Before the fix, only the first acquisition of a launch worked on the
     NI board. The plan's "Logging → On the hardware → HL1" has the cause.
   - Now `NiSignalOutput.arm` unreserves and recommits both DAQ tasks
     before every acquisition after the first.
   - **Nobody knows what the galvo and ETL outputs do during that re-arm.**
2. **S2, the simulated Flash** (branch `claude/s2-simulated-dcam-289eaf`).
   - `kind = "simulated_dcam"` runs the real `DcamCamera` adapter over a
     simulated DCAM driver, so a client can be developed with no camera.
   - `config/rig.example.toml` now sets the Flash for the virtual sheet:
     PROGRESSIVE, EDGE, a 1536 × 256 subarray and a 50 µs exposure. The
     static sheet's AREA / SYNCREADOUT, which the optics no longer support,
     is gone.
   - `config/rig.simulated.example.toml` is the same rig with no hardware.

The user asked for them, and approved their acceptance tests. The client
that needs them is `lightsheet-tools`, the replacement for the legacy
LabVIEW virtual sheet. Its own bring-up checklist is in its
`notes/legacy-virtual-sheet.md` §8.

## What has been tested, and what hasn't

**Tested, in simulation only:**
- The default suite, on the merged branch (results below).
- HL1's tests over the fake DAQmx, which now models the bug
  (`tests/adapters/nidaqmx/test_rearm.py`, HR3–HR6).
- The port contract's re-arm tests (HR1–HR2).
- S2's tests over the simulated driver (SD1–SD16), including
  `tests/integration/test_simulated_flash.py`.

**Never run:**
- **HR7:** three or more acquisitions over `Dev1-sim`
  (`tests/adapters/nidaqmx/test_dev1.py`). It needs NI-DAQmx and the NI MAX
  simulated device. It skips without them.
- **HR8:** G13 (`tests/hardware/rig/test_rig_run.py`) now runs two
  acquisitions in one launch, on the instrument.
- Every hardware suite (`tests/hardware/`), on this branch.
- Anything with the Flash in PROGRESSIVE mode. It isn't known whether the
  hardware suites ever ran it that way.

A pass in simulation shows that the code does what the fakes model. It does
not show that the fakes match the hardware.

## What to do, in order

On the instrument's control PC:

1. **Find out which board the control PC calls `Dev1`.** The dev box's is
   a PCI-6733. The instrument's model isn't recorded.
2. **Run the default suite, then HR7 over `Dev1-sim`.** If HR7 fails, stop
   and record it under HL1 in the plan.
3. **Run `tests/hardware/nidaqmx`, then G13 (HR8).** The analog outputs are
   at 0 V in these, so they show that a second acquisition runs, and
   nothing about the galvos.
4. **Check the analog outputs during the re-arm, with a scope and in
   imaging data. This is mandatory before the instrument is used.** The
   procedure is in `notes/instrument-dev-box.md`, "Re-arming the board
   between acquisitions". In short:
   - watch ETL and Scan1–Scan4 from the end of one acquisition into the
     next, starting from values that aren't 0 V;
   - check that the second acquisition's first frames match the first's.
5. **Bring up the Flash in PROGRESSIVE mode.** Go through the ten points in
   the plan's "The simulated Flash (S2) → Bring-up: where the real Flash may
   differ from the simulation":
   - the exposure's rounding;
   - the line interval;
   - the trigger floor against the 4 ms frame period;
   - the subarray read-back (it should be 1536 × 256);
   - the readout direction against the galvo's sweep;
   - frames in flight.
6. **Rerun `tests/hardware/dcam` and G13** with the virtual sheet's
   settings.

Record what you saw, pass or fail, in the plan: under HL1 for steps 2–4,
and under S2's bring-up for steps 5–6.

## When it passes

Merge into `main`, delete this file, and remove the "untested branch" line
from `CLAUDE.md`'s Status.

## If something fails

- **A line jumps or glitches at re-arm.** `instrument-dev-box.md` lists the
  two options to raise with the user. One is ending every COOLDOWN at the
  value the unreserve leaves. The other is the rejected alternative:
  counting free space without unreserving, which must first be shown to
  work on the physical board.
- **The Flash refuses or changes a virtual-sheet setting.** Fix
  `config/rig.example.toml` and the simulated driver together, so that the
  simulation keeps matching the hardware.
- **For a Claude session:** don't merge this branch, and don't call it
  validated, until a person has run steps 1–6 on the instrument and
  recorded the results. Ask the user before changing the re-arm order or
  frequency. The plan's HL1 judgment calls 1–2 explain why they are as they
  are.

## Suite results on this branch

Run on 2026-12-10 on the merged branch, on a machine with no NI-DAQmx and no
camera:

| Suite | Passed | Skipped |
|---|---|---|
| default, 3.14t | 1108 | |
| default, standard 3.14 | 1108 | |
| `tests/adapters/dcam` (simulated driver) | 334 | 106 |
| `tests/adapters/nidaqmx` (fake DAQmx; `Dev1-sim` tests skip) | 78 | 41 |

Nothing failed. The `nidaqmx` skips include HR7, and every test that needs
the real NI-DAQmx driver.

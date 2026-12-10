# STACScope — orientation

Loaded into every session, so it holds only what is true now: status, map,
rules, how to run things. **Keep it that way:** rewrite "Status", never
append to it. Decisions, measurements, test lists and history go in
`notes/architecture-plan.md`. A rule that applies to one folder goes in a
`CLAUDE.md` in that folder (there are some under `src/stacscope/adapters/`
and `tests/`), which loads only when work reaches it.

## What this project is

**STACScope** (*Synchronous Timing, Asynchronous Control & Streaming*;
package `stacscope`, source in `src/stacscope/`) is a Python
reimplementation of the control software for a custom light-sheet (SPIM)
microscope, meant to generalize to other microscopes. It replaces a LabVIEW
Actor Framework application described in thesis Chapter 3. Older notes call
it the "SPIM engine".

**The user is the original author** of the instrument and the thesis, and
the authority on optics, hardware timing and design intent. Ask rather than
guess; they answer precisely.

## Status (2026-12-10)

- **This is the untested branch `untested/hl1-s2-2026-12-10`, not `main`.**
  It merges the HL1 re-arm fix and the simulated Flash (S2). Both were built
  and tested only in simulation. Read `UNTESTED-ON-HARDWARE.md` first, and
  don't merge into `main` until its checks have passed on the instrument.
- Done: M1–M6 (actor runtime, buffer, devices, process boundary, real
  adapters for the PCI-6733 / DCAM / uEye, the WebSocket gateway), the
  buffer recorder, the monitor, the rig config, and device properties
  (DP1–DP36; DPH1–DPH4 passed on the hardware 2026-10-06). Judgment calls
  1–17 in the plan's "Device properties → Built" sections await the user.
- **Hardware testing is paused**, but for one session on the instrument dev
  box (2026-12-08), whose findings HL1–HL8 (the plan's "Logging → On the
  hardware") and judgment calls await the user. **HL1 (on the NI board only
  the first acquisition of a launch worked) is fixed**: `arm` unreserves and
  commits both tasks after a run. **What the galvo and ETL outputs do during
  that re-arm is unmeasured, and must be checked on the instrument before
  it is used** (`notes/instrument-dev-box.md`). HL2: the uEye gets no
  triggers there, likely its wiring. Expect no hardware on any other
  machine.
- Logging (LG1–LG29, the plan's "Logging") is done: `stacscope serve`
  writes a folder per run under the rig config's `[logging] directory`
  (`logs/` by default). Judgment calls in each step's "Built" note await
  the user.
- The simulated Flash (SD1–SD16, the plan's "The simulated Flash (S2)") is
  done: `kind = "simulated_dcam"` runs the real DCAM device over a
  simulated driver, and the examples set the Flash for the virtual sheet.
  Its judgment calls are confirmed. Nothing is in progress. Open items, unordered: HL2–HL8, the session model (expected as a recording session config
  interface), checking a waveform against the cameras' timing floors, ETL
  waveforms, the emergency halt (parked as Claude's undecided proposal in
  the plan's core review). Ask before starting one. **Every build starts
  with an acceptance-test list for the user's approval**; lists live in the
  plan.

## Where things live

- `core/actors/`: the actor runtime (priority mailbox, `ask`, supervision,
  heartbeat, `gated`, `tell_later`).
- `core/protocol/`: message types (frozen dataclasses, registered by name).
  `core/transport/`: msgpack codec, wire, process link (`ProcessHost`, child
  entry point).
- `core/timing/`: `Coordinator`, `TimingSource`, `WaveformSource`,
  `Launcher`. `core/devices/`: `TimedDevice` and the roles `SoftwareTimed`,
  `ImageStreaming`, `Recording`, `BufferRecording`.
- `core/buffer/`: the shared-memory image buffer. `core/recording/`:
  `TIFFRecorder`. `core/ports/`: `Clock`, `SignalOutput`, `FrameCapture`.
  `core/gateway/`: the WebSocket `Gateway`. `core/model/`: empty, reserved
  for the session model.
- `adapters/`: `simulated/` (one of everything), `nidaqmx/`, `dcam/`
  (with `simulated.py`, the simulated Flash), `ueye/`.
- `app/`: rig config (`config.py`, `rig.py`), `serve.py`, and the
  `stacscope` CLI (`serve`, `status`, `start`, `stop`, `relaunch`,
  `watch`). `client.py`: the Python client. `monitor/`: the buffer monitor.
- Tests: `unit/`, `contract/` (port and role contract suites, run against
  every adapter), `integration/`; `adapters/<vendor>/`, `hardware/` and
  `tools/` are left out of the default run.
- `config/rig.example.toml` is the tracked template, and
  `config/rig.simulated.example.toml` the same rig with no hardware; `config/rig.toml` is
  each machine's own and gitignored.

## Working agreements (from the user; they override defaults)

- **Red/green TDD.** Each test goes red before its code goes green. A test
  that passes on the first implementation gets a mutation check: break the
  code on purpose and confirm a test fails. Copy the file first and restore
  from the copy; `git checkout --` also wipes uncommitted work.
- **Separation of concerns, by the three information flows:** hardware
  timing (DAQ buffers), control (actor messages), data (shared-memory
  buffers). No module takes part in more than one flow except at a
  designated seam. Check every design decision against it. **Keep MVC
  separation.**
- **Report before deciding.** When asked to investigate, report findings
  and options with their costs, and let the user choose. Don't fold
  conclusions into the plan uninvited. Say so plainly when a hypothesis
  turns out wrong.
- **Thesis and user over legacy.** The legacy code was experimental and
  built for one configuration: evidence of what was built, not of what is
  wanted.
- **Abstract aggressively, and simulate everything**: new hardware should
  barely touch core logic, and the contract suites enforce it. This means
  keeping implementation-specific requirements *out of* general code. It
  does not mean building extension machinery (plugins, registries, harnesses
  for third parties) for developers who do not exist: propose the cheapest
  mechanism that meets the stated need.
- **The user runs anything that actuates hardware**, unless they give
  permission for one session; it never carries over. An improper camera
  shutdown can wedge DCAM until a reboot. Rules as practised:
  `notes/instrument-dev-box.md`.
- **Documentation is written for its audience** (production code only;
  tests are exempt, and a test's docstring is where its spec lives):
  - *Module and script docstrings* are for users who will not develop the
    software, and are often what `--help` prints: what it is for, how to
    use it. Plain text, no RST, no design argument.
  - *Function and method docstrings* are for callers: what it does, what to
    pass, what comes back, contracts and failures.
  - *Comments* are for whoever modifies the code: rationale, tradeoffs, what
    was tried.
  - The test when unsure: does a caller need it to use the API correctly
    (docstring), or only someone changing the internals (comment)? "X rather
    than Y, because Z" usually puts the "because" in a comment. A short note
    in a docstring is fine when behaviour would otherwise surprise a caller.
  - **Never cite `reference/` in code**: no thesis section numbers or
    paths. It is gitignored. State the fact on its own terms.
- **Naming:** names follow the plan's "Vocabulary" ("image" at the flow
  level, "frame" inside the buffer and grabber; "waveform" for
  WARMUP/MAIN/COOLDOWN, "phase" only for `Phase`; "segment" only for shared
  memory; `setup` / `run` / `teardown`; "actor runtime", not "actor core").
  New component names avoid words that name microscopy hardware, avoid
  portmanteaus on packages we don't extend, and imply no user-facing layer.

## Architecture rules

The plan's "Core invariants" and "Actor core" are the full statement.

- **The parent/child rule:** commands go down, answers and reports go up.
  An actor waits only on its children, as a state, never as a blocking
  wait. Siblings never answer each other. A child reports to its parent
  by its parent's address.
- **An actor reaches another only by an `ActorRef`**, never by holding its
  object or reading its attributes. Only roots and processes that are not
  actors (the rig, a child process's entry point, tests) hold actor
  objects. Raise any other exception with the user, one at a time, before
  writing it.
- **An actor ignores a message it has no use for, told or asked**: no
  answer, no Fault. End every handler's match with `case _: await
  super().handle(msg)`, which passes a `Fault` up (every actor's use for
  one). Be conservative about sending messages.
- A deadline is a message an actor sends itself (`tell_later`). A wait on
  the actor's own hardware is `gated`. A wait on another actor is a state.
- **Messages are serializable by construction**: frozen dataclasses of
  plain data, never live references. Clients may send only types registered
  `@message(client=True)`.
- **A device lists its roles in calling order**: `SoftwareTimed,
  ImageStreaming, Recording`, then the adapter class. Each role wraps the
  ones after it. `TimedDevice.__init_subclass__` enforces the order, and
  `core/devices/__init__.py` explains it.
- A mixin shares the actor's attribute namespace (a role's `_stopping` once
  stopped the whole actor), so name role attributes distinctively.
- **Buffer views pin the segment**: closing a buffer while a view is alive
  raises `BufferError`. Drop frames before closing a reader. A function
  that takes slots `del`s them before an error leaves it, because the
  traceback holds them.
- **Keep rig-config logic inside `app/`.** Nothing outside `app/` imports
  `app.config` or `app.rig` or takes a `RigConfig`. Core and adapters take
  plain constructor arguments and `DeviceSpec`s.
- **No adapter may assume one camera model.** Read a limit or quirk from
  the driver; never write it into the adapter. Docstrings name no model;
  comments may name the camera a fact was measured on.
- **Never copy a vendor SDK's files into the repository.** DCAM forbids
  it, and IDS's licence is unknown. The rules are in each adapter's
  `CLAUDE.md`.
- The core, and the buffer above all, stays OS-agnostic; CI runs Linux and
  Windows. Buffer memory ordering assumes x86-64, by decision.

## Running things

- Run everything through **uv**. `.python-version` pins `3.14+freethreaded`
  (`3.14t`, the target); standard 3.14 is the fallback, and the code must
  be correct on both.
- `uv run pytest`: the default suite. It needs no hardware and no vendor
  SDK, and runs in virtual time (`VirtualClock`). A missing reply waits for
  ever, so a `pytest-timeout` (10 s) failure usually means an expected
  message never arrived.
- **Standard 3.14:** `UV_PROJECT_ENVIRONMENT=.venv314 uv run --python 3.14
  pytest`. `uv run --python 3.14 pytest` on its own reuses the
  free-threaded `.venv`, so it runs 3.14t twice.
- Adapter suites run by name, one per session (the DCAM and uEye modules
  share names): `uv run --extra nidaqmx pytest tests/adapters/nidaqmx`,
  `uv run pytest tests/adapters/dcam`, `uv run pytest tests/adapters/ueye`.
- Hardware suites (`tests/hardware/`) and their variables:
  `notes/instrument-dev-box.md`, which also covers setting up a new dev
  machine.
- **Real-clock tests** (`tests/integration/`, process tests) each have
  their own deadline, and the `host` fixture kills whatever is left. Never
  add a wait there without a deadline.
- Monitor: `uv run scripts/monitor.py <buffer-name>` (add `--demo --fps
  20` for a synthetic producer). It builds `.venv-monitor` on first use,
  because PySide6 has no free-threaded wheel. Don't set
  `UV_PROJECT_ENVIRONMENT` by hand for it; a shell that keeps it sends
  every later `uv run` there.

## Gotchas

- A `VIRTUAL_ENV` pointing at miniconda makes uv warn about a mismatch.
  It's harmless.
- Git Bash's `python` writes cp1252: scripted edits pass
  `encoding="utf-8"`. Long Python scripts in Bash heredocs fail
  unpredictably ("unexpected EOF"): write them to the scratchpad and run
  them. For multi-line replacements, use Edit rather than `sed`.
- `gh` lives in `%LOCALAPPDATA%/Programs/gh/bin`, often off PATH in Bash.
- On 3.14t a process survives a fatal signal it raises on itself
  (SIGSEGV, `os.abort`), so to simulate a crash, kill the process from
  outside.
- An asyncio timer on Windows wakes only on the ~15.6 ms tick.
- More process lessons (a real Ctrl-C in tests, test fakes and roles):
  `notes/claude-workflow-notes.md`.

## Reading, on demand

Don't read the long notes front to back. Find the section you need
(`grep -n '^#' notes/architecture-plan.md`) and read that.

- **`notes/architecture-plan.md`**: the approved architecture, every
  decision and acceptance-test list, by milestone. It is the spec, and
  outranks anything that disagrees with it. Start from "Organizing
  principle", "Core invariants", "Actor core", and for what's next,
  "Subsequent milestones" and "Open items".
- `notes/instrument-dev-box.md`: the hardware machine, wiring, safety rules
  as practised, the hardware suites.
- `notes/claude-workflow-notes.md`: process lessons.
- `notes/spim-engine-walkthrough.md`: what the legacy LabVIEW does. Read it
  only when legacy behaviour matters.
- `reference/` is gitignored and local-only; ask the user for a copy if it
  is missing. `reference/thesis/ch3.md` is authoritative for design intent:
  read the Markdown, since the PDF's text can't be extracted here; fall
  back to `chapter3.tex`. `reference/legacy/` is the original tree,
  read-only; its block-diagram PNGs outrank every description of the legacy
  code (the walkthrough explains them).

## Hardware, for reference

- NI PCI-6733, 100 kS/s AO, regeneration off, digital slaved to
  `ao/SampleClock`: the sole timing authority.
- Hamamatsu ORCA-Flash4.0 V3 over DCAM-API, our own ctypes layer.
- IDS uEye (Thorlabs-branded), hardware-triggered by the DAQ.
- ASI Tiger and µManager are out of scope; µManager would be a client.
- The channel map and the rest: the plan's "Hardware facts".

## Do not

- Re-analyze the legacy LabVIEW binaries for architecture; the walkthrough
  has it.
- Treat the legacy implementation as the specification.
- Run anything that asserts analog or digital output, or triggers a camera,
  without the user's permission for this session.

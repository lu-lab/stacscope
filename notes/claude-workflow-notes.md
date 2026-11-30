# Working with Claude Code on STACScope: process lessons

Lessons that held across sessions, kept in the repository because Claude's
memory is scoped to one project path on one machine: a new machine, or the
same repo at another path, starts with none of it. Anything a future session
needs belongs here, in `CLAUDE.md`, or in the plan, not in memory.

Hardware safety is not here: see `notes/instrument-dev-box.md` and
`tests/hardware/CLAUDE.md`.

## Investigating

- **Turn a suspicion into a fact before reporting it.** In the core review,
  a small scratchpad script on the real clock, with simulated parts only,
  confirmed or killed each suspected bug before it went to the user.
- **Absence of evidence is weak evidence.** The first session concluded the
  legacy code had no Record path because a field was missing from the file
  it checked; the field was on a different file (`Send *.vi` terminal
  labels, not the message's `.lvclass` blob). When an investigation of an
  opaque format concludes "X does not exist", say it is provisional and
  check a second source: the editor, a design document, or the user.
- **Front-load authoritative sources.** The thesis chapter, and later the
  VI documentation export, settled in minutes what string extraction had
  inferred over hours. Get them in early.
- **Parallel agents suit a large unfamiliar tree.** Several Explore agents,
  each on one subtree, kept raw dumps out of the main context. Give them the
  known pitfalls, not just the technique, or they repeat the same wrong
  turn.
- **Reviewing code against a newly named rule finds things.** Once the
  parent/child rule was named, checking the code against it turned up
  `_relaunch` blocking and sibling refs leaking down.

## Testing

- **Mutation-check anything that passes without a real red.** It found a
  stale-`ActorRef` runtime bug, a failed file close that could leave a
  shutter open, vacuous assertions, and a bounded-wait backstop masking the
  hang it was added for. Beware defensive bounds that hide a bug from the
  check. Copy the file before breaking it, and restore from the copy:
  `git checkout --` once wiped uncommitted work (2026-10-05).
- **A test fake that mixes in a role and overrides the same hook shadows
  the role.** Put the fake's hardware half in a class beneath the role.
- **A real Ctrl-C can be tested on Windows.** Run the target in a hidden
  console of its own (`CREATE_NEW_CONSOLE` + `SW_HIDE`) from a host script
  that calls `SetConsoleCtrlHandler(None, False)` before starting it (the
  agent's shell starts processes with Ctrl-C ignored, and that is
  inherited), then `GenerateConsoleCtrlEvent(0, 0)`. See
  `tests/integration/ctrl_c_support.py`.
- **Green on standard 3.14 needs `.venv314`** (see `CLAUDE.md`). Claims
  made with `uv run --python 3.14` alone ran 3.14t twice.

## Legacy code

- Naming and duplication marked dead code reliably in the LabVIEW tree:
  `_v2` suffixes, `.backup.vi`, `testing*.vi`, and near-identical parallel
  folders.
- The block-diagram PNGs outrank every description of the legacy code. How
  to read them is in the walkthrough's "Sources and confidence".

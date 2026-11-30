# The DCAM adapter: rules for working here

The full record is in the plan's "5c", "5e" and "The DCAM SDK licence".

**The DCAM SDK licence** (the DCIMG SDK has the same terms):
- Never copy any part of the SDK into the repository: headers, samples,
  `dcamapi4.py`.
- Every DCAM file (here, `tests/adapters/dcam/`, `tests/hardware/dcam/`)
  carries the comment `# For end use and not for commercial purposes.`
- No copyright line or licence on those files: the licence forbids
  claiming copyright in a derivative work.
- Keep the layer thin: property IDs are looked up by name at runtime, never
  hard-coded from the header.

**Working here:**
- Windows only. Tests are in `tests/adapters/dcam/`, over a fake of the
  DLL's function table, and run by name: `uv run pytest
  tests/adapters/dcam`.
- Settings are the device's property table (`read_properties` /
  `write_property`), not port methods. The table reports the nominal limits
  DCAM returns, and the core refuses values outside them even where DCAM
  would round.
- The adapter assumes no camera model: whatever a camera reports, read it
  from the driver.

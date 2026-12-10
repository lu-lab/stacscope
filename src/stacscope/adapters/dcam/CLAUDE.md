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
- Windows only, except `simulated.py`: a simulated library in place of the
  DLL's function table, and `SimulatedDcamCamera` over it (rig kind
  `simulated_dcam`), which runs anywhere. It is shipped, and it is also
  the adapter's test double: `tests/adapters/dcam/` runs over it, by name:
  `uv run pytest tests/adapters/dcam`. The default suite runs the
  simulated camera in a rig.
- Settings are the device's property table (`read_properties` /
  `write_property`), not port methods. The table reports the nominal limits
  DCAM returns, and the core refuses values outside them even where DCAM
  would round.
- The adapter assumes no camera model: whatever a camera reports, read it
  from the driver.

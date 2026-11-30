# The uEye adapter: rules for working here

The full record is in the plan's "5f — the uEye camera".

- Built on IDS's `pyueye` (BSD-3). **No IDS file goes in the repository**:
  the licence of IDS's own files is unknown.
- Pixel formats are RAW8 and RAW10 only. Device time is the driver's raw
  stamp (end of transfer).
- Tests are in `tests/adapters/ueye/`, over `fake_ueye.py`, and run by name,
  not in the same pytest session as the DCAM suite: `uv run pytest
  tests/adapters/ueye`.
- The adapter assumes no camera model: whatever a camera reports, read it
  from the driver. Docstrings name no model; comments may name the camera a
  fact was measured on.

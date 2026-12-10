# DCAM adapter tests: rules for working here

- **The DCAM SDK licence** (the DCIMG SDK has the same terms): never copy
  any part of the SDK here. Every file carries `# For end use and not for
  commercial purposes.` and no copyright line. The plan's "The DCAM SDK
  licence" has the policy.
- The tests run over the simulated library,
  `src/stacscope/adapters/dcam/simulated.py` (shipped: rig kind
  `simulated_dcam`). It numbers properties unlike the real header on
  purpose, so an ID hard-coded in the adapter fails. Keep it that way.
- Run by name, and not in the same pytest session as the uEye suite:
  `uv run pytest tests/adapters/dcam`.
- The conformance tests check our structs against an installed SDK when
  `STACSCOPE_DCAM_SDK` / `STACSCOPE_DCIMG_SDK` name its folder, and skip
  otherwise. `dcimg_reader.py` reads recorded files back over
  `dcimgapi.dll`.

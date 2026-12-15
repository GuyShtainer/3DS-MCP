# Quick start: a two-core app

A two-core app needs the second core, the 804 MHz speed and the extra cache. Only an installed `.cia` can claim
them, so it is built and sent as a `.cia` ([quickstart-cia.md](quickstart-cia.md)). In `app.rsf` set `CpuSpeed : 804MHz`,
`EnableL2Cache : true` and `CanAccessCore2 : true` (the test app's `app.rsf` is a working example).

To read counters without a socket, link the debug helper (`debugprobe/INTEGRATION.md`):

- Build once with `make MCPPROBE=1` for the test build; a plain `make` removes every hook (the macros expand to nothing).
- Let `3ds-mcp init /path/to/my-app` write the manifest from your built `.cia` ([init.md](init.md)), or put `probe = {}` in the manifest by hand ([examples/two-core-app/app.toml](examples/two-core-app/app.toml)); the debugger-side
  symbols of the helper are in `debugprobe/ABI.md`.
- Run [examples/two-core-app/recipes/timing.toml](examples/two-core-app/recipes/timing.toml): it reads the helper's
  status, counters and log. The helper writes only in `sdmc:/3ds-mcp/probe/<first 8 characters of process_name>/`
  and never asks for the second core.

The rest of the helper (input overrides, the 13 wrapped functions) is in [examples/helper-v2/README.md](examples/helper-v2/README.md).

What an emulator cannot tell you: second-core contention and the 804 MHz budget. A timing claim is finished only
after the same recipe runs on a New 3DS.

The probe tools (`n3ds_probe_status`, `n3ds_probe_counters`, `n3ds_probe_log`) are on the server only when two things
hold: the tool group is `all` (the default when nothing is set; `3ds-mcp setup --tools all`) and the calibration file
`calibration.toml` in the state folder has `[flags.probe_files]` with `on = true` and `cleared = "RESULTS.md <yyyy-mm-dd>"`.
With the flag off, `n3ds_recipe_check` answers `recipe_hidden` ("n3ds_probe_status is not built in this server") for a
recipe with an `expect_probe` step.

Needs the console: install, launch and every `expect_probe` step. Checking the recipe (`n3ds_recipe_check`) does not.

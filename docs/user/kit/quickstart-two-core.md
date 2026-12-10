# Quick start: a two-core app

A two-core app needs the second core, the 804 MHz speed and the extra cache. Only an installed `.cia` can claim
them, so it is built and sent as a `.cia` ([quickstart-cia.md](quickstart-cia.md)). In `app.rsf` set `CpuSpeed : 804MHz`,
`EnableL2Cache : true` and `CanAccessCore2 : true` (the test app's `app.rsf` is a working example).

To read counters without a socket, link the debug helper (`debugprobe/INTEGRATION.md`):

- Build once with `make MCPPROBE=1` for the test build; a plain `make` removes every hook (the macros expand to nothing).
- Put `probe = {}` in the manifest (`debugprobe/INTEGRATION.md` names an optional symbol for the debugger side)
  ([examples/two-core-app/app.toml](examples/two-core-app/app.toml)).
- Run [examples/two-core-app/recipes/timing.toml](examples/two-core-app/recipes/timing.toml): it reads the helper's
  status, counters and log. The helper writes only in `sdmc:/3ds-mcp/probe/<first 8 characters of process_name>/`
  and never asks for the second core.

The rest of the helper (input overrides, the 13 wrapped functions) is in [examples/helper-v2/README.md](examples/helper-v2/README.md).

What an emulator cannot tell you: second-core contention and the 804 MHz budget. A timing claim is finished only
after the same recipe runs on a New 3DS.

Needs the console: install, launch and every `expect_probe` step. Checking the recipe (`n3ds_recipe_check`) does not.

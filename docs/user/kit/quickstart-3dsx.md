# Quick start: a .3dsx app

A `.3dsx` is never installed. The console's Homebrew Menu loads it from the network.

1. Build the `.3dsx` and its build record ([build-record.md](build-record.md)). Commit first.
2. Write a manifest for the project (or start from `3ds-mcp init /path/to/my-app --title-id <16 hex digits>`, see [init.md](init.md); a `.3dsx` gets a manifest and a recipe that sends it and runs it) ([examples/threedsx-app/app.toml](examples/threedsx-app/app.toml)). Its `repo` names
   your project folder; the file you send must lie inside it. Put it in the state folder as `manifests/<name>.toml`
   and call `n3ds_manifest_accept` with the name. The guard window on your computer asks you once.
3. Open the Homebrew Menu's network loader on the console and leave it waiting.
4. Ask Claude to call `n3ds_3dsx_run` with `local_file` (your `.3dsx`), `args` (up to 16 strings, each at most 128
   characters) and, optionally, `route="3dslink"` (the default). If only the menu is up, the tool presses Y for you.

The route `route="hbldr"` (a loader title that starts the file with no menu) answers `not_built` today: use `3dslink`.
([examples/hbldr-host/app.toml](examples/hbldr-host/app.toml) is the manifest that route will need.)

A `.3dsx` that needs the second core, the 804 MHz speed or the extra cache must be a `.cia`
([quickstart-two-core.md](quickstart-two-core.md)); the loader cannot grant them.

Needs the console: every step after step 2. Steps 1 and 2 (building, writing the manifest) run on your computer.

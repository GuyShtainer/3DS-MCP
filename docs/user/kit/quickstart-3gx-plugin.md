# Quick start: a 3GX plugin

> Only for software you own or made yourself, on your own console.

1. Build the `.3gx` and its build record ([build-record.md](build-record.md)); the tool refuses a file that is not a clean, committed build of a manifest project. A scan of the file names any reach beyond an ordinary plugin and then needs your yes at the guard window.
   The server sends it as given; it does not build it ([the-server-does-not-build.md](the-server-does-not-build.md)).
2. Turn the plugin loader on in the Rosalina menu, once, by hand ([hand-setup.md](hand-setup.md)). Without it:
   `plugin_loader_off`, and the answer says to turn it on and ask again.
3. Write the manifest of the title the plugin runs in (`3ds-mcp init /path/to/my-app --kind plugin-target --target-cia <the title's .cia>` writes one; an encrypted `.cia` is refused, so pass `--title-id` and `--process-name` instead, see [init.md](init.md); or by hand: [examples/plugin-target/app.toml](examples/plugin-target/app.toml)).
   The title is one this link installed or one listed in `kit-allow.txt`.
4. Look at the title first without the plugin ([examples/plugin-target/recipes/look.toml](examples/plugin-target/recipes/look.toml)).
5. Call `n3ds_plugin_run` with `local_3gx` (the file), `app` (the manifest's name) and, if you want, `catch=true`. It
   arms the plugin for the title's next load (once, not kept) and starts the title in one call. Look again with the same recipe.
6. `n3ds_kit_status` with `undo_all=true` removes what the kit placed.

No recipe step runs a plugin yet; the tool call is the step.

Needs the console: steps 5 and 6.

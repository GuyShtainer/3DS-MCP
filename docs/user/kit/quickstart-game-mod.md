# Quick start: a game mod (file replacement)

> Only for software you own or made yourself, on your own console.

A mod is a set of files the console's loader puts in place of the title's own for one run.

1. Turn game patching on in Luma's settings, once, by hand ([hand-setup.md](hand-setup.md)). Without it: `game_patching_off`.
2. Write the manifest of the target title ([examples/mod-target/app.toml](examples/mod-target/app.toml)); the title is
   installed on the SD card and is one this link installed or one in `kit-allow.txt` (a line to write by hand, [hand-setup.md](hand-setup.md) step 3).
3. Take a save copy first (`n3ds_kit_save` with `title` (the manifest's name), `op="out"`, and `ext_out`). Only a `code.ips` run needs it: without the copies it is refused with `mem_no_save_copy`; copy anyway.
4. Look at the title unmodified ([examples/mod-target/recipes/look.toml](examples/mod-target/recipes/look.toml)).
5. Call `n3ds_mod_run` with `files` (a map: a path under the title's `romfs/` to a local file of yours), `app` and, if you want, `catch=true`.
6. `n3ds_kit_status` with `undo_all=true` removes the files.

A `code.ips` patch works only for a title this link owns, needs your yes at the guard window every time, and the run
is tagged "code patched". For a title that is only listed, `code.ips` answers `kit_refused` today; the `code_ips` mark
in `kit-allow.txt` already parses, and the kit build that honours it does not exist yet.

No recipe step runs a mod yet; the tool call is the step.

Needs the console: steps 3 to 6.

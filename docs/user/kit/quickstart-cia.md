# Quick start: a .cia app

1. Build the `.cia` with no save data (its save size is 0) and write its build record ([build-record.md](build-record.md)).
2. Write the manifest (or start from `3ds-mcp init /path/to/my-app`, see [init.md](init.md)) ([examples/cia-app/app.toml](examples/cia-app/app.toml)); save it in the state folder as
   `manifests/<name>.toml`, change every value marked "yours", then `n3ds_manifest_accept` with the name.
   Use a title id of your own, not a real title's.
3. Optional: to read a global of your app through the debugger, add `symbols = ["g_frame"]` and a table
   `[symbol.g_frame]` with `address = "0x..."` (from `nm` on your ELF), `size = 4` and `type = "u32"` to the manifest;
   a rebuild moves addresses, so re-read them. Then a recipe step `expect_memory` with
   `check = { op = "advances", gap_ms = 500 }` shows the counter moving. (Examples under `examples/` carry no symbol tables.)
4. Check the file without the console: `n3ds_cia_inspect` with the path and the app name reads the `.cia` and tells
   what the install would do.
5. Check the recipe without the console: `n3ds_recipe_check` plans it and lists the tools it would call
   ([examples/cia-app/recipes/smoke.toml](examples/cia-app/recipes/smoke.toml); the recipe format is in
   `threeds_mcp/recipes/FORMAT.md`). The recipe has no `preflight` step: `n3ds_preflight` is in the tool group `all`
   only, and a recipe that uses it is `recipe_hidden` in the default group.
6. Install: `n3ds_title_install` with `path`, `app`, and `replace` of `own` (the default: only a title this link
   installed), `never` or `any`. The first install of a manifest asks you at the guard window. A system title, a
   running title or a protected title is refused by the console.
7. Run: `n3ds_launch` with `app`, or run the whole recipe with `n3ds_recipe_start` and `n3ds_recipe_next`, and
   `n3ds_recipe_end` to finish. Remove the title with `n3ds_title_delete`; list what is installed with `n3ds_title_list`.

An installed title of your own has no save data. A title that needs a save is
[quickstart-game-saves.md](quickstart-game-saves.md).

Needs the console: steps 6 and 7. Steps 1 to 5 run on your computer.

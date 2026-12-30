# Quick start: a title with save data

> Only for software you own or made yourself, on your own console. The save tools have not been tried on a real console yet.

The link installs only a `.cia` with no save. A title with a save is put on the console by hand, then the kit app
moves its save.

1. Do [hand-setup.md](hand-setup.md) once (kit app, `kit-allow.txt`, protect list). Put your title's id in
   `kit-allow.txt`; the title must be installed on the SD card.
2. Write its manifest ([examples/game-saves/app.toml](examples/game-saves/app.toml)) and accept it.
3. Check the setup: `n3ds_kit_status` shows the kit's allow-lists, whether the plugin loader and game patching are on,
   and the journal's last lines. It changes nothing; with `undo_all=true` it undoes every change the kit made.
4. Copy the save out before any test: `n3ds_kit_save` with `title`, `op="out"`. The other ops are `in` (put a copy
   back; `copy` is its number, `0` is the newest this server recorded), `wipe`, `ext_out` and `ext_in` (the same for
   the title's extra data). An `in` with no copy on record is refused (`bad_argument`).
5. Run the title ([examples/game-saves/recipes/look.toml](examples/game-saves/recipes/look.toml)).
6. Put the save back with `n3ds_kit_save` `op="in"`.
7. `n3ds_kit_locale` with `title`, `region` and `language` (or `clear=true`) sets or clears the title's Luma locale file.
   It needs game patching on (`game_patching_off` otherwise) and is undone by `n3ds_kit_status` with `undo_all=true`
   or by the next run's first kit write.

Every kit tool answers `kit_absent` until the reviewed kit app is installed. There is no recipe step for the kit
tools yet; call them between recipe runs.

Needs the console: everything from step 3.

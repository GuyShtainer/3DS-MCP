# Hand setup, once

These steps are yours, at the console and with the SD card in a card reader. The server cannot do them and never
will: they decide what the kit app may touch. The wording of Luma's and FBI's menus is theirs; their own
documentation wins if it differs from the words here.

## 1. The kit app and its protect list

1. Install the reviewed kit app build (the one in the reviewed list, `kitapp/REVIEWED-HASHES.txt`). The server checks
   that hash only when the build goes in through `n3ds_title_install` (a link install: an unreviewed build is refused
   with `kit_hash_unreviewed`). An FBI install is not checked by the server, so you check it: run `shasum -a 256` on the
   `.cia` and compare it with a line of `kitapp/REVIEWED-HASHES.txt` before you install it. Nothing reads the installed
   build's hash back afterwards.
2. On the SD card open `/luma/mcp/mcp.ini` and add the kit app's title id, `000400000f3de800`, to the line `protect =`: ids are 16 hex
   digits, separated by commas, no spaces, and in lower case (an upper-case digit makes the whole file count as
   damaged, and a damaged file denies everything, so the link goes dead). A protected title cannot be deleted or
   replaced over the link.
3. To update the kit app later: take its id off the protect list, install the reviewed build, put the id back.
4. Tell the server about the kit app. Write a manifest for the kit title (title id `000400000f3de800`, which the manifest accepts in either case; copy
   [examples/kit-app/app.toml](examples/kit-app/app.toml), which has that id, `save_size = 0` and
   `process_name = "3DS-MCP"` already set: the console lists the first 8 characters of the built title, not the menu name
   "3DS-MCP kit", so the manifest must say `3DS-MCP`; set your own `writable`, `logs` and `repo` values), save it in the state folder as `manifests/<name>.toml`, call `n3ds_manifest_accept` with
   the name (the guard window asks you once), then **restart the server**. The server builds its kit client once, at
   start, and only if a reviewed hash exists and an accepted manifest names the kit title. Without both, every kit
   tool answers `kit_absent`.

## 2. The fixture

A fixture is a second small title of yours with a save size, for tests that touch saves. Install it with FBI. Only titles
installed on the SD card work; a game-card title is out. The fixture also needs its own line in `kit-allow.txt` (step 3).

## 3. The allow list

On the SD card edit `/luma/mcp/kit-allow.txt` (nothing but you ever writes it). One title per line:

```
# a comment
0004000000123400
0004000000123500 code_ips
```

A line is 16 hex digits, and may carry one space and the word `code_ips` after it. Blank lines and `#` comments are
fine. The kit app refuses the whole file on any other word, a second mark, a bad id, a repeated id, more than 256
lines or more than 16384 bytes. The `code_ips` mark is read today, but a code patch of a listed title is not built
yet (the answer is `kit_refused`); an owned title (installed over the link) needs no line here.

## 4. Luma's settings

- Hold SELECT at power-on to open Luma's settings; turn game patching on; press START.
- In the Rosalina menu (L+Down+SELECT in-game, or its own menu entry) turn the plugin loader on.
- For a sysmodule only: tick "Enable loading external FIRMs and modules" ([quickstart-sysmodule.md](quickstart-sysmodule.md)).

## 5. Check it

On your computer run `3ds-mcp doctor` first. It reads only: it prints one line per check, each one ok, a fix, or
"not checked" (a thing only the kit app can report). Exit code 0 means no line names a fix; it does not mean everything
is ready, because the "not checked" lines are never looked at. Exit code 1 means at least one line names a fix: do that
fix and run it again. Run it with the server stopped: a running server holds the console's link and the doctor then
cannot ask the console.

Then ask Claude to call `n3ds_kit_status`. It shows the allow lists and whether the plugin loader and game patching are
on. Anything off is named; `kit_absent` means step 1 is not done, or the kit manifest of step 1.4 is not accepted, or the
server was not restarted after it.

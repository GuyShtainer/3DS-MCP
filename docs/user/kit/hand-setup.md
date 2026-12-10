# Hand setup, once

These steps are yours, at the console and with the SD card in a card reader. The server cannot do them and never
will: they decide what the kit app may touch. The wording of Luma's and FBI's menus is theirs; their own
documentation wins if it differs from the words here.

## 1. The kit app and its protect list

1. Install the reviewed kit app build (the one in the reviewed list, `kitapp/REVIEWED-HASHES.txt`) with FBI. An
   unreviewed build is refused with `kit_hash_unreviewed`.
2. On the SD card open `/luma/mcp/mcp.ini` and add the kit app's title id to the line `protect =`: ids are 16 hex
   digits, separated by commas, no spaces. A protected title cannot be deleted or replaced over the link.
3. To update the kit app later: take its id off the protect list, install the reviewed build, put the id back.

## 2. The fixture

A fixture is a second small title of yours with a save size, for tests that touch saves. Install it with FBI. Only titles
installed on the SD card work; a game-card title is out.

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
yet (the answer is `not_built`); an owned title (installed over the link) needs no line here.

## 4. Luma's settings

- Hold SELECT at power-on to open Luma's settings; turn game patching on; press START.
- In the Rosalina menu (L+Down+SELECT in-game, or its own menu entry) turn the plugin loader on.
- For a sysmodule only: tick "Enable loading external FIRMs and modules" ([quickstart-sysmodule.md](quickstart-sysmodule.md)).

## 5. Check it

Ask Claude to call `n3ds_kit_status`. It shows the allow lists and whether the plugin loader and game patching are
on. Anything off is named; `kit_absent` means step 1 is not done.

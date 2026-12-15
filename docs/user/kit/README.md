# Test your own 3DS app with the server

These pages are for a developer who builds a 3DS app and wants Claude to install it, run it, look at it and read its
logs on a real New 3DS over Wi-Fi. Each quick start is short: what to build, what to write, which tools to call, what
the server answers when it says no.

Pick the kind of thing you build.

| You build | Read |
|---|---|
| A `.3dsx` homebrew app | [quickstart-3dsx.md](quickstart-3dsx.md) |
| An installable `.cia` app | [quickstart-cia.md](quickstart-cia.md) |
| An app that needs the second core (two-core app) | [quickstart-two-core.md](quickstart-two-core.md) |
| A title with save data | [quickstart-game-saves.md](quickstart-game-saves.md) |
| A 3GX plugin | [quickstart-3gx-plugin.md](quickstart-3gx-plugin.md) |
| A game mod (file replacement) | [quickstart-game-mod.md](quickstart-game-mod.md) |
| A sysmodule (a background module) | [quickstart-sysmodule.md](quickstart-sysmodule.md) |
| An Old 3DS target | [old-3ds.md](old-3ds.md) |

Shared pages.

- [hand-setup.md](hand-setup.md): the one-time steps you do by hand on the console and its SD card.
- [init.md](init.md): `3ds-mcp init <project>` writes a first manifest and recipe from your built files.
- [build-record.md](build-record.md): the lines your Makefile needs so the server accepts a build.
- [the-server-does-not-build.md](the-server-does-not-build.md): why the server only sends what you built.
- [cannot-be-tested.md](cannot-be-tested.md): what this setup cannot test.
- [when-a-tool-says-no.md](when-a-tool-says-no.md): the kit's refusals and what each one wants.
- [examples/](examples/): a manifest and a recipe for each kind; the test suite loads every one with the real loaders.

Before any of this: the console runs Luma3DS with the Rosalina-MCP add-on, and `3ds-mcp setup --host <console-ip>` has
been run once on your computer (`3ds-mcp setup --help`). The server never needs your console's address in a file you commit.
Pairing is done once with `3ds-mcp pair <console-ip> <code>`; the code is on the console's screen and is never
written into a page, a commit or a chat. Then run `3ds-mcp doctor` on your computer: it reads only, and prints one line
per check, each one ok, a fix, or "not checked" (something only the console or the kit app can say). Exit code 0 means
no line names a fix; it does not mean ready, since the "not checked" lines are never looked at. Exit code 1 means a
line names a fix: do it and run the doctor again. Stop the server first: a running server holds the console's link.

The state folder these pages mention is `~/.local/state/3ds-mcp` (or the folder named by `THREEDS_MCP_STATE_DIR`).
A manifest goes in `<state folder>/manifests/<name>.toml`; a recipe goes in `<state folder>/recipes/<app>/<name>.toml`.

A tool name in these pages is the name Claude sees. Use `n3ds_manifest_accept`, `n3ds_recipe_check`, and the rest
as written. The kit tools (`n3ds_kit_status`, `n3ds_kit_save`, `n3ds_kit_locale`, `n3ds_plugin_run`, `n3ds_mod_run`)
show only in the tool group `all` (`3ds-mcp setup --tools all`) and say `kit_absent` until a reviewed kit app is
installed, its manifest is accepted and the server is restarted (hand-setup.md).

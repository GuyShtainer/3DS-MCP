# 3DS-MCP

*Formerly L3DSMCP; renamed on 2026-10-19 after a legal consult (`docs/legal/`).*

An [MCP](https://modelcontextprotocol.io) server that lets an AI assistant such as Claude test **your own homebrew**
on a New Nintendo 3DS that **already runs [Luma3DS](https://github.com/LumaTeam/Luma3DS) custom firmware**, over your
home Wi-Fi. The goal: move files, install and
launch homebrew, press buttons and touch the screen, read your own app's memory, and take exact screenshots — so a
homebrew developer can hand hardware testing to the assistant instead of doing every round by hand.

It builds only on services the console already offers: Luma's Rosalina (InputRedirection, the GDB stub and its file
I/O, screenshots), plus [FBI](https://github.com/Steveice10/FBI) and [ftpd](https://github.com/mtheall/ftpd). It ships
no Nintendo code or keys and bypasses nothing.

## Status

**Planning. Nothing is usable yet.** The project plan in [docs/PLAN.md](docs/PLAN.md) (v3) has passed two
independent reviews; each phase gets its own two reviews before its build. See [STATUS.md](STATUS.md) for what exists
today.

## Safety, up front

Remote input on a real console can go wrong in ways an emulator cannot: Luma keeps the last injected input until it
receives a neutral one, even over the console's own buttons, and a Wi-Fi cut while input redirection or the debugger
is on may freeze the console. The plan treats these as design requirements: bounded input calls played by a guard
process that you run in your own terminal and that alone grants control; a debugger restricted to your own apps; FBI
and HOME-menu steps that check a screenshot before every confirm; the Rosalina menu never navigated by the tool; no
POWER button. Luma's input redirection and GDB stub have no authentication: while they are on, anyone on your network
can use them, so never turn them on over public Wi-Fi. Until the tool exists and those guards are proven on hardware, do not point anything at a
console you care about.

## Requirements (planned)

- A New 3DS / New 2DS XL with Luma3DS (only v13.4 is tested; other versions are refused until tested), FBI,
  and optionally ftpd; a DHCP reservation for the console.
- A computer on the same network: macOS first; Linux and Windows planned. A camera is optional.
- Python 3.11+ with `uv`.

## License

GPLv3 — see [LICENSE](LICENSE).

Not affiliated with or endorsed by Nintendo, the Luma3DS team, or the authors of FBI or ftpd. Nintendo 3DS is a
trademark of Nintendo.

## Contributing

The repo is kept publishable at every commit. Enable the versioned hook once per clone:

```sh
git config core.hooksPath tools/hooks
```

It runs `tools/public_check.sh` on the staged content (`--tree` checks the working tree, `--history` every commit; CI runs
`--history`). The gate also reads a private, local-only denylist at `~/.config/3ds-mcp/public-denylist.txt` (override with
`THREEDS_MCP_DENYLIST`) that is never committed. Two kinds of lines, `#` starts a comment:

- `literal:<text>`: an exact, case-sensitive string that must appear nowhere in the repo or its history (your console's
  address, SSID, hostname, and so on).
- `app:<text>`: the same, but checked only under `threeds_mcp/`, `testapp/`, `probe/`, `tests/` and `recipes/`.

The gate fails without that file (in CI it only warns) and never prints a matched value, only the file and line.
Values are matched case-sensitively and within one line. The gate also refuses symlinks, submodules, `.gitattributes` that
mark files binary, and control characters in file names; binary files are scanned as text. Original art or other files of a
banned type go in `tools/public_allow.txt` as `<path> <blob sha1>` (the sha from `git hash-object <file>`; a changed file
must be re-approved). The hook can be skipped with `--no-verify`, so CI re-runs the same gate on every push.
`tools/test_public_check.sh` tests the gate itself.

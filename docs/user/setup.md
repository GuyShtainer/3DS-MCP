# Setup reference

The short path is in the [README](../../README.md). This page holds the details.

## Files and folders

Files: `console.toml` lives in `~/.config/3ds-mcp/` (`THREEDS_MCP_CONFIG_DIR` overrides it); the state (calibration,
fence log, runs, latch) lives in `~/.local/state/3ds-mcp/` (`THREEDS_MCP_STATE_DIR`). If you set either variable, set it
the same way for the server, the hook and the guard.

## console.toml

`python -m threeds_mcp setup --host <console ip>` writes `console.toml`. Re-running it
keeps your other keys. The keys you may add by hand:
- `combo`: the Rosalina menu combo you set on the console (default `L+Down+SELECT`; the tool never changes it);
- `read_paths`: extra SD files or folders `n3ds_get` may read, e.g. `read_paths = ["sdmc:/3ds/ftpd/ftpd.cfg"]`;
- `put_sources`: host folders `n3ds_put` may read local files from, besides the current run folder, e.g.
  `put_sources = ["/srv/payloads"]`. Without it, a put reads only from the run folder.

## Calibration

(`calibration.toml` in the state folder) holds measured timings and the switches for parts that are off by default.
`python -m threeds_mcp calibrate [--results PATH] [--dry-run]` writes it from the one fenced block
```` ```toml calibration ```` in `docs/phase0/RESULTS.md` (your own measurements file: it is not part of the repo): a flat table of parameter names, each value
`{ value = <n>, source = "P0.x note" }` (source <= 80 characters, no address, hostname or time zone). Any unknown key,
wrong type, NaN/inf, missing source or value outside its safety range refuses the whole thing (exit 2) and writes
nothing; `--dry-run` prints key / value / default / range / source. It never accepts the file: the server stays inert
until `accept-calibration` (below). With no file the
server is **inert** for the first console: only `n3ds_status`, `n3ds_now`, `n3ds_stopwatch`, the run tools, `n3ds_neutral`,
`n3ds_stop` and `n3ds_unattended_switch` exist. A file that only repeats the defaults is used as is. Any change from the defaults, and any later
edit, is used only after `python -m threeds_mcp accept-calibration`: it connects to the guard, you bind its code
with `g`, and you answer `y` to the list of changes shown in the guard window. Until then the server stays inert
and `n3ds_status` says why. The record of that yes is a file you own, so any process running as you can write it:
the confirm makes the normal path visible, it is not a lock. With the default timings every `n3ds_read` is refused
(the default RSP round trip, 5 s, is longer than the default halt budget, 2 s); Phase 0's numbers fix that.

## The guard

Then on the computer, in a terminal of its own: `python -m threeds_mcp guard`. The guard plays every input. In its
window, `g` grants a lease (1–120 minutes) to the newest server that said hello (`n3ds_status` shows that server's
4-letter code; check it matches), `y`/`n` answer a confirm, `e` aborts and ends the lease, `n` aborts, `c` clears a
latch after you have checked the console, and `q` quits. `python -m threeds_mcp stop` aborts the guard and sends a
neutral input straight to the console; `python -m threeds_mcp neutral` only sends the neutral input.

`3ds-mcp guardapp build`, then `3ds-mcp guardapp open`, gives the same guard as a Mac app instead of a terminal window
(needs Apple's Command Line Tools; run it from the main checkout). `3ds-mcp doctor` prints one read-only line per setup
check.

## The test app

The test app `0MCPTEST` (`testapp/`, built with devkitARM) is the one app the tool may attach to without a manifest of
yours. Its ELF must be in `testapp/` or in `<state>/elf/`, owned by you and not writable by others. `make cia` also
needs `makerom` and `bannertool` on your `PATH`.

## The module

The optional module is a modified build of Luma3DS v13.4's Rosalina ([rosalina-mcp/](../../rosalina-mcp/)). No prebuilt
binary is provided. **The build script is written for the maintainer's own setup** and has not been tried from a fresh
clone elsewhere: `rosalina-mcp/build.sh fetch` downloads and patches Luma3DS, and `rosalina-mcp/build.sh build` needs
exactly the toolchain in `rosalina-mcp/pins.env` (devkitARM, libctru, gcc), the pinned `makerom.exe` placed in
`rosalina-mcp/tools-win/` (not in the repo) and a host C compiler whose path `pins.env` sets. That is a Windows setup.

With a build in `rosalina-mcp/out/`:

1. Card in the computer: `3ds-mcp rosalina install --sd <mount>`, eject, mount again, `3ds-mcp rosalina check --sd <mount>`.
2. Card back in the console. With the console and its debugger on: `3ds-mcp rosalina check` (go or no-go for the
   Luma3DS version).
3. Power off. Hold SELECT, power on, tick "Enable loading external FIRMs and modules", press START (once).
4. The Rosalina menu title now reads "Rosalina-MCP". Open "MCP..." and turn the link on.

`3ds-mcp pair <console-ip> <code>` pairs a computer with the code on that page. `3ds-mcp rosalina remove` renames the
module aside; do this before a Luma3DS update. [kit/hand-setup.md](kit/hand-setup.md) has the steps for testing save
data with the kit app.

# 3DS-MCP

*Formerly L3DSMCP; renamed on 2026-10-19 after a legal consult (`docs/legal/`).*

An [MCP](https://modelcontextprotocol.io) server that lets an AI assistant such as Claude test **your own homebrew**
on a New Nintendo 3DS that **already runs [Luma3DS](https://github.com/LumaTeam/Luma3DS) custom firmware**, over your
home Wi-Fi. The goal: move files, install and
launch homebrew, press buttons and touch the screen, read your own app's memory, and take exact screenshots — so a
homebrew developer can hand hardware testing to the assistant instead of doing every round by hand.

It works with services the console already offers: Luma's Rosalina (InputRedirection, the GDB stub and its file
I/O, screenshots), plus [FBI](https://github.com/Steveice10/FBI) and [ftpd](https://github.com/mtheall/ftpd). An optional
modified build of Luma's Rosalina ([rosalina-mcp/](rosalina-mcp/)) adds more. It ships no Nintendo code or keys and
bypasses nothing.

## Status

**Built, not proven on hardware.** The Phase 1 server is assembled and passes its tests, but every test runs against
fake console servers on the computer: no part of it has run against a real 3DS yet. Do not point it at a console you
care about until the hardware exit in [docs/phase1/PLAN.md](docs/phase1/PLAN.md) §7 has passed. See
[STATUS.md](STATUS.md) for what exists and [docs/phase1/FAKES.md](docs/phase1/FAKES.md) for what each fake assumes.

## Safety, up front

Remote input on a real console can go wrong in ways an emulator cannot: Luma keeps the last injected input until it
receives a neutral one, even over the console's own buttons, and a Wi-Fi cut while input redirection or the debugger
is on may freeze the console. The design treats these as requirements: bounded input calls played by a guard
process that you run in your own terminal and that alone grants control; a debugger that works on your own apps, with breakpoints in other titles only behind a separate switch that is off by default; FBI
and HOME-menu steps that check a screenshot before every confirm; the Rosalina menu never navigated by the tool; no
POWER button. Luma's input redirection and GDB stub have no authentication: while they are on, anyone on your network
can use them, so never turn them on over public Wi-Fi.

## Requirements

- A New 3DS / New 2DS XL with Luma3DS (only v13.4 is accepted; other versions are refused until tested), FBI,
  and optionally ftpd; a DHCP reservation for the console, so its address never changes.
- A computer on the same network: macOS first; Linux and Windows planned. A camera is optional.
- Python 3.11+.

## Install

Not on PyPI yet. From a clone:

```sh
python3 -m venv .venv
.venv/bin/pip install -e .
```

Use `.venv/bin/python -m threeds_mcp ...` (or the `3ds-mcp` script in `.venv/bin/`) for every command below.

Files: `console.toml` lives in `~/.config/3ds-mcp/` (`THREEDS_MCP_CONFIG_DIR` overrides it); the state (calibration,
fence log, runs, latch) lives in `~/.local/state/3ds-mcp/` (`THREEDS_MCP_STATE_DIR`). If you set either variable, set it
the same way for the server, the hook and the guard.

## Setup

1. **The console's address:** `python -m threeds_mcp setup --host <console ip>` writes `console.toml`. Re-running it
   keeps your other keys. The keys you may add by hand:
   - `combo`: the Rosalina menu combo you set on the console (default `L+Y`; the tool never changes it);
   - `read_paths`: extra SD files or folders `n3ds_get` may read, e.g. `read_paths = ["sdmc:/3ds/ftpd/ftpd.cfg"]`;
   - `put_sources`: host folders `n3ds_put` may read local files from, besides the current run folder, e.g.
     `put_sources = ["/srv/payloads"]`. Without it, a put reads only from the run folder.
2. **The sub-agent fence:** `python -m threeds_mcp setup --claude-code` prints the `PreToolUse` hook entry and merges
   it into `~/.claude/settings.json` only after you type `y` (it keeps a copy of the old file, and refuses Claude
   Code older than 2.1.295). Without the hook, every console call is refused.
3. **Register the server** in Claude Code at local scope (never in a committed `.mcp.json`), with the absolute path
   of the venv's interpreter:

   ```sh
   claude mcp add 3ds-mcp -- /absolute/path/to/.venv/bin/python -m threeds_mcp serve
   ```

   Until Phase 0's sittings are done, register it only in a scratch directory for the fence acceptance test
   (`tools/fence_acceptance.md`), as `docs/phase1/PLAN.md` §2.3 asks.
4. **The calibration** (`calibration.toml` in the state folder) comes from the Phase 0 measurements.
   `python -m threeds_mcp calibrate [--results PATH] [--dry-run]` writes it from the one fenced block
   ```` ```toml calibration ```` in `docs/phase0/RESULTS.md`: a flat table of parameter names, each value
   `{ value = <n>, source = "P0.x note" }` (source <= 80 characters, no address, hostname or time zone). Any unknown key,
   wrong type, NaN/inf, missing source or value outside its safety range refuses the whole thing (exit 2) and writes
   nothing; `--dry-run` prints key / value / default / range / source. It never accepts the file: the server stays inert
   until `accept-calibration` (below). With no file the
   server is **inert**: only `n3ds_status`, `n3ds_now`, `n3ds_stopwatch`, the run tools, `n3ds_neutral`,
   `n3ds_stop` and `n3ds_unattended_switch` exist. A file that only repeats the defaults is used as is. Any change from the defaults, and any later
   edit, is used only after `python -m threeds_mcp accept-calibration`: it connects to the guard, you bind its code
   with `g`, and you answer `y` to the list of changes shown in the guard window. Until then the server stays inert
   and `n3ds_status` says why. The record of that yes is a file you own, so any process running as you can write it:
   the confirm makes the normal path visible, it is not a lock. With the default timings every `n3ds_read` is refused
   (the default RSP round trip, 5 s, is longer than the default halt budget, 2 s); Phase 0's numbers fix that.
5. **The test app** `0MCPTEST` (`testapp/`, built with devkitARM) is the one app the tool may attach to without a
   manifest of yours. Its ELF must be in `testapp/` or in `<state>/elf/`, owned by you and not writable by others.

## Unattended mode: the switch

Unattended mode is a program on the Mac, the **keeper**, that serves the console while nobody sits at the guard window.
It has a switch: a small icon in the Mac menu bar, the terminal, and one tool for agents.

**Today the switch cannot start anything: nothing on a Mac can start the keeper yet** (that waits for a network probe).
Until then an `on` that passes every other check ends with `nothing on this Mac can start the keeper yet: that waits for
the network probe. Nothing was started.` The switch is tried in tests only; no part of it has run with a real keeper.

`3ds-mcp menubar` builds the icon on your Mac into the Applications folder in your home folder and opens it. It needs
Apple's Command Line Tools (`xcode-select --install`), and you run it from the main checkout, not from a git worktree.
After an update of the program, or when the icon stays a question mark for more than a minute, run `3ds-mcp menubar`
again: it also restarts an icon that is already there. macOS may hide the icon: System Settings, Menu Bar (*unverified*).

| Icon | It means |
|---|---|
| filled controller | on: the keeper runs |
| outline controller | off |
| triangle with "!" | it needs you: open the menu and read the lines |
| three dots | switching |
| question mark | not known |

A filled controller does not say that a console is switched on: the icon cannot see that, and the menu says so
(`Not checked: whether the console is on.`). The tick `Unattended mode` switches. The tick `Agents may use this switch`
is set at first (allowed); untick it and an agent's `on` and `off` are refused. While it is allowed, an agent's `off` is
still refused while something plays, and when the keeper does not answer, so that this is not known. Your own `off`, by
click or command, always goes through: it also ends an `on` that is still starting. `Quit this icon (the keeper goes on)` removes the icon and leaves the keeper as it
is. The icon does not open at login; if you want that, add the app by hand in System Settings, General, Login Items
(*unverified*).

The same by command:

- `3ds-mcp unattended on`, `3ds-mcp unattended off`, `3ds-mcp unattended status`;
- `3ds-mcp unattended agents allow` or `forbid`, typed by a person at a terminal; without a word it shows the setting.

`on` needs your rules file (the unattended policy) first. Check a draft with `3ds-mcp policy check <draft>`, which
prints the commands that install it; [docs/user/unattended-policy.example.toml](docs/user/unattended-policy.example.toml)
is an example. Install it yourself: an agent never does.

`on` makes a login item of macOS that starts the keeper again after each login. Run `3ds-mcp unattended off` before you
delete or move this folder. If the folder is already gone, take the login item away by hand:
`launchctl bootout gui/$(id -u)/org.threeds-mcp.keeper; rm ~/Library/LaunchAgents/org.threeds-mcp.keeper.plist`

## Each time the console boots

Luma keeps neither service on across a reboot, so after every boot (about 30 s, at the console):

1. Open the Rosalina menu (your combo) → Miscellaneous options → **Start InputRedirection**.
2. Rosalina menu → Debugger options → **Enable debugger**.
3. Close the menu.

Then on the computer, in a terminal of its own: `python -m threeds_mcp guard`. The guard plays every input. In its
window, `g` grants a lease (1–120 minutes) to the newest server that said hello (`n3ds_status` shows that server's
4-letter code; check it matches), `y`/`n` answer a confirm, `e` aborts and ends the lease, `n` aborts, `c` clears a
latch after you have checked the console, and `q` quits. `python -m threeds_mcp stop` aborts the guard and sends a
neutral input straight to the console; `python -m threeds_mcp neutral` only sends the neutral input.

## What it can do

- **Input:** `n3ds_press`, `n3ds_sequence`, `n3ds_touch`, `n3ds_swipe`, `n3ds_circle`, `n3ds_cstick`, `n3ds_home`,
  `n3ds_neutral`, `n3ds_stop`, `n3ds_ir_health` (test app only). Every call is a bounded script; there is no hold or
  release tool and no POWER button. The menu combo is refused in any input.
- **Screens:** `n3ds_screenshot`, `n3ds_wait_for`, `n3ds_wait_for_change`, `n3ds_template_save`, `n3ds_context`;
  `n3ds_camera_frame` exists only when its flag is on.
- **Debugger (each part off until you turn it on):** `n3ds_processes`, `n3ds_read`, `n3ds_clock_refresh`,
  `n3ds_kill`, `n3ds_launch`, `n3ds_break`, `n3ds_watchpoint`, `n3ds_continue`, `n3ds_step_over_break`, each behind
  its own switch. For your own apps, readable memory is limited to the regions the app's own `boot.txt` and ELF prove.
  A separate switch, off by default, also allows breakpoints by address in a title you listed in a manifest but did
  not build, through Luma's own debugger. The project ships no addresses or patches for any title and downloads none.
  Use it only offline, on your own console, with software you own.
- **Files:** `n3ds_get`, `n3ds_put`, `n3ds_exists`, `n3ds_rm` (only files this server created in this run), `n3ds_ls`
  (only while ftpd is the running app). A put is capped by the calibrated throughput (120 KB with the defaults).
- **Unattended switch:** `n3ds_unattended_switch` switches the keeper of this Mac on or off; it needs no console (see
  "Unattended mode: the switch" above).
- **Runs and evidence:** `n3ds_run_start`, `n3ds_run_end` (PASS, FAIL or UNPROVEN), `n3ds_status`, `n3ds_now`,
  `n3ds_stopwatch`, `n3ds_manifest_accept`, `n3ds_release`. Every console call that passed the fence writes an HMAC-chained line to the
  run's `transcript.jsonl`, a cancelled or timed-out one included (a cancel after input may have been sent is an UNKNOWN line).
- **Recipes in CI:** `3ds-mcp run RECIPE... --emulator` runs recipes headless, `3ds-mcp run --report RUN...` turns past
  runs into JUnit and Markdown; see [docs/user/run.md](docs/user/run.md). Hardware mode is not built yet.

Every reply starts with OK, REFUSED, FAILED or UNKNOWN. An UNKNOWN console call (the tool cannot tell what the
console did) sets a latch: no more input until you check the console and clear it with `c` in the guard window. It
also counts against PASS until a person runs `python -m threeds_mcp unknowns --clear` at a terminal (it asks y/N;
`unknowns` alone lists them).

## Honest limits

- **Nothing is proven on hardware.** Every behaviour of Luma, ftpd and the test app the tests rely on is listed in
  [docs/phase1/FAKES.md](docs/phase1/FAKES.md), with its source line or "assumed, unverified".
- **The fence stops accidental sub-agent use, not a hostile process.** A sub-agent's shell runs as you and can forge an
  allow record. Until the fence acceptance test confirms that Claude Code passes the tool-use id to the server, a
  console call that waits more than 5 s at a permission prompt is refused. Details: [docs/phase1/FENCE.md](docs/phase1/FENCE.md).
- **Cancellation is best effort.** A cancelled call stops its script and ends on a neutral input (within 0.5 s in the
  loopback tests). If the guard does not acknowledge the abort within 0.5 s (dead or wedged), the server sends one
  neutral straight to the console and latches, on a cancel and at a deadline alike; a call inside a screenshot finishes closing the menu first. The guard's `e` and `n` keys are the
  real stop.
- **Same-user files are not locks.** The calibration acceptance, the UNKNOWN list and the latch files are files you
  own; a process running as you can edit them.
- **The agents' setting of the unattended switch stops accidents, and an agent that follows its instructions.** It does
  not stop a sub-agent that uses the command, a second checkout or older code, a program that hides its variables and
  its parent, another agent program without Claude Code's marks, an edit or removal of the setting file, or a script
  that moves the mouse.
- **A lost link owes a health check.** After the GDB link drops (a reboot, a Wi-Fi cut), input other than
  `n3ds_ir_health` and `n3ds_screenshot` is refused until one of them succeeds.

## License

Free for everyone. Use it for anything you like, change it any way you like, and share it, changed or not. Copyright (C)
2026 Guy Shtainer. Licensed under the GNU GPL, version 3 or (at your option) any later version (see [LICENSE](LICENSE)),
with no warranty. Using it, or changing it for yourself, asks nothing of you. If you hand out a copy, keep the notices,
mark your changes, and give its source under the same licence. That includes an app build with the test probe
(`debugprobe/`) compiled in; a release build without the probe is not affected.

Some parts are by others and keep their own terms. `rosalina-mcp/` is a modified version of
[Luma3DS](https://github.com/LumaTeam/Luma3DS) (Aurora Wright, TuxSH), whose authors require that their notices stay and
that modified versions are marked. See [rosalina-mcp/NOTICE.md](rosalina-mcp/NOTICE.md),
[testapp/NOTICE.md](testapp/NOTICE.md) and [threeds_mcp/rosalina/NOTICE.md](threeds_mcp/rosalina/NOTICE.md).

**Credit is welcome.** If 3DS-MCP helped you build or test something, a line like this in your README or credits would make me
happy. This is a wish, not a condition (the notices of the parts by others, above, must stay):

> Developed with the help of [3DS-MCP](https://github.com/GuyShtainer/3DS-MCP) by Guy Shtainer.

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

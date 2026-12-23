# lnprobe: can a program that launchd starts reach the console? (mcp-354, unattended plan §3.1)

Run it when no sitting is live and no session uses a console. Run from the main checkout's root, not from a
worktree: the job file names this script and this Python by path.

`P=.venv/bin/python; J="$HOME/Library/LaunchAgents/org.threeds-mcp.lnprobe.plist"`. Log: `~/.local/state/3ds-mcp/lnprobe.log`.

1. `$P tools/lnprobe/lnprobe.py probe --mode terminal`
2. `$P tools/lnprobe/lnprobe.py render --out "$J"`, then `launchctl bootstrap gui/$(id -u) "$J"`. Wait 35 s per console (4 tries).
3. Run it again: `launchctl kickstart gui/$(id -u)/org.threeds-mcp.lnprobe`. Wait the same.
4. `launchctl bootout gui/$(id -u)/org.threeds-mcp.lnprobe`, `rm "$J"`, then step 1 once more.

If the permission check refuses `launchctl`, give Guy the lines.
If macOS shows a permission question, write down what it said and answer it.
Read `tcp_link`, on the LAST line per console and mode. One console that answers is enough to decide.

| Seen | Meaning | The keeper starts |
|---|---|---|
| launchd ends `ok` or `ECONNREFUSED` | the console was reached | by launchd |
| launchd fails first, then `ok` | the question was up and got answered | by launchd |
| `EHOSTUNREACH` on every launchd try, both runs, and `ok` in Terminal right after | macOS stops it | see below |
| launchd ends in another error or `timeout` | not a documented denial: run both again | not decided |
| Terminal does not reach it | console off or wrong network | not decided |

`udp_ir` says `ok` with the console off, too; it matters only when it is `EHOSTUNREACH` or `EPERM`.
No launchd line at all: the job did not start; read `lnprobe.stderr` beside the log.

**Detached start, only when launchd is stopped.** In Terminal: `$P tools/lnprobe/lnprobe.py detach --delay 60`, then quit
Terminal within those 60 s. Wait 60 s plus 35 s per console and read the `mode=detached` lines. It proves something only
if the program that started it was quit during the delay. Reached: the keeper starts detached, by the first session.

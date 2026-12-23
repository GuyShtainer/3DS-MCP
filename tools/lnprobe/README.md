# lnprobe: can a program that launchd starts reach the console? (mcp-354, unattended plan §3.1)

Run it when no sitting is live and no session uses a console. Run from the main checkout's root, not from a
worktree: the job file names this script and this Python by path.

1. `.venv/bin/python tools/lnprobe/lnprobe.py probe --mode terminal`
2. `.venv/bin/python tools/lnprobe/lnprobe.py render --out "$HOME/Library/LaunchAgents/org.threeds-mcp.lnprobe.plist"`
3. `launchctl bootstrap gui/$(id -u) "$HOME/Library/LaunchAgents/org.threeds-mcp.lnprobe.plist"`
   Wait 10 s per console, then read the new lines: `tail ~/.local/state/3ds-mcp/lnprobe.log`
4. `launchctl bootout gui/$(id -u)/org.threeds-mcp.lnprobe`
   `rm "$HOME/Library/LaunchAgents/org.threeds-mcp.lnprobe.plist"`

If the permission check refuses `launchctl`, give Guy the lines.

| terminal | launchd | meaning | the keeper starts |
|---|---|---|---|
| ok or `ECONNREFUSED` | the same | the console was reached | by launchd |
| ok or `ECONNREFUSED` | `EHOSTUNREACH`, `ENETUNREACH`, `EPERM` or `timeout` | macOS stops it | detached, by the first session |
| `timeout` or an error | anything | the console is off: run again | not decided |

Read `tcp_link` only. `udp_ir` says `ok` with the console off, too; it matters only when it is `EHOSTUNREACH` or `EPERM`.
After a `timeout` under launchd run the terminal probe again before deciding: the console may have gone to sleep in between.
If macOS shows a permission question during a run, write down what it said, answer it, and run that part once more.
One console that answers is enough to decide. No launchd line at all: the job did not start; read `lnprobe.stderr`.

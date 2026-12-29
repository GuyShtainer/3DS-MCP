# tools/emu: the real server on emulated consoles (item 362, EMU-PLAN step 1)

**An emulator pass never counts as hardware.** Every answer and record says `EMULATED`; the consoles are `e1` to `e3`.

| File | What it is |
|---|---|
| `shim.py` | starts the server or the screens feed on a run's own folders, with the fence: it ends a process that reaches outside loopback, a foreign socket file, Guy's real `3ds-mcp` folders or a network program |
| `desk.py` | one resident process: guard, server, the person at the guard, and the emulated consoles' processes |

Run with the project's `.venv` Python, from the checkout:

    python tools/emu/desk.py start                 # one console e1, from the state "booted"
    python tools/emu/desk.py press e1 X
    python tools/emu/desk.py call e1 n3ds_screenshot '{"which": "both", "inline_all": true}'
    python tools/emu/desk.py status
    python tools/emu/desk.py snapshot window.png   # the screens window drawn to a file, not shown
    python tools/emu/desk.py stop

`start --show` opens the screens window. `start --bridge "<command>"` puts a stand-in in the bridge's place
(`tests/emu/standin_bridge.py`); the memory rule applies to the real bridge only. Runs live in
`rosalina-mcp/out/emu/desk/<run>/`; after `stop` a run keeps its record, pictures and logs.

**The person.** The desk says yes to "Is the test app in front?" and "Is the Rosalina menu closed?" only while one of
its own calls runs, after reading a heartbeat under 1 s old, the state "running" and the configured title. Otherwise it
says no and why. It never clears a latch.

**n1.** The product always makes a slot `n1` and takes its tool list from it, so a run writes files for `n1` too: a
loopback host on closed ports. No call names it.

**The whole chain** (T1.5, gate G1, one real headless emulator, about 90 s): `python -m pytest tests/emu/run_t1_5.py -s`.
The emulator's clone, the test app and the states are git-ignored and are taken from the main checkout, also from a
lane worktree; its pictures and `results.json` go to `rosalina-mcp/out/emu/runs/t15/` there. When the desk ends a copy
under the memory rule (free memory, or swapping out), `status` and the run's `desk.log` say so.

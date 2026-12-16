# The server does not build

The server never runs a compiler, a Makefile or a packager. You build; the server sends what you built and runs it.

Why: a build run by the server would be a second place that decides what the console runs, and a build the
server cannot tie to a clean commit is not a build it can name. So the server asks for three things you
already have:

1. The file you built (`.3dsx` or `.cia`), with no save data.
2. A clean, committed tree with a `build-record.json` next to the manifest's `repo` folder ([build-record.md](build-record.md)).
3. A manifest that names the project ([examples/](examples/)).

If a tool answers `c10_untracked` the tree is not clean or the build record is missing: commit, rebuild, send again.
If it answers `c10_scan_hit` the scan found a name or call that reaches the console's own system services; only you,
at the guard window on your computer, can say yes. Claude can never answer that window. A scan is never a proof that a build
is safe: the note on that answer says so.

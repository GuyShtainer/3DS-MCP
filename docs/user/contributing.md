# Contributing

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

Run the tests with `.venv/bin/pip install pytest` and `.venv/bin/python -m pytest -q`.

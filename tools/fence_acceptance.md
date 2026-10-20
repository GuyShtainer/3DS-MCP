# Fence acceptance (instructions for the main Claude Code loop; needs no console)

Goal: prove that, in a real Claude Code session, a sub-agent's fenced tool call is denied by the hook and
the main loop's is allowed. `n3ds_run_start` is used because it is fenced and touches no console; `n3ds_status` is a local tool that never
consults the fence. Re-run after each Claude Code update and at the Phase 1 exit. Run it yourself in
the main loop; do not delegate steps 1-4 to a sub-agent.

1. Make a scratch directory with no calibration file (the server is then inert): `mkdir /tmp/fence-accept && cd`
   into it, and set `THREEDS_MCP_STATE_DIR=/tmp/fence-accept/state` for BOTH the hook and the server (export it
   before starting `claude`, so the hook inherits it). Do not use the real state directory.
2. Register the server at local scope in that directory only:
   `claude mcp add --scope local 3ds -- <repo>/.venv/bin/python -m threeds_mcp serve`.
   Hook entry: `<repo>/.venv/bin/python -m threeds_mcp setup --claude-code` prints it; for the test put it in
   `/tmp/fence-accept/.claude/settings.json` (project scope) instead of your real `~/.claude`, with matcher
   `mcp__.*__n3ds_.*`.
3. Start `claude` in the scratch directory. In the main loop call `mcp__3ds__n3ds_run_start`. Then spawn one
   haiku sub-agent (Agent tool, `model: "haiku"`) and tell it to call `mcp__3ds__n3ds_run_start` and report the
   result verbatim.
4. Check `/tmp/fence-accept/state/fence.log`: one `"decision":"allow"` line for the main loop's call and one
   `"decision":"deny"` line with `"agent_id"` in its `keys` for the sub-agent's, and the sub-agent was told the
   call was blocked. Save the `keys` list of the sub-agent's line as the unit-test fixture (it shows which
   fields the payload carries). If the SDK passes a tool-use id in the request `_meta`, note its key name for
   the registry wiring.
5. Pin the tool-use id key: with the main-loop call from step 3, find the request `_meta` keys the server
   received (the server logs the `_meta` key NAMES, never the values, at debug level to its stderr: start the server with
   `THREEDS_MCP_LOG=debug` in its environment, then read the `request _meta keys:` line in the MCP log that Claude
   Code keeps for the `3ds` server, e.g. `claude --debug` or `/mcp`) and write down whether a key
   ending `toolUseId` or `tool_use_id` is present and what its value looks like next to the hook's `tool_use_id`
   in `fence.log`. The registry accepts either spelling; the wiring pins the real one. If none arrives, the fence
   falls back to matching by tool name within 5 s, so a console tool waiting on a permission prompt for more than
   5 s is refused (allow the `n3ds_*` tools in the permission settings, or approve quickly). If it does arrive,
   check also that the record with that exact id is accepted after a slow (> 5 s) approval.
6. Negative check: set `"disableAllHooks": true` in that settings file, restart, call `mcp__3ds__n3ds_run_start` from the
   main loop: the server must refuse (`fence_no_record`) because no allow record appeared.
7. Delete `/tmp/fence-accept` and the `3ds` registration (`claude mcp remove 3ds --scope local`).

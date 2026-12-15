# list_changed probe

Measures whether the Claude Code client re-reads the tool list after `notifications/tools/list_changed`.
`list_changed_probe.py` is a stdio MCP server with one tool, `probe_unlock`. Calling it adds `probe_secret`
(returns a fixed word) and sends the notification. `--log <file>` records every request with its time.

Run (throwaway config, never the user's settings):

    echo '{"mcpServers":{"probe":{"command":"<python>","args":["<path>/list_changed_probe.py","--log","<log>"]}}}' > cfg.json
    claude -p --strict-mcp-config --mcp-config cfg.json --model haiku \
      --allowedTools 'mcp__probe__probe_unlock,mcp__probe__probe_secret' "<prompt>"

Verdict: HONOURED if the second tool was callable in the same session, LISTED-ONLY if re-listed but not
callable, IGNORED if no second `ListToolsRequest` follows the notification.
Unit test: `tests/test_list_changed_probe.py`.

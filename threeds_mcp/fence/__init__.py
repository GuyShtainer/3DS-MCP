"""The sub-agent fence (PLAN 3.2): the PreToolUse hook, its allow-record log, and the server's per-call proof.

``hook`` and ``store`` are stdlib-only and must never import the MCP SDK (the hook runs on every
matching tool call and has to start fast). ``proof`` holds the real ``FenceFacade``; ``setup`` is
``3ds-mcp setup --claude-code``.
"""

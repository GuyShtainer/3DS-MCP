"""The 3DS-MCP test app's identity, in code (PLAN 3.5, 3.7 R2-m4): the only title ``n3ds_launch`` may start.

Only this title ID and process name get the test-app privileges (the wide clock window, the recovery B,
skipping the outside-combo check). A manifest that merely declares the same values gets nothing; the
manifest must match these constants, not define them. Kept equal to ``recipes/testapp/app.toml`` by
``tests/test_gdb_testapp.py``.
"""

from __future__ import annotations

TEST_APP_NAME = "0MCPTEST"  # the title and the 8-character process name
TEST_APP_TITLE_ID = "000400000F3DE700"  # 0004000 0 + unique ID 0xF3DE7 + 00

// The test app's peer mode (MC-4, MULTI-CONSOLE.md 3.2 and 3.3): libctru side. The logic that can run on a host lives
// in core/peer.c; this file only does the I/O, and bounds every call.
#ifndef MCP_PEERCTR_H
#define MCP_PEERCTR_H

// 1 when a run file waits in the test app's folder (sdmc:/3ds-mcp/testapp/peer-run.json).
int peerctr_pending(void);
// Reads the run file (and renames it to peer-run.used, so a second launch is the normal app), runs the session,
// writes sdmc:/3ds-mcp/testapp/peer-<gid>.jsonl, then waits for B or Start. Returns the process exit code.
int peerctr_main(void);

#endif

// NH-A3: the "qr=1" line (MCPPROBE builds only). All three are called from the main thread; the camera and the decoder run
// on a thread of their own, below the main thread's priority.
#ifndef MCP_KITQR_H
#define MCP_KITQR_H

#include <stddef.h>

// Opens the outer camera and starts the reader. `line` gets "qr started" or "qr failed ..."; on a failure nothing stays open.
void kitqr_start(char *line, size_t cap);

// 1 when `line` holds a new result ("qr=<text>", "qr=none" or "qr camera ..."), one a frame taken.
int kitqr_poll(char *line, size_t cap);

// Stops the reader, waits for it and closes the camera. Does nothing when it is not running.
void kitqr_stop(void);

#endif

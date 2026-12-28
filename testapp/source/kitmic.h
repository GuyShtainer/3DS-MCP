// NH-A3: the "mic=1" level line (MCPPROBE builds only). All three are called from the main thread.
#ifndef MCP_KITMIC_H
#define MCP_KITMIC_H

#include <stddef.h>
#include <stdint.h>

// Opens the microphone at 16,364 Hz. `line` gets "mic started ..." or "mic failed ..."; on a failure nothing stays open.
void kitmic_start(uint64_t now_ms, char *line, size_t cap);

// Once a frame: meters the new samples. 1 when `line` holds a new line (one a second: levels and a tone name, no samples).
int kitmic_poll(uint64_t now_ms, char *line, size_t cap);

// Stops, closes, clears the sample buffer. Does nothing when the microphone is not open.
void kitmic_stop(void);

#endif

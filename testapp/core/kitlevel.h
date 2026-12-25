/* NH-A3: the level meter of "mic=1". Pure C: signed 16-bit samples at MCP_LEVEL_RATE_HZ go in, one reading comes out: RMS
 * (the mean removed), peak, and the strongest of four tones by Goertzel, or none. Only those numbers leave this module: no
 * sample is kept. */
#ifndef MCP_KITLEVEL_H
#define MCP_KITLEVEL_H

#include <stddef.h>
#include <stdint.h>

#define MCP_LEVEL_RATE_HZ 16364u     /* MICU_SAMPLE_RATE_16360 (16364.479 Hz) */
#define MCP_LEVEL_TONES 4
/* Goertzel runs over blocks of this many samples (about 31 ms, a bin some 32 Hz wide) and the blocks' powers are averaged,
 * so a tone a few Hz off (another machine's clock) still counts; one bin over a whole second would be about 1 Hz wide. */
#define MCP_LEVEL_BLOCK 512u
/* "no tone" below this amplitude of the strongest tone, in sample units of 32767 (200 is about -44 dBFS). */
#define MCP_LEVEL_TONE_FLOOR 200u

typedef struct {
	uint32_t rms;        /* 0..32768 */
	uint32_t peak;       /* 0..32768 */
	uint32_t tone_hz;    /* 440, 1000, 2000 or 4000; 0: no tone */
} mcp_level;

typedef struct {
	uint64_t sum_sq;
	int64_t sum;
	uint32_t n, peak, block_n, blocks;
	float q1[MCP_LEVEL_TONES], q2[MCP_LEVEL_TONES], power[MCP_LEVEL_TONES];
} mcp_level_acc;

void mcp_level_reset(mcp_level_acc *acc);

/* Adds n samples. At most 2^32 samples between two resets. */
void mcp_level_feed(mcp_level_acc *acc, const int16_t *samples, size_t n);

/* The reading of what was fed since the reset (all zero when nothing was). The tone needs at least one whole block. */
mcp_level mcp_level_result(const mcp_level_acc *acc);

#endif

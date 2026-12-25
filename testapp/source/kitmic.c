// NH-A3: the microphone level meter of "mic=1" (MCPPROBE builds only). The sound stays in the ring buffer in RAM, which
// is cleared on exit: nothing but RMS, peak and a tone name ever leaves it. The maths is core/kitlevel.c.
#include <3ds.h>
#include <malloc.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "kitlevel.h"
#include "kitmic.h"

#define MIC_BUF_SIZE 0x10000u   // about 2 s of 16-bit samples; its last 4 bytes hold the driver's write offset
#define MIC_QUIET_MS 2000u

static u8 *g_buf;
static u32 g_data_size;
static u32 g_pos;           // byte offset of the next sample to meter
static uint64_t g_fed_ms;   // the last time samples came, or the last "no samples" line
static mcp_level_acc g_acc;

static void feed(u32 from, u32 to) {
	if (to > from) {
		mcp_level_feed(&g_acc, (const int16_t *)(const void *)(g_buf + from), (to - from) / 2u);
	}
}

void kitmic_start(uint64_t now_ms, char *line, size_t cap) {
	Result rc;
	u8 gain = 0;

	if (g_buf != NULL) {
		(void)snprintf(line, cap, "mic already open");
		return;
	}
	g_buf = (u8 *)memalign(0x1000, MIC_BUF_SIZE);
	if (g_buf == NULL) {
		(void)snprintf(line, cap, "mic failed memory");
		return;
	}
	memset(g_buf, 0, MIC_BUF_SIZE);
	rc = micInit(g_buf, MIC_BUF_SIZE);
	if (R_FAILED(rc)) {
		free(g_buf);
		g_buf = NULL;
		(void)snprintf(line, cap, "mic failed micInit %08lx", (unsigned long)rc);
		return;
	}
	g_data_size = micGetSampleDataSize() & ~1u;
	rc = MICU_StartSampling(MICU_ENCODING_PCM16_SIGNED, MICU_SAMPLE_RATE_16360, 0, g_data_size, true);
	if (R_FAILED(rc)) {
		kitmic_stop();
		(void)snprintf(line, cap, "mic failed start %08lx", (unsigned long)rc);
		return;
	}
	(void)MICU_GetGain(&gain);   // only for the line below; 0 when the call fails
	g_pos = 0;
	g_fed_ms = now_ms;
	mcp_level_reset(&g_acc);
	(void)snprintf(line, cap, "mic started gain=%u", (unsigned)gain);
}

int kitmic_poll(uint64_t now_ms, char *line, size_t cap) {
	u32 end;
	mcp_level r;

	if (g_buf == NULL) {
		return 0;
	}
	end = (micGetLastSampleOffset() & ~1u) % g_data_size;
	if (end != g_pos) {
		if (end > g_pos) {
			feed(g_pos, end);
		} else {
			feed(g_pos, g_data_size);
			feed(0, end);
		}
		g_pos = end;
		g_fed_ms = now_ms;
	} else if (now_ms - g_fed_ms >= MIC_QUIET_MS) {
		g_fed_ms = now_ms;
		(void)snprintf(line, cap, "mic no samples");
		return 1;
	}
	if (g_acc.n < MCP_LEVEL_RATE_HZ) {
		return 0;
	}
	r = mcp_level_result(&g_acc);
	mcp_level_reset(&g_acc);
	if (r.tone_hz == 0u) {
		(void)snprintf(line, cap, "mic rms=%lu peak=%lu tone=none", (unsigned long)r.rms, (unsigned long)r.peak);
	} else {
		(void)snprintf(line, cap, "mic rms=%lu peak=%lu tone=%lu", (unsigned long)r.rms, (unsigned long)r.peak,
		               (unsigned long)r.tone_hz);
	}
	return 1;
}

void kitmic_stop(void) {
	if (g_buf == NULL) {
		return;
	}
	(void)MICU_StopSampling();   // closing down: micExit follows whatever this returns
	micExit();
	memset(g_buf, 0, MIC_BUF_SIZE);
	free(g_buf);
	g_buf = NULL;
}

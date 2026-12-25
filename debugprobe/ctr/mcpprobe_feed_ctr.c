/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe ctr layer (ABI 1.6): a file as the app's microphone (cmd 15; core/mcpprobe_feed.h).

   Off by default. An app turns it on with -DMCPPROBE_MIC_FEED_BYTES=131072 (static memory: the file, its 32-byte header
   and one byte; 131072 holds 4 s) and adds, in its MCPPROBE build only:
     -Wl,--wrap=micInit -Wl,--wrap=micExit -Wl,--wrap=MICU_StartSampling -Wl,--wrap=MICU_StopSampling
     -Wl,--wrap=MICU_IsSampling -Wl,--wrap=MICU_AdjustSampling -Wl,--wrap=micGetLastSampleOffset
   With MCPPROBE_MIC_FEED_BYTES 0 this file defines no wrap, needs no __real_ symbol, and cmd 15 answers "unsupported".

   micInit and micExit always reach the real service (micGetSampleDataSize needs it); only the sampling is faked. The
   samples are written at mcpprobe_frame_end and when the app asks for the offset.

   Limit: the event of MICU_GetEventHandle is not signalled by the feed. An app that waits for it hears nothing. */
#include <3ds.h>

#include "../core/mcpprobe_core.h"
#include "../core/mcpprobe_feed.h"
#include "../include/mcpprobe_cfg.h"
#include "mcpprobe_ctr.h"

#if MCPPROBE_MIC_FEED_BYTES

_Static_assert((int)MICU_ENCODING_PCM8 == MCPPROBE_MIC_PCM8 && (int)MICU_ENCODING_PCM16_SIGNED == MCPPROBE_MIC_PCM16_SIGNED &&
	(int)MICU_SAMPLE_RATE_8180 == (int)MCPPROBE_MIC_RATES - 1, "the numbers of core/mcpprobe_feed.h are libctru's");

extern Result __real_micInit(u8 *buffer, u32 size);
extern void __real_micExit(void);
extern Result __real_MICU_StartSampling(MICU_Encoding encoding, MICU_SampleRate rate, u32 offset, u32 size, bool loop);
extern Result __real_MICU_StopSampling(void);
extern Result __real_MICU_IsSampling(bool *sampling);
extern Result __real_MICU_AdjustSampling(MICU_SampleRate rate);
extern u32 __real_micGetLastSampleOffset(void);

static uint64_t p_ticks(void *ctx)
{
	(void)ctx;
	return svcGetSystemTick();
}
static void p_wait(void *ctx)
{
	(void)ctx;
	svcSleepThread(1000000LL);
}
static void p_flush(void *ctx, const void *p, uint32_t len)
{
	(void)ctx;
	(void)svcFlushProcessDataCache(CUR_PROCESS_HANDLE, (u32)p, len);
}
static int32_t p_start(void *ctx, const mcpprobe_mic_args *a)
{
	(void)ctx;
	return __real_MICU_StartSampling((MICU_Encoding)a->encoding, (MICU_SampleRate)a->rate, a->offset, a->size, a->loop != 0u);
}
static int32_t p_stop(void *ctx)
{
	(void)ctx;
	return __real_MICU_StopSampling();
}

static const mcpprobe_feed_port g_port = { NULL, SYSCLOCK_ARM11, p_ticks, p_wait, p_flush, p_start, p_stop };
static uint8_t g_file[MCPPROBE_MIC_FEED_BYTES];
/* static, not set by the core's init: an app may open its microphone before mcpprobe_init */
static mcpprobe_feed g_mic = { .buf = g_file, .buf_bytes = sizeof g_file, .port = &g_port };
static u32 g_inits; /* micInit counts: only the first one's buffer is the one in use */

Result __wrap_micInit(u8 *buffer, u32 size)
{
	Result res = __real_micInit(buffer, size);
	if (R_SUCCEEDED(res) && AtomicPostIncrement(&g_inits) == 0u) {
		mcpprobe_feed_mic_buffer(&g_mic, buffer, size);
	}
	return res;
}
void __wrap_micExit(void)
{
	if (g_inits != 0u && AtomicDecrement(&g_inits) == 0) {
		mcpprobe_feed_mic_buffer(&g_mic, NULL, 0u); /* before the buffer goes */
	}
	__real_micExit();
}
Result __wrap_MICU_StartSampling(MICU_Encoding encoding, MICU_SampleRate rate, u32 offset, u32 size, bool loop)
{
	const mcpprobe_mic_args a = { (uint32_t)encoding, (uint32_t)rate, offset, size, loop ? 1u : 0u };
	return mcpprobe_feed_mic_start(&g_mic, &a);
}
Result __wrap_MICU_StopSampling(void)
{
	return mcpprobe_feed_mic_stop(&g_mic);
}
Result __wrap_MICU_IsSampling(bool *sampling)
{
	int ours = 0;
	if (sampling != NULL && mcpprobe_feed_mic_sampling(&g_mic, &ours)) {
		*sampling = ours != 0;
		return 0;
	}
	return __real_MICU_IsSampling(sampling);
}
Result __wrap_MICU_AdjustSampling(MICU_SampleRate rate)
{
	return mcpprobe_feed_mic_adjust(&g_mic, (uint32_t)rate) ? 0 : __real_MICU_AdjustSampling(rate);
}
u32 __wrap_micGetLastSampleOffset(void)
{
	uint32_t at = 0;
	return mcpprobe_feed_mic_offset(&g_mic, &at) ? at : __real_micGetLastSampleOffset();
}

void mcpprobe_feed_ctr_params(mcpprobe_params *p)
{
	p->feed = &g_mic;
}

#else /* MCPPROBE_MIC_FEED_BYTES 0: no wrap; p->feed stays NULL and cmd 15 answers "unsupported" */

void mcpprobe_feed_ctr_params(mcpprobe_params *p)
{
	(void)p;
}

#endif

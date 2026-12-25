/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe ctr layer: a file as the app's microphone (ABI 1.6) or camera (ABI 1.7) (cmd 15; core/mcpprobe_feed.h).

   Off by default. An app turns it on with -DMCPPROBE_MIC_FEED_BYTES=131072 (static memory: the file, its 32-byte header
   and one byte; 131072 holds 4 s) and adds, in its MCPPROBE build only:
     -Wl,--wrap=micInit -Wl,--wrap=micExit -Wl,--wrap=MICU_StartSampling -Wl,--wrap=MICU_StopSampling
     -Wl,--wrap=MICU_IsSampling -Wl,--wrap=MICU_AdjustSampling -Wl,--wrap=micGetLastSampleOffset
   With MCPPROBE_MIC_FEED_BYTES 0 this file defines no microphone wrap, needs no __real_ symbol for it, and cmd 15 kind 1
   answers "unsupported".

   The camera has its own switch, off by default too: -DMCPPROBE_CAM_FEED_BYTES=192064, with
     -Wl,--wrap=camInit -Wl,--wrap=camExit
     -Wl,--wrap=CAMU_StartCapture -Wl,--wrap=CAMU_StopCapture -Wl,--wrap=CAMU_IsBusy -Wl,--wrap=CAMU_ClearBuffer
     -Wl,--wrap=CAMU_SetReceiving -Wl,--wrap=CAMU_IsFinishedReceiving -Wl,--wrap=CAMU_SetOutputFormat
     -Wl,--wrap=CAMU_SetSize -Wl,--wrap=CAMU_SetDetailSize -Wl,--wrap=CAMU_Activate
   A fed frame is copied at CAMU_SetReceiving, and the event the app gets is a one-shot kernel timer (two more system
   calls: CreateTimer and SetTimer). Only the outer camera at 400x240 RGB565 on one port is fed; anything else reaches
   the real camera. A feed armed while the app captures takes over at the app's next CAMU_SetReceiving.

   micInit and micExit always reach the real service (micGetSampleDataSize needs it); only the sampling is faked. The
   samples are written at mcpprobe_frame_end and when the app asks for the offset.

   Limit: the event of MICU_GetEventHandle is not signalled by the feed. An app that waits for it hears nothing. */
#include <3ds.h>

#include "../core/mcpprobe_core.h"
#include "../core/mcpprobe_feed.h"
#include "../include/mcpprobe_cfg.h"
#include "mcpprobe_ctr.h"

#if MCPPROBE_MIC_FEED_BYTES || MCPPROBE_CAM_FEED_BYTES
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
#endif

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

#endif /* MCPPROBE_MIC_FEED_BYTES */

#if MCPPROBE_CAM_FEED_BYTES

_Static_assert((int)SELECT_OUT1 == MCPPROBE_CAM_SELECT_OUT1 && (int)SELECT_IN1 == MCPPROBE_CAM_SELECT_IN1 &&
	(int)SELECT_OUT2 == MCPPROBE_CAM_SELECT_OUT2 && (int)PORT_CAM1 == MCPPROBE_CAM_PORT_1 &&
	(int)PORT_BOTH == MCPPROBE_CAM_PORT_BOTH && (int)OUTPUT_RGB_565 == MCPPROBE_CAM_RGB565,
	"the numbers of core/mcpprobe_feed.h are libctru's");

#define FRAME_NS (1000000000LL / MCPPROBE_CAM_FPS)

extern Result __real_camInit(void);
extern void __real_camExit(void);
extern Result __real_CAMU_StartCapture(u32 port);
extern Result __real_CAMU_StopCapture(u32 port);
extern Result __real_CAMU_IsBusy(bool *busy, u32 port);
extern Result __real_CAMU_ClearBuffer(u32 port);
extern Result __real_CAMU_SetReceiving(Handle *event, void *dst, u32 port, u32 imageSize, s16 transferUnit);
extern Result __real_CAMU_IsFinishedReceiving(bool *finished, u32 port);
extern Result __real_CAMU_SetOutputFormat(u32 select, CAMU_OutputFormat format, CAMU_Context context);
extern Result __real_CAMU_SetSize(u32 select, CAMU_Size size, CAMU_Context context);
extern Result __real_CAMU_SetDetailSize(u32 select, s16 width, s16 height, s16 cropX0, s16 cropY0, s16 cropX1, s16 cropY1,
                                        CAMU_Context context);
extern Result __real_CAMU_Activate(u32 select);

static int32_t p_cam_start(void *ctx, uint32_t port)
{
	(void)ctx;
	return __real_CAMU_StartCapture(port);
}
static int32_t p_cam_stop(void *ctx, uint32_t port)
{
	(void)ctx;
	return __real_CAMU_StopCapture(port);
}

static const mcpprobe_cam_port g_cam_port = { NULL, SYSCLOCK_ARM11, p_ticks, p_flush, p_cam_start, p_cam_stop };
static const mcpprobe_feed_port g_cam_load = { .tick_hz = SYSCLOCK_ARM11, .ticks = p_ticks, .wait = p_wait, .flush = p_flush };
static uint8_t g_picture[MCPPROBE_CAM_FEED_BYTES];
/* static like the microphone's: an app may set its camera up before mcpprobe_init */
static mcpprobe_camfeed g_cam = { .f = { .buf = g_picture, .buf_bytes = sizeof g_picture, .port = &g_cam_load },
                                  .port = &g_cam_port };

static u32 g_cam_inits; /* camInit counts: the service closes at the last camExit */

Result __wrap_camInit(void)
{
	Result res = __real_camInit();
	if (R_SUCCEEDED(res)) {
		(void)AtomicPostIncrement(&g_cam_inits);
	}
	return res;
}
void __wrap_camExit(void)
{
	if (g_cam_inits != 0u && AtomicDecrement(&g_cam_inits) == 0) {
		mcpprobe_cam_closed(&g_cam);
	}
	__real_camExit();
}
Result __wrap_CAMU_StartCapture(u32 port)
{
	return mcpprobe_cam_start(&g_cam, port);
}
Result __wrap_CAMU_StopCapture(u32 port)
{
	return mcpprobe_cam_stop(&g_cam, port);
}
Result __wrap_CAMU_IsBusy(bool *busy, u32 port)
{
	int ours = 0;
	if (busy != NULL && mcpprobe_cam_busy(&g_cam, port, &ours)) {
		*busy = ours != 0;
		return 0;
	}
	return __real_CAMU_IsBusy(busy, port);
}
Result __wrap_CAMU_ClearBuffer(u32 port)
{
	return mcpprobe_cam_clear_buffer(&g_cam, port) ? 0 : __real_CAMU_ClearBuffer(port);
}
Result __wrap_CAMU_SetReceiving(Handle *event, void *dst, u32 port, u32 imageSize, s16 transferUnit)
{
	Handle timer = 0;
	Result res;
	if (event == NULL || !mcpprobe_cam_receive(&g_cam, dst, port, imageSize)) {
		return __real_CAMU_SetReceiving(event, dst, port, imageSize, transferUnit);
	}
	res = svcCreateTimer(&timer, RESET_ONESHOT); /* the app closes it, as it closes the camera's event */
	if (R_SUCCEEDED(res)) {
		res = svcSetTimer(timer, FRAME_NS, 0);
		if (R_SUCCEEDED(res)) {
			*event = timer;
		} else {
			(void)svcCloseHandle(timer);
		}
	}
	return res;
}
Result __wrap_CAMU_IsFinishedReceiving(bool *finished, u32 port)
{
	int ours = 0;
	if (finished != NULL && mcpprobe_cam_finished(&g_cam, port, &ours)) {
		*finished = ours != 0;
		return 0;
	}
	return __real_CAMU_IsFinishedReceiving(finished, port);
}
Result __wrap_CAMU_SetOutputFormat(u32 select, CAMU_OutputFormat format, CAMU_Context context)
{
	Result res = __real_CAMU_SetOutputFormat(select, format, context);
	if (R_SUCCEEDED(res)) {
		mcpprobe_cam_format(&g_cam, select, (uint32_t)format);
	}
	return res;
}
Result __wrap_CAMU_SetSize(u32 select, CAMU_Size size, CAMU_Context context)
{
	Result res = __real_CAMU_SetSize(select, size, context);
	if (R_SUCCEEDED(res)) {
		const int top = size == SIZE_CTR_TOP_LCD; /* any other size is one the feed does not take */
		mcpprobe_cam_size(&g_cam, select, top ? MCPPROBE_CAM_W : 1u, top ? MCPPROBE_CAM_H : 1u);
	}
	return res;
}
Result __wrap_CAMU_SetDetailSize(u32 select, s16 width, s16 height, s16 cropX0, s16 cropY0, s16 cropX1, s16 cropY1,
                                 CAMU_Context context)
{
	Result res = __real_CAMU_SetDetailSize(select, width, height, cropX0, cropY0, cropX1, cropY1, context);
	if (R_SUCCEEDED(res)) {
		mcpprobe_cam_size(&g_cam, select, (uint32_t)width, (uint32_t)height);
	}
	return res;
}
Result __wrap_CAMU_Activate(u32 select)
{
	Result res = __real_CAMU_Activate(select);
	if (R_SUCCEEDED(res)) {
		mcpprobe_cam_activate(&g_cam, select);
	}
	return res;
}

#endif /* MCPPROBE_CAM_FEED_BYTES */

/* a switch that is 0: no wrap, the pointer stays NULL and cmd 15 answers "unsupported" for that kind */
void mcpprobe_feed_ctr_params(mcpprobe_params *p)
{
	(void)p;
#if MCPPROBE_MIC_FEED_BYTES
	p->feed = &g_mic;
#endif
#if MCPPROBE_CAM_FEED_BYTES
	p->cam = &g_cam;
#endif
}

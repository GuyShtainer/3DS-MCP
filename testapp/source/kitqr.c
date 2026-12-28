// NH-A3: the QR reader of "qr=1" (MCPPROBE builds only): the outer camera at 400x240 RGB565, about two frames a second,
// to grey (core/kitgray.c) and through quirc (third_party/quirc).
//
// Cost: the work never runs on the frame path. It has its own thread, one priority step below the writer thread and three
// below the main thread, so the main loop preempts it whenever it wakes and the decoder gets only the time left over.
//
// Memory, read from quirc's code: heap 96,000 bytes (the image; the pixel map is the same buffer), 2,560 bytes of
// flood-fill work and the struct quirc itself (its fixed tables, about 14 KB at most); stack: quirc_decode holds a struct
// datastream with an 8,896-byte array, and nothing else in it comes near 1 KB, hence QR_STACK. The two large results
// (struct quirc_code about 4 KB, struct quirc_data about 9 KB) and the camera frame are not on the stack.
#include <3ds.h>
#include <malloc.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "kitgray.h"
#include "kitqr.h"
#include "quirc.h"

#define QR_W 400
#define QR_H 240
#define QR_PIXELS ((size_t)QR_W * QR_H)
#define QR_FRAME_BYTES (QR_PIXELS * 2u)
#define QR_STACK 0x8000
#define QR_PERIOD_NS 500000000LL
#define QR_FRAME_WAIT_NS 1000000000LL
#define QR_PRIO_BELOW 3   // the main thread's priority number plus this (the writer thread is main + 2)
#define QR_PRIO_LOWEST 0x3F

static Thread g_thread;
static LightEvent g_stop;
static LightLock g_lock;
static char g_result[MCP_QR_TEXT_MAX + 8];   // under g_lock
static int g_fresh;                          // under g_lock
static u16 *g_frame_buf;
static struct quirc *g_quirc;
static struct quirc_code g_code;
static struct quirc_data g_data;
static u32 g_transfer;

static void publish(const char *line) {
	LightLock_Lock(&g_lock);
	(void)snprintf(g_result, sizeof(g_result), "%s", line);
	g_fresh = 1;
	LightLock_Unlock(&g_lock);
}

// One frame into g_frame_buf. 0, or the failing call's result (-1: no frame in time).
static Result take_frame(void) {
	Handle done = 0;
	Result rc;

	(void)CAMU_ClearBuffer(PORT_CAM1);   // a stale frame only: the calls below report a real fault
	rc = CAMU_StartCapture(PORT_CAM1);
	if (R_FAILED(rc)) {
		return rc;
	}
	rc = CAMU_SetReceiving(&done, g_frame_buf, PORT_CAM1, QR_FRAME_BYTES, (s16)g_transfer);
	if (R_SUCCEEDED(rc)) {
		rc = svcWaitSynchronization(done, QR_FRAME_WAIT_NS);
		if (R_DESCRIPTION(rc) == RD_TIMEOUT) {   // a timeout is a "success" code: make it a failure
			rc = -1;
		}
		(void)svcCloseHandle(done);
	}
	(void)CAMU_StopCapture(PORT_CAM1);
	return rc;
}

static void decode_frame(void) {
	char text[MCP_QR_TEXT_MAX];
	char line[sizeof(g_result)];
	uint8_t *image = quirc_begin(g_quirc, NULL, NULL);
	int i, n;

	mcp_gray_from_rgb565(g_frame_buf, image, QR_PIXELS);
	quirc_end(g_quirc);
	n = quirc_count(g_quirc);
	for (i = 0; i < n; i++) {
		quirc_extract(g_quirc, i, &g_code);
		if (quirc_decode(&g_code, &g_data) == QUIRC_SUCCESS) {
			(void)mcp_qr_text(g_data.payload, g_data.payload_len, text, sizeof(text));
			(void)snprintf(line, sizeof(line), "qr=%s", text);
			publish(line);
			return;
		}
	}
	publish("qr=none");
}

static void reader(void *arg) {
	(void)arg;
	while (LightEvent_TryWait(&g_stop) == 0) {
		Result rc = take_frame();
		if (R_SUCCEEDED(rc)) {
			decode_frame();
		} else {
			char line[sizeof(g_result)];
			(void)snprintf(line, sizeof(line), "qr camera %08lx", (unsigned long)rc);
			publish(line);
		}
		(void)LightEvent_WaitTimeout(&g_stop, QR_PERIOD_NS);   // the pause, cut short by kitqr_stop
	}
}

// The outer camera set up and switched on. 0, or the first failing result.
static Result camera_open(void) {
	Result rc = CAMU_SetSize(SELECT_OUT1, SIZE_CTR_TOP_LCD, CONTEXT_A);
	u32 max_bytes = 0;

	if (R_SUCCEEDED(rc)) rc = CAMU_SetOutputFormat(SELECT_OUT1, OUTPUT_RGB_565, CONTEXT_A);
	if (R_SUCCEEDED(rc)) rc = CAMU_SetFrameRate(SELECT_OUT1, FRAME_RATE_15);
	if (R_SUCCEEDED(rc)) rc = CAMU_SetNoiseFilter(SELECT_OUT1, true);
	if (R_SUCCEEDED(rc)) rc = CAMU_SetAutoExposure(SELECT_OUT1, true);
	if (R_SUCCEEDED(rc)) rc = CAMU_SetAutoWhiteBalance(SELECT_OUT1, true);
	if (R_SUCCEEDED(rc)) rc = CAMU_SetTrimming(PORT_CAM1, false);
	if (R_SUCCEEDED(rc)) rc = CAMU_GetMaxBytes(&max_bytes, QR_W, QR_H);
	if (R_SUCCEEDED(rc)) rc = CAMU_SetTransferBytes(PORT_CAM1, max_bytes, QR_W, QR_H);
	if (R_SUCCEEDED(rc)) rc = CAMU_Activate(SELECT_OUT1);
	g_transfer = max_bytes;
	return rc;
}

static void release(void) {
	if (g_quirc != NULL) {
		quirc_destroy(g_quirc);
		g_quirc = NULL;
	}
	free(g_frame_buf);
	g_frame_buf = NULL;
}

void kitqr_start(char *line, size_t cap) {
	s32 prio = 0x30;
	Result rc;

	if (g_thread != NULL) {
		(void)snprintf(line, cap, "qr already on");
		return;
	}
	g_frame_buf = (u16 *)memalign(0x40, QR_FRAME_BYTES);
	g_quirc = quirc_new();
	if (g_frame_buf == NULL || g_quirc == NULL || quirc_resize(g_quirc, QR_W, QR_H) != 0) {
		release();
		(void)snprintf(line, cap, "qr failed memory");
		return;
	}
	rc = camInit();
	if (R_FAILED(rc)) {
		release();
		(void)snprintf(line, cap, "qr failed camInit %08lx", (unsigned long)rc);
		return;
	}
	rc = camera_open();
	if (R_FAILED(rc)) {
		camExit();
		release();
		(void)snprintf(line, cap, "qr failed camera %08lx", (unsigned long)rc);
		return;
	}
	LightEvent_Init(&g_stop, RESET_STICKY);
	LightLock_Init(&g_lock);
	g_fresh = 0;
	(void)svcGetThreadPriority(&prio, CUR_THREAD_HANDLE);   // on failure the 0x30 default stands
	prio += QR_PRIO_BELOW;
	prio = prio > QR_PRIO_LOWEST ? QR_PRIO_LOWEST : prio;
	g_thread = threadCreate(reader, NULL, QR_STACK, prio, -2, false);
	if (g_thread == NULL) {
		(void)CAMU_Activate(SELECT_NONE);
		camExit();
		release();
		(void)snprintf(line, cap, "qr failed thread");
		return;
	}
	(void)snprintf(line, cap, "qr started");
}

int kitqr_poll(char *line, size_t cap) {
	int fresh;

	if (g_thread == NULL) {
		return 0;
	}
	LightLock_Lock(&g_lock);
	fresh = g_fresh;
	if (fresh) {
		(void)snprintf(line, cap, "%s", g_result);
		g_fresh = 0;
	}
	LightLock_Unlock(&g_lock);
	return fresh;
}

void kitqr_stop(void) {
	if (g_thread == NULL) {
		return;
	}
	LightEvent_Signal(&g_stop);
	(void)threadJoin(g_thread, U64_MAX);   // the reader's waits are all bounded (frame 1 s, pause 0.5 s)
	threadFree(g_thread);
	g_thread = NULL;
	(void)CAMU_Activate(SELECT_NONE);
	camExit();
	release();
}

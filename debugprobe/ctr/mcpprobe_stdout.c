/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe ctr layer: stdout and stderr to the debugger (KIT-PLAN K1-B). A tee devoptab for the two streams: a write goes to the
   device the app had (the console, a file) and its bytes also go through svcOutputDebugString, which Luma's GDB stub forwards as `O`
   packets; the caught run's log shows them as stdout lines.
   - the app's own device is kept: the bytes are written to it first, unchanged, and mcpprobe_stdout_flush puts it back at exit;
   - one line per svc call, at most MCPPROBE_STDOUT_LINE (256) bytes: a longer line is cut into pieces of that size;
   - a stderr line is prefixed "E:" (the prefix counts toward the 256), so the host can tell the two apart;
   - the lock is never held across the svc: a line is copied out first, so a stopped printer does not block the other threads.
   MCPPROBE_STDOUT defaults to 1 here; the test app builds with 0 until a forwarding tee has run on hardware (a printf screen drawn
   every frame would otherwise become one debug event per line).
   Compiled only in MCPPROBE builds (the Makefile's ifeq ($(MCPPROBE),1) block lists it); the mailbox ABI is unchanged. */
#include <3ds.h>

#include <errno.h>
#include <stdio.h>
#include <string.h>
#include <sys/iosupport.h>

#include "../include/mcpprobe_cfg.h"
#include "mcpprobe_ctr.h"

#if MCPPROBE_STDOUT

#define LINE_MAX_BYTES 256

typedef struct {
	char buf[LINE_MAX_BYTES];
	int len;
	int prefix; /* 0 for stdout, 2 for "E:" on stderr */
} line_t;

static LightLock g_lock;
static line_t g_out = {.prefix = 0}, g_err = {.prefix = 2};
static devoptab_t g_dotab_out, g_dotab_err;
static const devoptab_t *g_old_out, *g_old_err; /* what STD_OUT / STD_ERR were before the install */
static int g_installed;

/* under the lock: take the next finished line out of `data` into `out` (a copy), at a newline or at the line limit; returns the
   bytes consumed. An unfinished line stays in the stream's buffer until the next call; *outn is 0 when no line finished. */
static size_t line_take(line_t *l, const char *data, size_t n, char *out, int *outn)
{
	size_t i;
	*outn = 0;
	for (i = 0; i < n; i++) {
		char c = data[i];
		if (c == '\r') {
			continue;
		}
		if (c == '\n' || l->len >= LINE_MAX_BYTES) {
			if (l->len > l->prefix) {
				memcpy(out, l->buf, (size_t)l->len);
				*outn = l->len;
			}
			l->len = l->prefix;
			if (c == '\n') {
				return i + 1;
			}
			if (*outn > 0) {
				return i; /* the limit: this byte starts the next piece */
			}
		}
		l->buf[l->len++] = c;
	}
	return n;
}

static void line_send(const char *out, int outn)
{
	if (outn > 0) {
		svcOutputDebugString(out, outn);
	}
}

static ssize_t write_stream(const devoptab_t *old, line_t *l, struct _reent *r, void *fd, const char *data, size_t n)
{
	ssize_t ret = (old != NULL && old->write_r != NULL) ? old->write_r(r, fd, data, n) : (ssize_t)n; /* the app's own device first */
	size_t i = 0;
	char out[LINE_MAX_BYTES];
	int outn;
	while (i < n) {
		LightLock_Lock(&g_lock);
		i += line_take(l, data + i, n - i, out, &outn);
		LightLock_Unlock(&g_lock);
		line_send(out, outn); /* outside the lock */
	}
	return ret;
}

static ssize_t write_out(struct _reent *r, void *fd, const char *ptr, size_t len)
{
	return write_stream(g_old_out, &g_out, r, fd, ptr, len);
}

static ssize_t write_err(struct _reent *r, void *fd, const char *ptr, size_t len)
{
	return write_stream(g_old_err, &g_err, r, fd, ptr, len);
}

void mcpprobe_stdout_install(void)
{
	if (g_installed) {
		return;
	}
	LightLock_Init(&g_lock);
	g_out.len = g_out.prefix;
	g_err.len = g_err.prefix;
	memcpy(g_err.buf, "E:", 2);
	g_old_out = devoptab_list[STD_OUT];
	g_old_err = devoptab_list[STD_ERR];
	g_dotab_out = g_old_out != NULL ? *g_old_out : g_dotab_out; /* the old device's open/close/etc. stay; only write is replaced */
	g_dotab_err = g_old_err != NULL ? *g_old_err : g_dotab_err;
	g_dotab_out.name = "mcpout";
	g_dotab_out.write_r = write_out;
	g_dotab_err.name = "mcperr";
	g_dotab_err.write_r = write_err;
	devoptab_list[STD_OUT] = &g_dotab_out;
	devoptab_list[STD_ERR] = &g_dotab_err;
	g_installed = 1;
}

/* the exit flush: send what is left of an unfinished line, then put the app's devices back */
void mcpprobe_stdout_flush(void)
{
	char out[LINE_MAX_BYTES];
	int outn;
	if (!g_installed) {
		return;
	}
	g_installed = 0; /* a second call does nothing */
	LightLock_Lock(&g_lock);
	devoptab_list[STD_OUT] = g_old_out;
	devoptab_list[STD_ERR] = g_old_err;
	outn = g_out.len > g_out.prefix ? g_out.len : 0;
	memcpy(out, g_out.buf, (size_t)outn);
	g_out.len = g_out.prefix;
	LightLock_Unlock(&g_lock);
	line_send(out, outn);
	LightLock_Lock(&g_lock);
	outn = g_err.len > g_err.prefix ? g_err.len : 0;
	memcpy(out, g_err.buf, (size_t)outn);
	g_err.len = g_err.prefix;
	LightLock_Unlock(&g_lock);
	line_send(out, outn);
}

#else

void mcpprobe_stdout_install(void) {}
void mcpprobe_stdout_flush(void) {}

#endif

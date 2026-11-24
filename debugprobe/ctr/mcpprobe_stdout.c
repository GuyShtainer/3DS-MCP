/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe ctr layer: stdout and stderr to the debugger (KIT-PLAN K1-B). A devoptab for the two streams whose write sends the
   bytes through svcOutputDebugString, which Luma's GDB stub forwards as `O` packets; the caught run's log shows them as stdout lines.
   - one line per call, at most MCPPROBE_STDOUT_LINE (256) bytes: a longer line is cut into pieces of that size;
   - a stderr line is prefixed "E:" (the prefix counts toward the 256), so the host can tell the two apart;
   - the bytes are not written anywhere else; the console / SD log paths the app set up before mcpprobe_init are replaced.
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
static int g_installed;

static void line_flush(line_t *l)
{
	if (l->len > l->prefix) {
		svcOutputDebugString(l->buf, l->len);
	}
	l->len = l->prefix;
}

/* split `data` at newlines and at the line limit; hold on to an unfinished line until the next call */
static void line_put(line_t *l, const char *data, size_t n)
{
	size_t i;
	for (i = 0; i < n; i++) {
		char c = data[i];
		if (c == '\n') {
			line_flush(l);
			continue;
		}
		if (c == '\r') {
			continue;
		}
		if (l->len >= LINE_MAX_BYTES) {
			line_flush(l);
		}
		l->buf[l->len++] = c;
	}
}

static ssize_t write_stream(line_t *l, const char *data, size_t n)
{
	LightLock_Lock(&g_lock);
	line_put(l, data, n);
	LightLock_Unlock(&g_lock);
	return (ssize_t)n;
}

static ssize_t write_out(struct _reent *r, void *fd, const char *ptr, size_t len)
{
	(void)r;
	(void)fd;
	return write_stream(&g_out, ptr, len);
}

static ssize_t write_err(struct _reent *r, void *fd, const char *ptr, size_t len)
{
	(void)r;
	(void)fd;
	return write_stream(&g_err, ptr, len);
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
	g_dotab_out.name = "mcpout";
	g_dotab_out.structSize = 0;
	g_dotab_out.write_r = write_out;
	g_dotab_err.name = "mcperr";
	g_dotab_err.structSize = 0;
	g_dotab_err.write_r = write_err;
	devoptab_list[STD_OUT] = &g_dotab_out;
	devoptab_list[STD_ERR] = &g_dotab_err;
	setvbuf(stdout, NULL, _IOLBF, 0);
	setvbuf(stderr, NULL, _IONBF, 0);
	g_installed = 1;
}

void mcpprobe_stdout_flush(void)
{
	if (!g_installed) {
		return;
	}
	LightLock_Lock(&g_lock);
	line_flush(&g_out);
	line_flush(&g_err);
	LightLock_Unlock(&g_lock);
}

#else

void mcpprobe_stdout_install(void) {}
void mcpprobe_stdout_flush(void) {}

#endif

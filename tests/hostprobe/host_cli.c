/* SPDX-License-Identifier: GPL-3.0-or-later */
/* A host CLI around the REAL debugprobe core (m14, PLAN 9 "After D and H2 have both merged"): the core runs against a
   directory on disk ("sdmc:/" is the directory given as argv[1]) on a virtual clock the Python test sets, so the real
   server code (threeds_mcp/appprobe) and the real state machine talk through files and cannot drift unseen.

   Built by tests/test_hostprobe_core.py in a temp directory with the core sources (cc -std=c11); never part of an app.
   One request per line on stdin, one reply line on stdout (flushed):
     set <ticks>        set the platform clock (system ticks at 268111856 Hz)
     init <frame_cap> [seed]  mcpprobe_core_init + start (a frame section of frame_cap bytes, 0 = none); another seed = another boot nonce
     fsdelay <ms>       every FS call of the core takes <ms> of platform time (default 0: zero virtual time, review m13)
     tick               one step of the probe thread; replies "ok <sleep_ms> <elapsed_ms>" (the FS time the step used)
     frame_end          the render thread's frame end
     fmt <n>            the pixel format the capture getter reports (default 2 = RGB565)
     is3d <0|1>         whether the getter says the right eye exists
     log <text>         mcpprobe_log
     add <name> <n>     counter <name> += n
     apt <1|2|3>        mcpprobe_core_apt_event (1 suspend, 2 wake, 3 sleep)
     viol               replies "ok <count> <first message>": the platform rules the core broke
     quit
*/
#include <dirent.h>
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#include "mcpprobe_core.h"

#define HZ 268111856u
#define PROC8 "0MCPTEST"
#define MAX_OPEN 4

static char g_root[512];
static uint64_t g_ticks;
static int g_viol;
static char g_viol_msg[160];
static int g_locked;
static int g_apt_active = 1;
static unsigned g_fs_delay_ms; /* platform time one FS call takes */
static unsigned long long g_elapsed_ms; /* the FS time spent since the last "tick" command began */
static uint32_t g_seed = 0x1234u;

/* One FS call: the platform clock moves on by g_fs_delay_ms, so the core's deadlines see real elapsed time. */
static void fs_cost(void)
{
	g_ticks += (unsigned long long)g_fs_delay_ms * (HZ / 1000u);
	g_elapsed_ms += g_fs_delay_ms;
}

static struct {
	FILE *fp;
	char path[600];
} g_open[MAX_OPEN];

static uint16_t g_fmt = MCPPROBE_FMT_RGB565;
static int g_is3d;
static uint8_t *g_pix;

static void viol(const char *msg)
{
	if (g_viol++ == 0) {
		snprintf(g_viol_msg, sizeof g_viol_msg, "%s", msg);
	}
}

static void real(const char *path, char *out, size_t cap)
{
	const char *p = strncmp(path, "sdmc:/", 6) == 0 ? path + 6 : path;
	snprintf(out, cap, "%s/%s", g_root, p);
}

static uint64_t p_ticks(void *ctx)
{
	(void)ctx;
	return g_ticks;
}

static int p_active(void *ctx)
{
	(void)ctx;
	return g_apt_active;
}

static int p_mkdir(void *ctx, const char *path)
{
	fs_cost();
	char full[700], part[700];
	size_t i;
	(void)ctx;
	real(path, full, sizeof full);
	if (mkdir(full, 0777) == 0) {
		return 0;
	}
	if (errno == EEXIST) {
		return 81;
	}
	/* parents (the SD card has /3ds-mcp/probe only after the first launch; the app's setup creates one level at a time) */
	snprintf(part, sizeof part, "%s", full);
	for (i = strlen(g_root) + 1; part[i] != '\0'; i++) {
		if (part[i] == '/') {
			part[i] = '\0';
			mkdir(part, 0777);
			part[i] = '/';
		}
	}
	return mkdir(full, 0777) == 0 ? 0 : 78;
}

static int p_isdir(void *ctx, const char *path)
{
	fs_cost();
	char full[700];
	struct stat st;
	(void)ctx;
	real(path, full, sizeof full);
	return stat(full, &st) == 0 && S_ISDIR(st.st_mode) ? 0 : MCPPROBE_FS_ENOENT;
}

static int cmp_name(const void *a, const void *b)
{
	return strcmp((const char *)a, (const char *)b);
}

static int p_list(void *ctx, const char *dir, mcpprobe_list_cb cb, void *cbctx)
{
	fs_cost();
	char full[700];
	char names[256][80];
	int n = 0, i;
	DIR *d;
	struct dirent *e;
	(void)ctx;
	real(dir, full, sizeof full);
	d = opendir(full);
	if (d == NULL) {
		return MCPPROBE_FS_ENOENT;
	}
	while ((e = readdir(d)) != NULL && n < 256) {
		if (strcmp(e->d_name, ".") != 0 && strcmp(e->d_name, "..") != 0 && strlen(e->d_name) < 80) {
			snprintf(names[n++], 80, "%s", e->d_name);
		}
	}
	closedir(d);
	qsort(names, (size_t)n, 80, cmp_name);
	for (i = 0; i < n; i++) {
		if (cb(names[i], cbctx)) {
			break;
		}
	}
	return 0;
}

static int p_read(void *ctx, const char *path, uint8_t *buf, uint32_t cap, uint32_t *got)
{
	fs_cost();
	char full[700];
	FILE *fp;
	(void)ctx;
	real(path, full, sizeof full);
	fp = fopen(full, "rb");
	if (fp == NULL) {
		return MCPPROBE_FS_ENOENT;
	}
	*got = (uint32_t)fread(buf, 1, cap, fp);
	fclose(fp);
	return 0;
}

static int p_open_w(void *ctx, const char *path, int *handle)
{
	fs_cost();
	int i;
	(void)ctx;
	for (i = 0; i < MAX_OPEN; i++) {
		if (g_open[i].fp == NULL) {
			real(path, g_open[i].path, sizeof g_open[i].path);
			g_open[i].fp = fopen(g_open[i].path, "wb");
			if (g_open[i].fp == NULL) {
				return 78;
			}
			*handle = i + 1;
			return 0;
		}
	}
	viol("too many open handles");
	return 78;
}

static int p_write(void *ctx, int handle, uint32_t off, const void *data, uint32_t len)
{
	fs_cost();
	(void)ctx;
	if (handle < 1 || handle > MAX_OPEN || g_open[handle - 1].fp == NULL) {
		viol("write through a bad handle");
		return 79;
	}
	if (fseek(g_open[handle - 1].fp, (long)off, SEEK_SET) != 0 || fwrite(data, 1, len, g_open[handle - 1].fp) != len) {
		return 78;
	}
	fflush(g_open[handle - 1].fp);
	return 0;
}

static int p_close(void *ctx, int handle)
{
	fs_cost();
	(void)ctx;
	if (handle < 1 || handle > MAX_OPEN || g_open[handle - 1].fp == NULL) {
		viol("close of a bad handle");
		return 79;
	}
	fclose(g_open[handle - 1].fp);
	g_open[handle - 1].fp = NULL;
	return 0;
}

static int p_rename(void *ctx, const char *from, const char *to)
{
	fs_cost();
	char a[700], b[700];
	struct stat st;
	int i;
	(void)ctx;
	real(from, a, sizeof a);
	real(to, b, sizeof b);
	for (i = 0; i < MAX_OPEN; i++) {
		if (g_open[i].fp != NULL && strcmp(g_open[i].path, a) == 0) {
			viol("rename of an open file");
		}
	}
	if (stat(b, &st) == 0) {
		viol("rename onto an existing name"); /* the SD card refuses it: the plan's rule 6 */
		return 77;
	}
	return rename(a, b) == 0 ? 0 : MCPPROBE_FS_ENOENT;
}

static int p_delete(void *ctx, const char *path)
{
	fs_cost();
	char full[700];
	int i;
	(void)ctx;
	real(path, full, sizeof full);
	for (i = 0; i < MAX_OPEN; i++) {
		if (g_open[i].fp != NULL && strcmp(g_open[i].path, full) == 0) {
			viol("delete of an open file");
		}
	}
	return unlink(full) == 0 ? 0 : MCPPROBE_FS_ENOENT;
}

static int p_append(void *ctx, const char *path, const void *data, uint32_t len)
{
	fs_cost();
	char full[700];
	FILE *fp;
	(void)ctx;
	real(path, full, sizeof full);
	fp = fopen(full, "ab");
	if (fp == NULL) {
		return 78;
	}
	fwrite(data, 1, len, fp);
	fclose(fp);
	return 0;
}

static int l_try(void *ctx)
{
	(void)ctx;
	if (g_locked) {
		return 0;
	}
	g_locked = 1;
	return 1;
}

static void l_unlock(void *ctx)
{
	(void)ctx;
	g_locked = 0;
}

/* The capture: 320 x 240 bottom, 400 x 240 top, GSP layout (240-pixel columns, pixel 0 of a column is the BOTTOM row), the
   pattern the Python fake app uses: r = (3x + 7s) % 32, g = (x + y) % 64, b = (x*y + 5) % 32 (RGB565). Other formats get
   the same bytes in the buffer: the test only reads the shape and, for TOO_BIG, the size. */
static const void *getter(int screen, int eye, void *ctx, uint16_t *w, uint16_t *h, uint16_t *fmt, int *is3d)
{
	(void)eye;
	(void)ctx;
	*w = screen == 0 ? 400 : 320;
	*h = 240;
	*fmt = g_fmt;
	*is3d = g_is3d;
	return g_pix;
}

static void fill_pattern(void)
{
	int s;
	g_pix = calloc(1, 400u * 240u * 4u);
	for (s = 0; s < 2; s++) { /* both screens share the buffer: the pattern of screen 1 is written last for 320 columns */
		int w = s == 0 ? 400 : 320, x, y;
		if (s == 0) {
			continue; /* the top screen is only used for the right-eye and TOO_BIG paths; its pixels are not compared */
		}
		for (x = 0; x < w; x++) {
			for (y = 0; y < 240; y++) {
				unsigned r = (unsigned)(x * 3 + s * 7) % 32, g = (unsigned)(y + x) % 64, b = (unsigned)(x * y + 5) % 32;
				uint16_t px = (uint16_t)(r << 11 | g << 5 | b);
				size_t at = ((size_t)x * 240 + (size_t)(239 - y)) * 2;
				g_pix[at] = (uint8_t)(px & 0xFF);
				g_pix[at + 1] = (uint8_t)(px >> 8);
			}
		}
	}
}

static mcpprobe_core g_core;
static mcpprobe_params g_p;

static int do_init(uint32_t frame_cap)
{
	static char proc8[] = PROC8, bid[] = "0123456789ab+probe";
	mcpprobe_layout lay;
	uint32_t log_size = 16384;
	mcpprobe_layout_make(&lay, log_size, frame_cap);
	memset(&g_p, 0, sizeof g_p);
	g_p.mailbox_bytes = lay.total_bytes;
	g_p.mailbox = aligned_alloc(8, (lay.total_bytes + 7u) & ~7u);
	memset(g_p.mailbox, 0xA5, lay.total_bytes);
	g_p.log_size = log_size;
	g_p.frame_cap = frame_cap;
	g_p.staging_bytes = MCPPROBE_STAGING_BYTES(log_size);
	g_p.staging = aligned_alloc(8, (g_p.staging_bytes + 7u) & ~7u);
	g_p.chunk_bytes = 16384;
	g_p.poll_ms = 250;
	g_p.pub_ms = 2000;
	g_p.jump_ms = 1000;
	g_p.tick_hz = HZ;
	g_p.proc8 = proc8;
	g_p.build_id = bid;
	g_p.nonce_seed = g_seed;
	g_p.build_id_addr = 0x00300000u;
	g_p.mailbox_addr = 0x00310000u;
	g_p.plat.ticks = p_ticks;
	g_p.plat.apt_active = p_active;
	g_p.plat.fs_mkdir = p_mkdir;
	g_p.plat.fs_isdir = p_isdir;
	g_p.plat.fs_list = p_list;
	g_p.plat.fs_read = p_read;
	g_p.plat.fs_open_w = p_open_w;
	g_p.plat.fs_write = p_write;
	g_p.plat.fs_close = p_close;
	g_p.plat.fs_rename = p_rename;
	g_p.plat.fs_delete = p_delete;
	g_p.plat.fs_append = p_append;
	g_p.plat.default_getter = getter;
	g_p.lock.try_lock = l_try;
	g_p.lock.unlock = l_unlock;
	if (mcpprobe_core_init(&g_core, &g_p) != 0) {
		return -1;
	}
	mcpprobe_core_start(&g_core);
	return 0;
}

int main(int argc, char **argv)
{
	char line[512];
	if (argc != 2) {
		fprintf(stderr, "usage: host_cli <sdmc root dir>\n");
		return 2;
	}
	snprintf(g_root, sizeof g_root, "%s", argv[1]);
	fill_pattern();
	setvbuf(stdout, NULL, _IOLBF, 0);
	while (fgets(line, sizeof line, stdin) != NULL) {
		unsigned long long v;
		unsigned n;
		char name[64];
		line[strcspn(line, "\r\n")] = '\0';
		if (sscanf(line, "set %llu", &v) == 1) {
			g_ticks = v;
			puts("ok");
		} else if (sscanf(line, "init %u %llu", &n, &v) >= 1) {
			g_seed = sscanf(line, "init %u %llu", &n, &v) == 2 ? (uint32_t)v : 0x1234u;
			printf(do_init(n) == 0 ? "ok\n" : "err init\n");
		} else if (sscanf(line, "fsdelay %u", &n) == 1) {
			g_fs_delay_ms = n;
			puts("ok");
		} else if (strcmp(line, "tick") == 0) {
			unsigned sleep_ms;
			g_elapsed_ms = 0;
			sleep_ms = (unsigned)mcpprobe_core_tick(&g_core);
			printf("ok %u %llu\n", sleep_ms, g_elapsed_ms);
		} else if (strcmp(line, "frame_end") == 0) {
			mcpprobe_core_frame_end(&g_core);
			puts("ok");
		} else if (sscanf(line, "fmt %u", &n) == 1) {
			g_fmt = (uint16_t)n;
			puts("ok");
		} else if (sscanf(line, "is3d %u", &n) == 1) {
			g_is3d = (int)n;
			puts("ok");
		} else if (strncmp(line, "log ", 4) == 0) {
			mcpprobe_core_log(&g_core, line + 4);
			puts("ok");
		} else if (sscanf(line, "add %63s %u", name, &n) == 2) {
			mcpprobe_core_add(&g_core, mcpprobe_core_counter(&g_core, name), n);
			puts("ok");
		} else if (sscanf(line, "apt %u", &n) == 1) {
			mcpprobe_core_apt_event(&g_core, (int)n);
			puts("ok");
		} else if (strcmp(line, "viol") == 0) {
			printf("ok %d %s\n", g_viol, g_viol_msg);
		} else if (strcmp(line, "quit") == 0) {
			puts("ok");
			break;
		} else {
			printf("err unknown command\n");
		}
	}
	return 0;
}

// The kit commands (KIT-PLAN section 2.0, S0). Compiled only with KITCMDS=1. The chord and argv tables are pure C in
// core/kitcmd.c; each command here is one function. Log lines go to LOG_DIR/kit.log.
#include <3ds.h>
#include <arpa/inet.h>
#include <errno.h>
#include <malloc.h>
#include <math.h>
#include <netinet/in.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <sys/socket.h>
#include <unistd.h>

#include "appident.h"
#include "kitcmd.h"
#include "kitrun.h"
#ifdef THREEDS_MCP_PROBE
#include "kitgray.h"
#include "kitmic.h"
#include "kitqr.h"
#endif

/* KIT-PLAN 2.K9a (review S7): in an MCPPROBE=1 build the tone's buffers go through the probe wrapper, so the sound group (queued,
   late, dry) can be present; the release build calls ndspChnWaveBufAdd exactly as before (R4 pattern). */
#ifdef THREEDS_MCP_PROBE
#define KIT_NDSP_ADD(chn, buf) mcpprobe_ndsp_queue((chn), (buf))
#else
#define KIT_NDSP_ADD(chn, buf) ndspChnWaveBufAdd((chn), (buf))
#endif

#define KIT_LOG MCP_LOG_DIR "/kit.log"
// K13 follow-up F2: the emulator half's seed. A flag file next to the script means "play it"; the script is a v2 file with the
// ring freeze flag (threeds_mcp/recipes/emu_seed.py writes both).
#define KIT_SEED_FLAG MCP_LOG_DIR "/kit-script.flag"
#define KIT_SEED_SCRIPT MCP_LOG_DIR "/kit-script.bin"
#define KIT_LISTEN_PORT 7655
#define SOC_BUF_SIZE 0x20000
#define KIT_ERRF_RESULT MAKERESULT(RL_PERMANENT, RS_INVALIDSTATE, RM_APPLICATION, 1000)
#define TONE_RATE 32000
#define TONE_SECONDS 3
#define TONE_SAMPLES (TONE_RATE * TONE_SECONDS)
#define TONE_WAVES 30   // 0.1 s each
#define TONE_WAVE_SAMPLES (TONE_SAMPLES / TONE_WAVES)
#define TONE_END_MS 3600u
#ifdef THREEDS_MCP_PROBE
// SW-1b: tone_s=<n> (MCPPROBE builds only) loops a 1 kHz tone for n seconds through two non-looping 0.5 s wave buffers refilled from kit_frame.
// 16000 samples at 32 kHz is 500 periods of 32 samples, so each buffer starts at phase 0 and the tone is continuous.
#define TONE_LOOP_WAVES 2
#define TONE_LOOP_SAMPLES 16000
#define TONE_LOOP_TAIL_MS 1100u   // the two buffers still queued when the last refill was made
#endif
#define STARVE_GAP_MS 100u
#define STARVE_END_MS 4500u   // 3 s of tone plus seven 100 ms gaps, with room to spare
#define LAST_LINE_MAX 40
#define LAST_LINE_ROW 28
#define MIC_ROW 22       // NH-A3: under the edge counters, above the getters (rows 26 to 28)
#define QR_ROW 23
#define LID_ROW 24
#define SENSE_LINE_MAX (MCP_QR_TEXT_MAX + 8u)   // the longest: "qr=" and the text
#define PLANT_X 150u
#define PLANT_Y 100u
#define PLANT_SIZE 32u
#define BOTTOM_H 240u

volatile uint32_t g_kit_counter;
static volatile uint32_t g_kit_sink;
static volatile uintptr_t g_kit_bad_addr = 0x4u;
static volatile uint32_t g_kit_target_calls;

static int g_argc;
static char **g_argv;
static int g_plant;
#ifdef THREEDS_MCP_PROBE
static int g_seed_flag;     // the seed flag file was there at start
static int g_seed_loaded;   // the script was handed to the probe (once, whatever came back)
#endif
static int g_soc_ok;
static void *g_soc_buf;
static char g_last_line[LAST_LINE_MAX];
static uint64_t kit_now_ms(void);
static int g_listen_fd = -1;
static uint64_t g_next_target_ms;
static LightLock g_lock_a, g_lock_b;

static int g_tone_on;
static int g_tone_starve;
static int g_tone_next;       // starve: the next wave to queue
static int g_gap_count;
static uint64_t g_gap_start;  // starve: when the queue ran dry before the wave being held back (0: not waiting)
static uint64_t g_tone_end_ms;
static s16 *g_tone_buf;
static ndspWaveBuf g_tone_waves[TONE_WAVES];
#ifdef THREEDS_MCP_PROBE
static int g_tone_loop_s;          // tone_s=<n> from argv (0: the plain 3 s tone)
static int g_tone_loop;            // this tone is the looping one
static int g_tone_loop_next;       // loop: the wave to queue next (0 or 1)
static uint8_t g_tone_loop_q[TONE_LOOP_WAVES];   // loop: that wave has been queued once
static uint64_t g_tone_queue_end_ms;             // loop: no new buffer after this
#endif
#ifdef THREEDS_MCP_PROBE
static int g_sense;                  // MCP_KIT_SENSE_* bits from argv ("mic=1", "qr=1")
static char g_mic_line[LAST_LINE_MAX];
static char g_qr_line[LAST_LINE_MAX];
#endif

static void kit_log(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void kit_log(const char *fmt, ...) {
	va_list ap;
	FILE *fp;
	va_start(ap, fmt);   // the last line also goes to the bottom screen (kit_draw_bottom)
	vsnprintf(g_last_line, sizeof(g_last_line), fmt, ap);
	va_end(ap);
	fp = fopen(KIT_LOG, "ab");
	if (fp == NULL) {
		return;
	}
	va_start(ap, fmt);
	vfprintf(fp, fmt, ap);
	va_end(ap);
	fputc('\n', fp);
	fclose(fp);
}

#ifdef THREEDS_MCP_PROBE
// NH-A3: a once-a-second sensor line: kept for its own row of the bottom screen and appended to kit.log.
static void kit_sense_line(char *row, size_t cap, const char *line) {
	FILE *fp;
	(void)snprintf(row, cap, "%.*s", (int)(cap - 1u), line);	/* the screen row is cut; kit.log has the whole line */
	fp = fopen(KIT_LOG, "ab");
	if (fp != NULL) {
		fprintf(fp, "%s\n", line);
		fclose(fp);
	}
}

static void kit_sense_start(uint64_t now) {
	char line[LAST_LINE_MAX];
	if ((g_sense & MCP_KIT_SENSE_MIC) != 0) {
		kitmic_start(now, line, sizeof(line));
		kit_log("%s", line);
	}
	if ((g_sense & MCP_KIT_SENSE_QR) != 0) {
		kitqr_start(line, sizeof(line));
		kit_log("%s", line);
	}
}

static void kit_sense_frame(uint64_t now) {
	char line[SENSE_LINE_MAX];
	if (kitmic_poll(now, line, sizeof(line))) {
		kit_sense_line(g_mic_line, sizeof(g_mic_line), line);
	}
	if (kitqr_poll(line, sizeof(line))) {
		kit_sense_line(g_qr_line, sizeof(g_qr_line), line);
	}
}
#endif

// ---- crash: a data abort in a function the symbolizer can name
__attribute__((noinline)) static void kit_crash_here(void) {
	volatile uint32_t *p = (volatile uint32_t *)g_kit_bad_addr;   // read from a variable: the compiler cannot see address 4
	g_kit_sink = *p;
}

// ---- hang: two threads, each takes one lock then waits on the other's; the main thread waits on both
__attribute__((noinline)) static void kit_deadlock_a(void *arg) {
	(void)arg;
	LightLock_Lock(&g_lock_a);
	svcSleepThread(100000000LL);
	LightLock_Lock(&g_lock_b);
}

__attribute__((noinline)) static void kit_deadlock_b(void *arg) {
	(void)arg;
	LightLock_Lock(&g_lock_b);
	svcSleepThread(100000000LL);
	LightLock_Lock(&g_lock_a);
}

static void kit_hang(void) {
	Thread ta, tb;
	LightLock_Init(&g_lock_a);
	LightLock_Init(&g_lock_b);
	ta = threadCreate(kit_deadlock_a, NULL, 8192, 0x30, -2, false);
	tb = threadCreate(kit_deadlock_b, NULL, 8192, 0x30, -2, false);
	if (ta != NULL) {
		threadJoin(ta, U64_MAX);
	}
	if (tb != NULL) {
		threadJoin(tb, U64_MAX);
	}
}

// ---- errf: the err:f fatal screen with a fixed result code and message
static void kit_errf(void) {
	errfInit();
	ERRF_ThrowResultWithMessage(KIT_ERRF_RESULT, "3ds-mcp kit test");
}

// ---- print: once through stdout, once through stderr
// On the console the two lines go through the debugger's HIO device, and only for the two prints: the device is
// initialised once, the std streams are redirected around the two calls, flushed, then put back (the UI's own printf
// must stay on the screen). Every return value goes to kit.log.
#ifndef THREEDS_MCP_PROBE
static void kit_print_hio(void) {
	static int hio_state;   // 0: not tried, 1: ready, -1: failed
	int saved_out, saved_err, rc;
	if (hio_state == 0) {
		int init = gdbHioDevInit();
		kit_log("print gdbHioDevInit %d", init);
		hio_state = init == 0 ? 1 : -1;
	}
	fflush(stdout);
	fflush(stderr);
	if (hio_state < 0) {
		printf("kit-print %lu\n", (unsigned long)g_kit_counter);   // no debugger device: the screen console
		fprintf(stderr, "kit-print %lu\n", (unsigned long)g_kit_counter);
		return;
	}
	saved_out = dup(1);
	saved_err = dup(2);
	rc = gdbHioDevRedirectStdStreams(false, true, true);
	kit_log("print redirect %d saved %d %d", rc, saved_out, saved_err);
	printf("kit-print %lu\n", (unsigned long)g_kit_counter);
	fprintf(stderr, "kit-print %lu\n", (unsigned long)g_kit_counter);
	fflush(stdout);
	fflush(stderr);
	if (saved_out >= 0) {
		kit_log("print restore out %d", dup2(saved_out, 1));
		close(saved_out);
	}
	if (saved_err >= 0) {
		kit_log("print restore err %d", dup2(saved_err, 2));
		close(saved_err);
	}
}
#endif

static void kit_print(void) {
#ifndef THREEDS_MCP_PROBE
	kit_print_hio();
#else
	printf("kit-print %lu\n", (unsigned long)g_kit_counter);
	fprintf(stderr, "kit-print %lu\n", (unsigned long)g_kit_counter);
#endif
}

// ---- listen: a TCP listener on a fixed port; the result goes to the log
static void kit_listen(void) {
	struct sockaddr_in addr;
	int fd;
	if (g_listen_fd >= 0) {
		kit_log("listen ok");
		return;
	}
	if (!g_soc_ok) {
		g_soc_buf = memalign(0x1000, SOC_BUF_SIZE);
		if (g_soc_buf == NULL || R_FAILED(socInit((u32 *)g_soc_buf, SOC_BUF_SIZE))) {
			free(g_soc_buf);
			g_soc_buf = NULL;
			kit_log("listen failed soc");
			return;
		}
		g_soc_ok = 1;
	}
	fd = socket(AF_INET, SOCK_STREAM, IPPROTO_IP);
	if (fd < 0) {
		kit_log("listen failed %d", errno);
		return;
	}
	memset(&addr, 0, sizeof(addr));
	addr.sin_family = AF_INET;
	addr.sin_port = htons(KIT_LISTEN_PORT);
	addr.sin_addr.s_addr = htonl(INADDR_ANY);
	if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0 || listen(fd, 1) < 0) {
		int e = errno;
		close(fd);
		kit_log("listen failed %d", e);
		return;
	}
	g_listen_fd = fd;
	kit_log("listen ok");
}

// ---- tone / starve: a 1 kHz sine through ndsp for 3 s. Tone queues all 30 waves at once. Starve feeds them from
// kit_frame, two ahead, and before every fourth wave waits until the queue has run dry and holds that wave back for
// 100 ms, so the DSP really underruns (one logged gap each).
static void tone_stop(void) {
	if (!g_tone_on) {
		return;
	}
	ndspChnReset(0);
	ndspExit();
	g_tone_starve = 0;
#ifdef THREEDS_MCP_PROBE
	g_tone_loop = 0;
#endif
	if (g_tone_buf != NULL) {
		linearFree(g_tone_buf);
		g_tone_buf = NULL;
	}
	g_tone_on = 0;
}

#ifdef THREEDS_MCP_PROBE
// loop: refill the next buffer in order once it is DONE (or was never queued), until the queue deadline
static void tone_loop_feed(uint64_t now) {
	while (g_tone_loop && now < g_tone_queue_end_ms) {
		int i = g_tone_loop_next;
		if (g_tone_loop_q[i] && g_tone_waves[i].status != NDSP_WBUF_DONE) {
			break;
		}
		g_tone_loop_q[i] = 1;
		KIT_NDSP_ADD(0, &g_tone_waves[i]);
		g_tone_loop_next = 1 - i;
	}
}

#endif

static void tone_feed(uint64_t now) {
#ifdef THREEDS_MCP_PROBE
	if (g_tone_loop) {
		tone_loop_feed(now);
		return;
	}
#endif
	while (g_tone_starve && g_tone_next < TONE_WAVES) {
		int i = g_tone_next;
		if ((i % 4) == 3) {
			if (g_tone_waves[i - 1].status != NDSP_WBUF_DONE) {
				break;   // the wave before is still playing: the queue is not dry yet
			}
			if (g_gap_start == 0) {
				g_gap_start = now;
			}
			if (now < g_gap_start + STARVE_GAP_MS) {
				break;   // dry: hold this wave back
			}
			g_gap_count++;
			kit_log("starve gap %d", g_gap_count);
			g_gap_start = 0;
		} else if (i >= 2 && g_tone_waves[i - 2].status != NDSP_WBUF_DONE) {
			break;   // two ahead is enough: one wave is always playing or queued
		}
		KIT_NDSP_ADD(0, &g_tone_waves[i]);
		g_tone_next++;
	}
}

static void kit_tone(int starve) {
	int i, nsamp = TONE_SAMPLES;
#ifdef THREEDS_MCP_PROBE
	int loop = 0;
#endif
	Result rc;
	if (g_tone_on) {
		return;
	}
	rc = ndspInit();
	if (R_FAILED(rc)) {
		kit_log("tone failed ndspInit %08lx", (unsigned long)rc);
		return;
	}
#ifdef THREEDS_MCP_PROBE
	loop = (!starve && g_tone_loop_s > 0) ? 1 : 0;
	nsamp = loop ? TONE_LOOP_WAVES * TONE_LOOP_SAMPLES : TONE_SAMPLES;
#endif
	g_tone_buf = (s16 *)linearAlloc((size_t)nsamp * sizeof(s16));
	if (g_tone_buf == NULL) {
		ndspExit();
		kit_log("tone failed linearAlloc");
		return;
	}
	for (i = 0; i < nsamp; i++) {   // 32 samples per period at 32 kHz: exactly 1 kHz
		g_tone_buf[i] = (s16)(12000.0f * sinf(6.2831853f * (float)(i % 32) / 32.0f));
	}
	DSP_FlushDataCache(g_tone_buf, (size_t)nsamp * sizeof(s16));
	ndspSetOutputMode(NDSP_OUTPUT_STEREO);
	ndspChnReset(0);
	ndspChnSetInterp(0, NDSP_INTERP_LINEAR);
	ndspChnSetRate(0, (float)TONE_RATE);
	ndspChnSetFormat(0, NDSP_FORMAT_MONO_PCM16);
	memset(g_tone_waves, 0, sizeof(g_tone_waves));
#ifdef THREEDS_MCP_PROBE
	g_tone_loop = loop;
	if (loop) {
		for (i = 0; i < TONE_LOOP_WAVES; i++) {
			g_tone_waves[i].data_pcm16 = g_tone_buf + (size_t)i * TONE_LOOP_SAMPLES;
			g_tone_waves[i].nsamples = TONE_LOOP_SAMPLES;
			g_tone_loop_q[i] = 0;
		}
		g_tone_loop_next = 0;
	} else
#endif
	{
		for (i = 0; i < TONE_WAVES; i++) {
			g_tone_waves[i].data_pcm16 = g_tone_buf + (size_t)i * TONE_WAVE_SAMPLES;
			g_tone_waves[i].nsamples = TONE_WAVE_SAMPLES;
			if (!starve) {
				KIT_NDSP_ADD(0, &g_tone_waves[i]);
			}
		}
	}
	g_tone_starve = starve;
	g_tone_next = 0;
	g_gap_count = 0;
	g_gap_start = 0;
	g_tone_on = 1;
	g_tone_end_ms = kit_now_ms() + (starve ? STARVE_END_MS : TONE_END_MS);
#ifdef THREEDS_MCP_PROBE
	if (loop) {
		g_tone_queue_end_ms = kit_now_ms() + (uint64_t)g_tone_loop_s * 1000u;
		g_tone_end_ms = g_tone_queue_end_ms + TONE_LOOP_TAIL_MS;
	}
#endif
	tone_feed(kit_now_ms());
#ifdef THREEDS_MCP_PROBE
	if (loop) {
		kit_log("tone_s started %d s", g_tone_loop_s);
		return;
	}
#endif
	kit_log(starve ? "starve started" : "tone started");
}

// ---- svcbreak: a user break in a function the symbolizer can name
__attribute__((noinline)) static void kit_break_here(void) {
	svcBreak(USERBREAK_USER);
}

// ---- args: argc and each argv through stdout
static void kit_args(void) {
	int i;
	printf("kit-args argc=%d\n", g_argc);
	for (i = 0; i < g_argc; i++) {
		printf("kit-args argv[%d]=%s\n", i, g_argv[i] != NULL ? g_argv[i] : "(null)");
	}
}

static void kit_run(mcp_kit_cmd cmd) {
	switch (cmd) {
	case MCP_KIT_CRASH: kit_crash_here(); break;
	case MCP_KIT_HANG: kit_hang(); break;
	case MCP_KIT_ERRF: kit_errf(); break;
	case MCP_KIT_PRINT: kit_print(); break;
	case MCP_KIT_LISTEN: kit_listen(); break;
	case MCP_KIT_TONE: kit_tone(0); break;
	case MCP_KIT_STARVE: kit_tone(1); break;
	case MCP_KIT_SVCBREAK: kit_break_here(); break;
	case MCP_KIT_ARGS: kit_args(); break;
	case MCP_KIT_PLANT: g_plant = 1; break;
	default: break;
	}
}

__attribute__((noinline)) void kit_target_fn(void) {
	g_kit_target_calls++;
}

// Own timers run on the system tick: the override wraps change hid and cfg getters, never the tick (S4).
static uint64_t kit_now_ms(void) {
	return svcGetSystemTick() / (SYSCLOCK_ARM11 / 1000u);
}

// S4: once a second, one line with each overridden getter, on the bottom screen and in kit.log.
static uint64_t g_getters_next_ms;
static char g_getters_line[96];
#ifdef THREEDS_MCP_PROBE
// NOHANDS-PLAN A1: what the app sees of the lid, the headset and its sleep and wake hooks. The hook runs inside aptMainLoop, so it only counts.
static aptHookCookie g_apt_cookie;
static unsigned g_sleep_hooks, g_wake_hooks;
static int g_ptmu_ok;
static char g_lid_line[48];
static void kit_apt_hook(APT_HookType hook, void *param) {
	(void)param;
	if (hook == APTHOOK_ONSLEEP) {
		g_sleep_hooks++;
	} else if (hook == APTHOOK_ONWAKEUP) {
		g_wake_hooks++;
	}
}
static void kit_lid_line(void) {
	u8 open = 0;
	int lid = -1;   // 1 open, 0 closed, -1 not known (no ptm:u)
	if (g_ptmu_ok && R_SUCCEEDED(PTMU_GetShellState(&open))) {
		lid = open != 0;
	}
	snprintf(g_lid_line, sizeof(g_lid_line), "lid=%d head=%d slept=%u woke=%u", lid, mcpprobe_get_headset() ? 1 : 0,
	         g_sleep_hooks, g_wake_hooks);
}
#endif
static void kit_getters_line(uint64_t now) {
	accelVector a = {0, 0, 0};
	angularRate g = {0, 0, 0};
	u8 vol = 0, lang = 0, reg = 0;
	float s3d;
	FILE *fp;
	if (now < g_getters_next_ms) {
		return;
	}
	g_getters_next_ms = now + 1000u;
	hidAccelRead(&a);
	hidGyroRead(&g);
	(void)HIDUSER_GetSoundVolume(&vol);
	(void)CFGU_GetSystemLanguage(&lang);
	(void)CFGU_SecureInfoGetRegion(&reg);
#ifdef THREEDS_MCP_PROBE
	s3d = mcpprobe_get_3d_slider();   // osGet3DSliderState is static inline: only this accessor sees the override
#else
	s3d = osGet3DSliderState();
#endif
	snprintf(g_getters_line, sizeof(g_getters_line), "get a=%d,%d,%d g=%d,%d,%d s3d=%.2f v=%u l=%u r=%u t=%lu",
	         a.x, a.y, a.z, g.x, g.y, g.z, (double)s3d, (unsigned)vol, (unsigned)lang,
	         (unsigned)reg, (unsigned long)time(NULL));
#ifdef THREEDS_MCP_PROBE
	kit_lid_line();
#endif
	fp = fopen(KIT_LOG, "ab");
	if (fp != NULL) {
#ifdef THREEDS_MCP_PROBE
		fprintf(fp, "%s %s\n", g_getters_line, g_lid_line);
#else
		fprintf(fp, "%s\n", g_getters_line);
#endif
		fclose(fp);
	}
}

void kit_init(int argc, char **argv) {
	int i;
	mcp_kit_cmd cmd, first = MCP_KIT_NONE;
	g_argc = argc;
	g_argv = argv;
	g_next_target_ms = kit_now_ms() + 1000u;
	for (i = 1; i < argc; i++) {
		cmd = mcp_kit_from_arg(argv[i]);
#ifdef THREEDS_MCP_PROBE
		if (mcp_kit_tone_seconds(argv[i]) != 0) {
			g_tone_loop_s = mcp_kit_tone_seconds(argv[i]);
		}
		g_sense |= mcp_kit_sense_arg(argv[i]);
#endif
		if (cmd == MCP_KIT_PLANT) {
			g_plant = 1;
		} else if (first == MCP_KIT_NONE) {
			first = cmd;
		}
	}
#ifdef THREEDS_MCP_PROBE
	{
		FILE *ff = fopen(KIT_SEED_FLAG, "rb");
		if (ff != NULL) {
			fclose(ff);
			g_seed_flag = 1;
		}
	}
	g_ptmu_ok = R_SUCCEEDED(ptmuInit());
	aptHook(&g_apt_cookie, kit_apt_hook, NULL);
	kit_sense_start(kit_now_ms());
#endif
	kit_run(first);
}

void kit_frame(uint32_t held, uint32_t down) {
	uint64_t now = kit_now_ms();
	g_kit_counter++;
	if (now >= g_next_target_ms) {
		g_next_target_ms = now + 1000u;
		kit_target_fn();
	}
	if (g_tone_on) {
		tone_feed(now);
		if (now >= g_tone_end_ms) {
			tone_stop();
		}
	}
	kit_getters_line(now);
#ifdef THREEDS_MCP_PROBE
	kit_sense_frame(now);
	{   // KIT-PLAN 2.K9c: the frame ring's hooks. Slot 0 hashes the scripted input of the frame (F2), slot 1 is marked GPU-rendered;
		// a touch is reported back as the app's own mapped point (here: the point itself).
		touchPosition tp;
		uint32_t slot0;
		if (mcp_kit_script_due(g_seed_flag, g_seed_loaded, g_plant, g_kit_counter)) {   // F2: the emulator plays the seeded script
			int rc = mcpprobe_script_from_file(KIT_SEED_SCRIPT);
			g_seed_loaded = 1;
			if (rc != 0) {
				FILE *lf = fopen(KIT_LOG, "ab");
				if (lf != NULL) {
					fprintf(lf, "seed script refused %d\n", rc);
					fclose(lf);
				}
			}
		}
		slot0 = mcp_kit_slot0(held, g_plant);   // F2: the scripted input only (B3 a), the plant changes it from its frame on
		mcpprobe_frame_hash(0, &slot0, sizeof slot0);
		mcpprobe_frame_hash_gpu(1);
		if ((held & KEY_TOUCH) != 0u) {
			hidTouchRead(&tp);
			mcpprobe_touch_mapped((int)tp.px, (int)tp.py);
		}
	}
#endif
	kit_run(mcp_kit_from_chord(held, down));
}

void kit_draw_bottom(void) {
	u16 fw, fh;
	uint32_t bpp, x, y;
	uint8_t *fb;
	if (g_getters_line[0] != '\0') {   // S4: the overridden getters, two rows above the last line
		printf("\x1b[%d;1H%.39s\x1b[K\x1b[%d;1H%.39s\x1b[K", LAST_LINE_ROW - 2, g_getters_line,
		       LAST_LINE_ROW - 1, g_getters_line + (strlen(g_getters_line) > 39u ? 39 : strlen(g_getters_line)));
	}
#ifdef THREEDS_MCP_PROBE
	if (g_mic_line[0] != '\0') {
		printf("\x1b[%d;1H%.39s\x1b[K", MIC_ROW, g_mic_line);
	}
	if (g_qr_line[0] != '\0') {
		printf("\x1b[%d;1H%.39s\x1b[K", QR_ROW, g_qr_line);
	}
	if (g_lid_line[0] != '\0') {
		printf("\x1b[%d;1H%.39s\x1b[K", LID_ROW, g_lid_line);
	}
#endif
	if (g_last_line[0] != '\0') {   // HK1-7: the app's last kit log line, one row at the bottom (the bottom console is selected)
		printf("\x1b[%d;1Hkit: %.35s\x1b[K", LAST_LINE_ROW, g_last_line);
	}
	if (!g_plant) {
		return;
	}
	fb = gfxGetFramebuffer(GFX_BOTTOM, GFX_LEFT, &fw, &fh);
	switch (gfxGetScreenFormat(GFX_BOTTOM)) {
	case GSP_RGBA8_OES: bpp = 4u; break;
	case GSP_BGR8_OES: bpp = 3u; break;
	default: bpp = 2u; break;
	}
	for (x = PLANT_X; x < PLANT_X + PLANT_SIZE; x++) {
		for (y = PLANT_Y; y < PLANT_Y + PLANT_SIZE; y++) {
			memset(fb + ((size_t)x * BOTTOM_H + (BOTTOM_H - 1u - y)) * bpp, 0xFF, bpp);   // white, whatever the format
		}
	}
}

void kit_exit(void) {
	tone_stop();
#ifdef THREEDS_MCP_PROBE
	kitmic_stop();
	kitqr_stop();
	aptUnhook(&g_apt_cookie);
	if (g_ptmu_ok) {
		ptmuExit();
		g_ptmu_ok = 0;
	}
#endif
	if (g_listen_fd >= 0) {
		close(g_listen_fd);
		g_listen_fd = -1;
	}
	if (g_soc_ok) {
		socExit();
		g_soc_ok = 0;
		free(g_soc_buf);
		g_soc_buf = NULL;
	}
}

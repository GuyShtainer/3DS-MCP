/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe core: the probe's state machine (plan v3 3.2-3.6, 4.9). Pure C11 + <stdint.h>/<string.h>: no libctru
   header, no heap, no global. The libctru layer (../ctr/) supplies the platform below; the host tests supply a fake.

   Threads: ONE probe thread calls mcpprobe_core_tick (and nothing else of the FS side); the render thread calls
   mcpprobe_core_frame_end; any thread may call log/counter/span/busy; hooks (APT) call mcpprobe_core_apt_event. */
#ifndef MCPPROBE_CORE_H
#define MCPPROBE_CORE_H

#include <stddef.h>
#include <stdint.h>

#include "../include/mcpprobe_types.h"
#include "mcpprobe_abi.h"
#include "mcpprobe_fring.h"
#include "mcpprobe_override.h"
#include "mcpprobe_ring.h"
#include "mcpprobe_feed.h"
#include "mcpprobe_sense.h"
#include "mcpprobe_snd.h"
#include "mcpprobe_wire.h"

/* ---- the platform ---- */
#define MCPPROBE_FS_OK 0
#define MCPPROBE_FS_ENOENT 1      /* not found: not an error */
#define MCPPROBE_FS_SKIPPED (-1000) /* internal: the busy rule skipped the call */

/* return nonzero to stop the listing: the platform then reads no further batch (the core stops a listing the moment the
   app is busy, the probe is suspended or it is told to stop) */
typedef int (*mcpprobe_list_cb)(const char *name, void *cbctx);

/* Test hook points: each is called right after a check passed and before its action, with NO FS call and no wait in
   between in production (the hook is NULL there). A test uses them to freeze the thread for any length. */
enum {
	MCPPROBE_PT_NONE = 0,
	MCPPROBE_PT_READ,        /* check passed, before the request file is opened */
	MCPPROBE_PT_OPEN,        /* before the .tmp is created */
	MCPPROBE_PT_HEADER,      /* before the answer header write */
	MCPPROBE_PT_CHUNK,       /* before each payload chunk write */
	MCPPROBE_PT_RENAME,      /* before the rename */
	MCPPROBE_PT_HUSH_SET,    /* between the rename of a HUSH_SET answer and setting the hush */
	MCPPROBE_PT_RESET_APPLY, /* between the rename of a reset answer and applying it */
	MCPPROBE_PT_FRAME_ARM,   /* after the check that publishes a pending frame request */
	MCPPROBE_PT_FRAME_COPY,  /* render thread: after the check, before the frame copy */
	MCPPROBE_PT_FS_RECHECK,  /* after in_flight is published, before busy is re-checked */
	MCPPROBE_PT_COUNT
};

typedef struct {
	void *ctx;
	uint64_t (*ticks)(void *ctx);     /* monotonic system ticks */
	uint64_t (*wall_ms)(void *ctx);   /* osGetTime (optional: NULL disables the jump detector) */
	int (*apt_active)(void *ctx);     /* aptIsActive (optional) */
	/* Paths are "sdmc:/..." (the ctr layer strips the prefix). Return 0, MCPPROBE_FS_ENOENT or another code. */
	int (*fs_mkdir)(void *ctx, const char *path); /* one create request: 0 when created, an error code if it exists or fails */
	int (*fs_isdir)(void *ctx, const char *path); /* one open + close of a directory: 0 when it exists */
	int (*fs_list)(void *ctx, const char *dir, mcpprobe_list_cb cb, void *cbctx);
	int (*fs_read)(void *ctx, const char *path, uint8_t *buf, uint32_t cap, uint32_t *got); /* open, read<=cap, close */
	int (*fs_open_w)(void *ctx, const char *path, int *handle); /* create + truncate */
	int (*fs_write)(void *ctx, int handle, uint32_t off, const void *data, uint32_t len);
	int (*fs_close)(void *ctx, int handle);
	int (*fs_rename)(void *ctx, const char *from, const char *to);
	int (*fs_delete)(void *ctx, const char *path);
	int (*fs_append)(void *ctx, const char *path, const void *data, uint32_t len); /* create if missing */
	mcpprobe_getter default_getter;
	void *default_getter_ctx;
	void (*point)(void *ctx, int point); /* tests only */
} mcpprobe_plat;

typedef struct {
	uint8_t *mailbox;       /* aligned(8); the section sizes below must fit */
	uint32_t mailbox_bytes;
	uint32_t log_size;      /* power of two, 4096..65536 */
	uint32_t frame_cap;     /* 0, or a multiple of 8 */
	uint8_t *staging;       /* MCPPROBE_STAGING_BYTES(log_size) bytes, 8-aligned */
	uint32_t staging_bytes;
	uint32_t chunk_bytes;   /* 4096..65536 in production; tests may go smaller */
	uint32_t poll_ms, pub_ms, jump_ms;
	uint32_t tick_hz;       /* the platform clock rate: 268111856 on a 3DS */
	const char *proc8;      /* validated by mcpprobe_proc8_valid */
	const char *build_id;   /* copied into the header (63 characters at most) */
	uint32_t nonce_seed;    /* mixed with the build id into boot_nonce */
	uint32_t build_id_addr, mailbox_addr; /* for the boot fields */
	mcpprobe_plat plat;
	mcpprobe_lock_ops lock; /* the log-ring writer lock */
	/* ABI 1.2 (cmds 8 and 9): the input script buffer (16 + 16 x script_frames bytes) and the recording buffer (16 x
	   rec_frames bytes). NULL / 0 leaves the command unsupported (the answer says so); cmds 6 and 7 need neither. */
	uint8_t *script_buf;
	uint32_t script_frames;
	uint8_t *rec_buf;
	uint32_t rec_frames;
	/* ABI 1.5: the senses' state, owned by the caller because an app's hooks are recorded in it before the core exists.
	   NULL (a build without MCPPROBE_SENSES) answers cmd 14 UNSUPPORTED. */
	mcpprobe_sense *sense;
	/* ABI 1.6: the microphone feed's state, owned by the caller with its buffer and port. NULL (a build with
	   MCPPROBE_MIC_FEED_BYTES 0) answers cmd 15 UNSUPPORTED. */
	mcpprobe_feed *feed;
	/* free bytes of the application, system and base regions. The kernel walks its free lists for this without a lock, so it
	   runs once at the first memory sample and then only for a state request (mcpprobe_v2.h). NULL reads nothing. */
	void (*mem_regions)(uint32_t out[3]);
	/* ABI 1.7: the camera feed's, in the same way (MCPPROBE_CAM_FEED_BYTES) */
	mcpprobe_camfeed *cam;
	/* ABI 1.3: the frame ring (a power of two, 256 to 4096 entries) and the touch log (a power of two). NULL / 0 leaves the
	   hooks and cmds 10 and 11 inert (the dump says cap 0). */
	mcpprobe_fr_entry *ring_buf;
	uint32_t ring_frames;
	mcpprobe_tr_entry *touch_buf;
	uint32_t touch_frames;
	/* ABI 1.4: the sound tap. snd_ring is the stereo ring the DSP's capture fills (snd_ring_frames frames, a multiple of 160), snd_buf0 and
	   snd_buf1 two chunk buffers of MCPPROBE_SND_CHUNK_MAX bytes. NULL leaves cmd 13 answering "unsupported". */
	const int16_t *snd_ring;
	uint32_t snd_ring_frames;
	uint8_t *snd_buf0, *snd_buf1;
	uint32_t snd_keep;
} mcpprobe_params;

#define MCPPROBE_STAGING_BYTES(log_size) (MCPPROBE_PUB_BYTES + MCPPROBE_STATE_EXTRA_BYTES + (log_size))

#define MCPPROBE_SCAN_MAX 48
#define MCPPROBE_REMEMBER_MAX 16
#define MCPPROBE_CLEAN_MAX 8
#define MCPPROBE_PATH_MAX 96

#define MCPPROBE_SF_PAIR 1u     /* a req- and a go- of the same (session, seq) are both listed */
#define MCPPROBE_SF_ANSWERED 2u /* an rsp-*.bin of that (session, seq) is listed */
typedef struct {
	uint8_t kind, done, deleted, flags;
	uint32_t session, seq, exp, crc;
} mcpprobe_scan_ent;

/* ABI 1.1 state that lives beside the mailbox (core/mcpprobe_v2.c): the idle run flag, the GPU hang watch and the ndsp
   channels' history. Zeroed by init. */
#define MCPPROBE_V2_NDSP_CHN 24
typedef struct {
	uint32_t idle_run;       /* the idle threads count only while this is 1 (cmd 5, or mcpprobe_idle_start) */
	uint32_t idle_gen;       /* bumped by each idle start: a thread that sees a new value drops what it had gathered (N2) */
	uint32_t idle_threads;   /* how many idle threads exist (cmd 5 reports it) */
	uint32_t gpu_in;         /* 1 while a guarded GPU call (C3D_FrameBegin, a fence wait) has not returned */
	uint32_t gpu_reported;   /* the current guarded call was already counted as a hang */
	uint64_t gpu_t0;         /* system tick the guarded call began */
	uint32_t last_mem_frame; /* the frames value of the last memory sample */
	uint8_t ndsp_seen[MCPPROBE_V2_NDSP_CHN]; /* a buffer was queued on the channel since the last reset */
	uint8_t ndsp_stream[MCPPROBE_V2_NDSP_CHN]; /* a buffer was queued while another was pending: a streaming channel (S8) */
	uint8_t ndsp_dry[MCPPROBE_V2_NDSP_CHN];  /* the channel was found empty and not yet refilled */
} mcpprobe_v2_state;

typedef struct mcpprobe_core {
	mcpprobe_params p;
	mcpprobe_layout lay;
	int ok; /* init succeeded */
	mcpprobe_header *hdr;
	mcpprobe_counters *ctr;
	mcpprobe_pub *pub;
	mcpprobe_ring_hdr *ring;
	mcpprobe_frame_hdr *fhdr;
	uint8_t *fpix;
	uint64_t t0_ticks;

	/* flags shared between threads (accessed with the MP_* atomics) */
	uint32_t busy;      /* a count: busy(1) adds, busy(0) subtracts (never below 0) */
	uint32_t in_flight;
	uint32_t wake_events;
	uint32_t susp, sleep_f, susp_events; /* the APT hooks' words; header bit 6 is susp | sleep_f (M1) */
	uint32_t stop;
	uint32_t fstate; /* frame hand-off: 0 idle, 1 pending, 2 copying, 3 done */
	uint32_t reg_busy;

	/* probe-thread state */
	uint32_t started, setup_done, setup_wait, tmp_swept, boot_fields_used, boot_written;
	uint32_t wake_seen, wake_pending, active_seen, susp_seen;
	uint32_t nonhello_acc; /* the current session had a non-hello request accepted since it became current (B1) */
	uint32_t cur_session, last_acc_seq;
	uint64_t last_wall;
	uint32_t last_ms, have_last_ms;
	uint32_t last_pub_ms;
	uint32_t hush_until;
	int wh, wh_open;
	char proc8buf[9]; /* private copies: the caller's strings may be on its stack */
	char dir[MCPPROBE_PATH_MAX];
	uint8_t reqbuf[MCPPROBE_REQ_BYTES + 1];
	uint32_t rem[MCPPROBE_REMEMBER_MAX][2];
	uint32_t rem_n, rem_next;
	uint8_t rem_pin[MCPPROBE_REMEMBER_MAX]; /* this poll: a remembered name that is in the folder but lost its scan slot */
	mcpprobe_scan_ent scan[MCPPROBE_SCAN_MAX];
	uint32_t scan_n, scan_foreign, scan_over, scan_cut;
	uint64_t poll_us_acc;

	/* the request being handled */
	struct {
		uint32_t session, seq, exp, nonce, crc;
		uint8_t cmd;
		int counted;
		uint32_t prev_acc;   /* last_acc_seq before this request was accepted */
		int other_session;   /* a hello of another session (remembered at accept) */
	} cur;
	/* a frame request waiting for the render thread (probe-thread copy; the hand-off fields are below) */
	struct {
		int active;
		uint32_t exp, cap_deadline;
		mcpprobe_req rq;
		uint32_t crc;
	} wait;
	int wait_abandon; /* the render thread was already copying when the request was cancelled: let it finish */
	struct { /* written by the probe thread before fstate = pending; read by the render thread after claiming it */
		uint8_t screen, eye;
		uint32_t session, seq, exp;
		uint32_t result;
		mcpprobe_frame_hdr toobig; /* the TOO_BIG payload: built here, never in the frame section (m4) */
	} freq;

	/* render thread */
	uint64_t last_frame_ticks;
	int have_last_frame;
	mcpprobe_getter getters[4];
	void *getter_ctx[4];

	uint64_t span_t0[MCPPROBE_MAX_SPANS];
	mcpprobe_v2_state v2;
	mcpprobe_ovr ovr; /* ABI 1.2: overrides, the input script, the recording */
	mcpprobe_fring fr; /* ABI 1.3: the frame ring and the touch log */
	mcpprobe_snd snd;  /* ABI 1.4: the sound tap */
} mcpprobe_core;

/* 0 ok; <0 error (the header, if the mailbox fits at all, has init_error set and the core stays inert) */
int mcpprobe_core_init(mcpprobe_core *c, const mcpprobe_params *p);
void mcpprobe_core_start(mcpprobe_core *c);
/* One step of the probe thread: returns how many milliseconds to sleep before the next. */
uint32_t mcpprobe_core_tick(mcpprobe_core *c);
void mcpprobe_core_frame_end(mcpprobe_core *c);
void mcpprobe_core_busy(mcpprobe_core *c, int on);
/* ONSUSPEND -> SUSPEND; ONSLEEP -> SLEEP; ONRESTORE/ONWAKEUP -> WAKE. The final state follows the LAST hook: a WAKE clears
   suspend and sleep itself, in the hook, before it counts the wake. SLEEP is kept apart from SUSPEND: only a WAKE (or a
   clock jump) ends a sleep, while the aptIsActive fallback ends a SUSPEND only. State bit 6 is the OR of both. */
enum { MCPPROBE_APT_SUSPEND = 1, MCPPROBE_APT_WAKE = 2, MCPPROBE_APT_SLEEP = 3 };
void mcpprobe_core_apt_event(mcpprobe_core *c, int ev);
/* Shutdown: after mcpprobe_core_stop no FS call starts and the probe thread's tick ends at its next check; after the
   thread is joined, mcpprobe_core_finish closes an answer handle left open (single-threaded by then). */
void mcpprobe_core_stop(mcpprobe_core *c);
void mcpprobe_core_finish(mcpprobe_core *c);

/* ABI 1.3. The app's scan (the hidScanInput wrap calls this instead of mcpprobe_ovr_scan): the script / recording as before, plus the
   scan count, the script's start tick and the touch log. */
void mcpprobe_core_scan(mcpprobe_core *c, uint32_t real_held, uint16_t real_tx, uint16_t real_ty, int16_t real_cx, int16_t real_cy);
/* Hash a buffer the app made on the CPU into slot 0..3 for this frame (CRC-32); the _gpu form marks a slot as GPU-made. */
void mcpprobe_core_frame_hash(mcpprobe_core *c, int slot, const void *buf, size_t len);
void mcpprobe_core_frame_hash_gpu(mcpprobe_core *c, int slot);
/* "Where the app thought the tap landed" for this frame's down entry of the touch log. */
void mcpprobe_core_touch_mapped(mcpprobe_core *c, int x, int y);
void mcpprobe_core_hash_screens(mcpprobe_core *c, int on);

int mcpprobe_core_log(mcpprobe_core *c, const char *text);
int mcpprobe_core_counter(mcpprobe_core *c, const char *name);
void mcpprobe_core_add(mcpprobe_core *c, int idx, uint64_t d);
void mcpprobe_core_set(mcpprobe_core *c, int idx, uint64_t v);
int mcpprobe_core_span(mcpprobe_core *c, const char *name);
void mcpprobe_core_span_begin(mcpprobe_core *c, int idx);
void mcpprobe_core_span_end(mcpprobe_core *c, int idx);
void mcpprobe_core_set_getter(mcpprobe_core *c, int screen, int eye, mcpprobe_getter g, void *ctx);

/* The boot fields (3.8) without build_id and without the blank line. Returns the length or -1. Marks the app as
   having its own boot block, so the probe does not append one. */
int mcpprobe_core_boot_fields(mcpprobe_core *c, char *buf, int cap);

/* Pure formatting of a boot block; with_build_id/with_blank true makes a whole block (the probe's own). */
int mcpprobe_boot_text(char *buf, int cap, int with_build_id, const char *build_id, uint32_t build_id_addr,
                       uint32_t mailbox_addr, uint32_t nonce, uint32_t poll_ms, int with_blank);

/* Exposed for the tests: one pub publication (bracket words, copies) with the given pub_uptime_ms. */
void mcpprobe_core_pub_copy(mcpprobe_core *c, uint32_t pub_uptime_ms);
/* The probe clock in ms since init, and the tick conversions. */
uint32_t mcpprobe_core_now_ms(const mcpprobe_core *c);
uint32_t mcpprobe_ticks_to_us(uint64_t ticks, uint32_t hz);
uint32_t mcpprobe_ticks_to_ms(uint64_t ticks, uint32_t hz);

#endif

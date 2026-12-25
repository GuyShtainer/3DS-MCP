/* SPDX-License-Identifier: GPL-3.0-or-later */
/* Host test rig: a fake platform (clock, SD folder, lock) around the real core, with invariants checked inside every
   fake FS call and hook points for freeze injection. */
#ifndef RIG_H
#define RIG_H

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../core/mcpprobe_core.h"
#include "../core/mcpprobe_crc.h"
#include "../core/mcpprobe_port.h"
#include "../core/mcpprobe_wire.h"

/* ---- tiny test harness ---- */
extern int g_checks, g_fails;
#define CHECK(cond)                                                                       \
	do {                                                                                  \
		g_checks++;                                                                       \
		if (!(cond)) {                                                                    \
			g_fails++;                                                                    \
			printf("  FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);                      \
		}                                                                                 \
	} while (0)
#define CHECK_EQ(a, b)                                                                    \
	do {                                                                                  \
		unsigned long long a_ = (unsigned long long)(a), b_ = (unsigned long long)(b);    \
		g_checks++;                                                                       \
		if (a_ != b_) {                                                                   \
			g_fails++;                                                                    \
			printf("  FAIL %s:%d: %s == %s (%llu vs %llu)\n", __FILE__, __LINE__, #a, #b, a_, b_); \
		}                                                                                 \
	} while (0)
#define CHECK_CLEAN(f)                                                                    \
	do {                                                                                  \
		g_checks++;                                                                       \
		if ((f)->viol != 0) {                                                             \
			g_fails++;                                                                    \
			printf("  FAIL %s:%d: fake platform violation (%d): %s\n", __FILE__, __LINE__, (f)->viol, (f)->viol_msg); \
		}                                                                                 \
	} while (0)
#define RUN(fn)                                                                           \
	do {                                                                                  \
		int before_ = g_fails;                                                            \
		fn();                                                                             \
		printf("%-34s %s\n", #fn, g_fails == before_ ? "ok" : "FAILED");                  \
	} while (0)

/* ---- the fake platform ---- */
#define F_MAXFILES 160
#define F_MAXLOG 30000
#define F_PROC8 "TEST0001"
#define F_DIR "sdmc:/3ds-mcp/probe/" F_PROC8 "/"

typedef struct {
	int used, open_w;
	char name[64];
	uint8_t *data;
	uint32_t len, cap;
} ffile;

enum { OP_MKDIR = 1, OP_LIST, OP_READ, OP_OPEN_W, OP_WRITE, OP_CLOSE, OP_RENAME, OP_DELETE, OP_APPEND, OP_ISDIR };

typedef struct {
	int op;
	char name[64], name2[64];
	uint32_t t_ms, off, len, exp;
	int busy_at_start;
} fop;

typedef struct fake {
	mcpprobe_core *core;
	uint32_t hz;
	uint64_t ticks;
	int64_t wall_off_ms;
	uint32_t ms_per_call;
	ffile files[F_MAXFILES];
	char dirs[4][96];
	int ndirs;
	fop *log;
	int nlog;
	int viol;
	char viol_msg[160];
	int check_steps;     /* every step op must follow its PT hook, and that check must be before exp */
	int last_pt;
	uint32_t last_pt_ms;
	void (*user_pt)(struct fake *f, int pt);
	void (*on_op)(struct fake *f, int op); /* runs inside an FS call, after it started */
	void *user;
	int fail_op, fail_nth;      /* fail the nth call of this op kind with an error */
	int op_count[16];
	int calls_total;
	int apt_active;
	int allow_rename_over;
	int viol_hushed;            /* FS calls made while the hushed bit was set */
	/* lock */
	int locked, lock_fail;
	int lock_calls;             /* every try_lock, for the sound drain's no-lock test (T7) */
	int fs_after_busy;          /* FS calls that started after busy(1) returned */
	int busy_called;
	/* B1: the names the live server may still open. Its newest group (req-, go-, rsp- of live_seq) and any name put
	   on the held list (a put in progress) must never be deleted by the probe: the delete is a violation. */
	uint32_t live_session, live_seq;
	char held[8][64];
	int nheld;
	int viol_held;              /* deletes of a held name */
	int viol_suspended;         /* FS calls that started while the suspended bit was set (M2) */
	int viol_stopped;           /* FS calls that started after mcpprobe_core_stop */
	/* M3: a hook before each name a listing delivers, and a count of the names delivered */
	void (*on_list_name)(struct fake *f, int idx);
	int list_delivered;
} fake;

typedef struct {
	uint32_t log_size, frame_cap, chunk_bytes, poll_ms, pub_ms, jump_ms;
	int wall; /* give the core a wall clock (the jump detector) */
	uint32_t script_frames, rec_frames; /* ABI 1.2: buffers for cmds 8 and 9 (0: none, the commands are unsupported) */
	uint32_t ring_frames, touch_frames; /* ABI 1.3: the frame ring and the touch log (0: none; the dump then says cap 0) */
	uint32_t snd_ring_frames, snd_keep; /* ABI 1.4: the sound tap's ring (0: none, cmd 13 answers unsupported) and the keep window */
	mcpprobe_sense *sense; /* ABI 1.5: the senses' state (NULL: cmd 14 answers unsupported) */
	mcpprobe_feed *feed;   /* ABI 1.6: the microphone feed's state and buffer (NULL: cmd 15 answers unsupported) */
	mcpprobe_camfeed *cam; /* ABI 1.7: the camera feed's, likewise */
} rig_opts;

/* the frame tests: the product default, room for a 400 x 240 BGR8 frame (288 000 bytes); the rig's default frame is
   400 x 240 RGB565 */
#define RIG_FRAME_CAP 288000u

typedef struct rig {
	fake f;
	mcpprobe_core core;
	mcpprobe_params p;
	uint8_t *mb, *staging, *script_buf, *rec_buf;
	mcpprobe_fr_entry *ring_buf;
	mcpprobe_tr_entry *touch_buf;
	int16_t *snd_ring;
	uint8_t *snd_b0, *snd_b1;
	uint32_t mb_bytes;
	/* the frame source */
	uint16_t g_w, g_h, g_fmt;
	int g_is3d, g_null;
	uint8_t *g_pix;   /* big enough for 800 x 240 x 4 when the rig has a frame section of 153 600 bytes or more */
	uint32_t g_pix_cap;
	int init_rc;
	char proc8_src[9], bid_src[32]; /* clobbered after init: the core must keep its own copies */
} rig;

typedef struct {
	int cmd;
	uint32_t session, seq, nonce, arg, screen, eye;
	uint32_t exp;     /* the marker's expiry */
	int no_marker;    /* write only the req- */
	int no_req;       /* write only the go- */
	int bad_marker_crc;
	uint32_t crc_out; /* filled in */
	uint8_t fields[28]; /* cmd 6 only */
} reqspec;

void rig_opts_default(rig_opts *o);
int rig_init(rig *r, const rig_opts *o);
void rig_free(rig *r);
void rig_set_ms(rig *r, uint32_t ms);
uint32_t rig_ms(rig *r);
void rig_start(rig *r);                 /* start + ticks until the folder and boot block are set up */
uint32_t rig_tick(rig *r);
void rig_put_req(rig *r, reqspec *s);
ffile *fake_find(fake *f, const char *name);
ffile *fake_put(fake *f, const char *name, const void *data, uint32_t len);
int fake_del(fake *f, const char *name);
int fake_count_prefix(fake *f, const char *prefix);
ffile *rig_rsp(rig *r, uint32_t s, uint32_t q);
void rig_names(uint32_t s, uint32_t q, char *req, char *rsp);
mcpprobe_header *rig_hdr(rig *r);
mcpprobe_counters *rig_ctr(rig *r);
void fake_log_clear(fake *f);
void rig_advance(rig *r, uint32_t ms);
void rig_tick_adv(rig *r);
uint32_t rig_session(rig *r, uint32_t session); /* a hello at the current time, ticked; returns the next seq */
void rig_put_cmd(rig *r, int cmd, uint32_t session, uint32_t seq, uint32_t arg, uint32_t life_ms);
int rig_ops_after(rig *r, int from_log, int op); /* count ops of a kind after a log position */
int fake_count_ops(fake *f, int op);
/* a request of the given shape for the freeze and scenario tests: returns the next free seq */
uint32_t rig_hello(rig *r, uint32_t session, uint32_t seq);
/* B1 rig invariant: this session is the live server; its newest group is held (a delete of it is a violation) */
void rig_set_live(rig *r, uint32_t session);
void fake_hold(fake *f, const char *name);

#endif

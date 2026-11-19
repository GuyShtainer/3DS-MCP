/* SPDX-License-Identifier: GPL-3.0-or-later
 * The live screen in the core (PLAN 5.4, 5.5; PROTOCOL.md 4 and 9): STREAM_START / STREAM_SET / STREAM_STOP, the FRAME
 * records, the degrade ladder as a pure function, and the encoder step the glue's mcp_enc thread calls. Pure C over
 * plat.h; no thread, no clock of its own, no heap (the 64 KB output buffer comes from the hooks the glue sets).
 *
 * Who calls what (the glue's job, not built here):
 *   mcp_net   cmd_dispatch -> cmd_stream (the three commands), then stream_pump(c, s) on every pass for the stream session.
 *   mcp_enc   loop: if (stream_want_frame(c, now)) stream_encode(c). It touches only the buffers StreamCtx owns.
 *   host      stream_step(c) does both in one thread (the fake console and the unit tests).
 * Threads meet only through StreamCtx.state under plat_lock: IDLE -> ENCODING (mcp_enc owns the buffer) -> READY ->
 * SENDING (mcp_net owns it) -> IDLE. The lock is never held across a plat_* call except plat_now_ms.
 *
 * Wire layout (this build; PROTOCOL.md leaves the details, see the hand-back):
 *   STREAM_START / STREAM_SET payload, 4 bytes: screens (1 top, 2 bottom, 3 both, +4 right eye), quality (0..3),
 *     scale (1 full, 2 half), max fps (0 = the console's default, above 60 = 60). Reply OK with no payload.
 *   FRAME (type 0x2B, stream role, console to Mac): frame flags bit 0 = same picture, bits 4..7 = the ladder rung in force.
 *     real frame payload: one 21-byte image header per screen (order top left, bottom, top right), then each screen's
 *       baseline JPEG one after the other; header: format 16, pixels and lines of the JPEG (half size: ceil(n / 2)),
 *       stride 0, flags torn / 3D / half / strip, byte length of that screen's JPEG, console tick of its capture.
 *     same frame payload (12 bytes): u32 N = the frame seq of the last real FRAME, u64 console tick of the check.
 */
#ifndef MCP_CMD_STREAM_H
#define MCP_CMD_STREAM_H

#include <stddef.h>
#include <stdint.h>

#include "cmd_shot.h"
#include "jpeg.h"
#include "proto.h"
#include "session.h"

#define CMD_T_STREAM_START 0x28u
#define CMD_T_STREAM_SET 0x29u
#define CMD_T_STREAM_STOP 0x2Au

#define STREAM_REQ_LEN 4u
#define STREAM_OUT_BYTES 65536u /* the stream arena: one whole wire frame (header, payload, tag) */
#define STREAM_PAYLOAD_MAX (STREAM_OUT_BYTES - PROTO_HEADER_LEN - PROTO_TAG_LEN)
#define STREAM_FPS_MAX 60u
#define STREAM_SAME_LEN 12u
#define STREAM_F_SAME 0x0001u /* frame flag bit 0 */
#define STREAM_RUNG_SHIFT 4u  /* frame flag bits 4..7 */
#define STREAM_JPEG_FMT 16u   /* image header format code of a JPEG (PROTOCOL.md 9) */
#define STREAM_HF_TORN SHOT_F_TORN
#define STREAM_HF_HALF SHOT_F_HALF
#define STREAM_HF_STRIP SHOT_F_STRIP

/* BUSY details of the stream commands (the plan names no better code). */
#define STREAM_BUSY_RUNNING 1u /* START while a stream (or its last encode) is still there */
#define STREAM_BUSY_QUIET 2u   /* START while QUIET is on */
#define STREAM_BUSY_IDLE 3u    /* SET with no stream running */

/* ---- the degrade ladder (PLAN 5.4), a pure function ---------------------------------------------------------------- */

/* Rungs, cumulative: rung n keeps every change of the rungs below it. PLAN order: drop frames, lower max_fps, quality one
 * level down (to low at the least), half size (2 x 2 average), top screen only. */
enum {
    RUNG_FULL = 0, /* the settings asked for */
    RUNG_DROP,     /* newest wins at once: a due frame replaces a finished one that is still waiting to be sent */
    RUNG_FPS,      /* max fps halved, not under tune.fps_floor */
    RUNG_QUAL,     /* quality one level down */
    RUNG_LOW,      /* quality low */
    RUNG_HALF,     /* half size */
    RUNG_TOP,      /* top screen only (a right eye stays with it) */
    STREAM_RUNGS
};

/* Every number the ladder and the pacing use, in one place. The plan fixes only same_ms (500) and stale_ms (2000); the
 * rest are STARTING VALUES that row H3-1 / H3-4 replace with measured ones (PLAN 12.1: no rate is built in). */
typedef struct {
    uint8_t fps_default;    /* max fps 0 in a request means this */
    uint8_t fps_floor;      /* the fps rung never goes under this (and never over the request) */
    uint8_t down_after;     /* overloaded frames in a row before a step down */
    uint8_t over_pct;       /* overloaded when the slower of encode and send takes more than this % of the frame budget */
    uint8_t calm_pct;       /* calm when it takes under this % of the budget, with no drops */
    uint8_t queue_hi;       /* frames dropped since the last step that alone make a frame overloaded */
    uint32_t down_hold_ms;  /* least time between a change and the next step down */
    uint32_t up_hold_ms;    /* calm for this long, and this long since the last change, before one step up */
    uint32_t same_ms;       /* an unchanged picture sends a "same" record at most this often (PLAN 5.4) */
    uint32_t stale_ms;      /* a finished frame older than this when its turn to be sent comes is dropped (PLAN 5.6) */
    uint32_t send_wait_ms;  /* most a frame that was partly accepted may wait for the rest before the link closes */
} StreamTune;

extern const StreamTune STREAM_TUNE_DEFAULT;

typedef struct {
    uint8_t screens; /* 1 top, 2 bottom, 4 right eye, as SHOT */
    uint8_t quality; /* MJ_Q_LOW .. MJ_Q_BEST */
    uint8_t scale;   /* 1 full, 2 half */
    uint8_t fps;     /* 1 .. STREAM_FPS_MAX, already defaulted */
} StreamReq;

typedef struct {
    uint8_t screens;
    uint8_t quality;
    uint8_t half;
    uint8_t fps;
    uint8_t drop; /* RUNG_DROP or above */
} StreamEff;

/* What the settings are at a rung. rung is clamped to the last rung. */
StreamEff stream_effective(const StreamReq *req, unsigned rung, const StreamTune *t);
/* 1 when the rung changes nothing for this request (it is skipped on the way down and up). RUNG_FULL and RUNG_DROP never. */
int stream_rung_noop(const StreamReq *req, unsigned rung, const StreamTune *t);
/* The next rung below (down) or above (up) that changes something; the same rung at either end. */
unsigned stream_rung_down(const StreamReq *req, unsigned rung, const StreamTune *t);
unsigned stream_rung_up(const StreamReq *req, unsigned rung, const StreamTune *t);

typedef struct {
    uint8_t rung;
    uint8_t over;          /* overloaded frames in a row */
    uint8_t calm_on;       /* a calm stretch is being counted */
    uint32_t changed_ms;   /* when the rung last changed (or the ladder started) */
    uint32_t calm_since_ms;
} LadderState;

typedef struct {
    uint32_t now_ms;
    uint32_t enc_ms;  /* the last encode, capture to finished frame */
    uint32_t send_ms; /* the last send, first byte to last byte */
    uint32_t queue;   /* frames dropped (stale, replaced, refused by the socket) since the last step */
    int quiet;        /* QUIET is on */
} LadderIn;

typedef enum { LADDER_HOLD = 0, LADDER_DOWN, LADDER_UP, LADDER_STOP } LadderAct;

LadderState ladder_start(uint32_t now_ms);
/* One step per finished or dropped frame. Pure: the new state is the return value. LADDER_STOP (quiet) leaves the state
 * alone and tells the caller to stop the stream. Down: overloaded down_after frames in a row and down_hold_ms since the
 * last change. Up: calm for up_hold_ms, and up_hold_ms since the last change. Both ends hold. */
LadderState ladder_step(const StreamTune *t, const StreamReq *req, LadderState cur, const LadderIn *in, LadderAct *act);

/* ---- the stream's state ---------------------------------------------------------------------------------------------- */

enum { STREAM_IDLE = 0, STREAM_ENCODING, STREAM_READY, STREAM_SENDING };
enum { STREAM_KIND_REAL = 0, STREAM_KIND_SAME = 1 };

typedef struct StreamCtx {
    /* set by the glue or the fake before the first command, then constant */
    int enabled;                          /* 0: STREAM_* answer UNSUPPORTED */
    uint8_t *(*take)(size_t bytes);       /* the 64 KB stream arena, or NULL; the core checks the SYSTEM floor first */
    void (*give)(uint8_t *p);
    StreamTune tune;
    uint32_t inject_enc_ms;               /* host fault switch: added to every measured encode time */
    /* under plat_lock */
    uint8_t running;
    uint8_t state;
    uint8_t abort;                        /* stopped while mcp_enc was encoding: it gives the buffer back */
    uint8_t kind;                         /* of the READY frame */
    uint8_t frame_rung;                   /* rung the READY frame was made at */
    Session *sess;
    StreamReq req;
    LadderState lad;
    uint8_t *out;                         /* the arena: [16 header][payload][8 tag] */
    uint32_t payload_len;
    uint64_t same_tick;
    uint32_t ready_ms;
    uint32_t last_start_ms;               /* when the last capture began (pacing) */
    uint32_t last_emit_ms;                /* last real or same frame accepted by the socket */
    uint32_t refused_since_ms;            /* the socket has taken nothing since this time (stalled-peer clock) */
    uint8_t refusing;
    uint32_t last_real_seq;               /* wire seq of the last real frame sent */
    int have_real;
    uint32_t enc_ms;
    uint32_t send_ms;
    uint32_t drops;                       /* since the last ladder step */
    uint32_t cand_crc[3];                 /* of the READY real frame; committed to last_crc when it is sent */
    uint32_t last_crc[3];
    uint32_t cand_key;
    uint32_t last_key;                    /* the settings and screen set of the last frame sent */
    int last_valid;
    uint32_t n_real, n_same, n_dropped, n_skipped, n_errors; /* counters, for STATUS and the tests */
    /* mcp_enc only (buf_enc and the encoder's state) */
    uint8_t strip[SHOT_STRIP_BYTES];
    McpJpegStore store;
    uint8_t work[11520];                  /* mj_work_bytes(240, 1, 0) */
} StreamCtx;

/* The two calls through the arena hooks, out of line and with plain names so tools/stack_sum.py can allow-list them. */
uint8_t *stream_hook_take(StreamCtx *st);
void stream_hook_give(StreamCtx *st, uint8_t *p);

/* Fills the context: enabled, the hooks, tune (NULL = STREAM_TUNE_DEFAULT). Not running. */
void stream_init(StreamCtx *st, uint8_t *(*take)(size_t), void (*give)(uint8_t *), const StreamTune *tune);

/* The three commands (stream role only; any other role, and a console with no enabled stream, answers UNSUPPORTED). A
 * payload of the wrong length or a value out of range is BAD_FRAME and the connection closes. 0 keep, 1 close. */
int cmd_stream(Session *s, const ProtoHeader *h, const uint8_t *payload);

/* Stop the stream (STREAM_STOP, QUIET, REBOOT's stop path, a lost connection). Safe at any time on any thread but mcp_enc;
 * while mcp_enc is encoding the buffer is given back by it when it finishes. */
void stream_stop(struct CmdCtx *c);
/* A session ended (called by cmd_session_gone): stops the stream when s is its connection. */
void stream_session_gone(struct CmdCtx *c, const Session *s);
/* 1 while a stream is running (STATUS byte 118). */
int stream_running(const struct CmdCtx *c);

/* mcp_enc: is a frame due? 1 = the caller must now call stream_encode (state is ENCODING). Also stops the stream when QUIET is on. */
int stream_want_frame(struct CmdCtx *c, uint32_t now_ms);
/* mcp_enc: capture and encode one frame into the arena. 0 = a frame is READY, or nothing is to be sent (an unchanged
 * picture inside same_ms); else a negative MCP_E_ code and the frame is counted as dropped. */
int stream_encode(struct CmdCtx *c);
/* mcp_net: send the READY frame (a "same" frame is built here, it needs the wire seq). Never waits on a stalled peer: a
 * socket that takes nothing drops the frame; a frame it took only in part must finish within tune.send_wait_ms or the
 * link closes (a half frame cannot be dropped). 0 keep, 1 close (also: no frame accepted for MCP_SEND_STALL_MS). */
int stream_pump(struct CmdCtx *c, Session *s);
/* One thread doing all three, for the fake and the tests. Returns what stream_pump returns. */
int stream_step(struct CmdCtx *c);

#endif

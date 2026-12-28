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
 * SENDING (mcp_net owns it) -> IDLE; a READY frame waits for mcp_net and goes back to ENCODING only when a capture is due
 * and the frame is older than tune.stale_ms, so it could no longer be sent, and
 * SENDING lasts over many stream_pump calls when the socket takes a frame in pieces. The lock is never held across a
 * plat_* call except plat_now_ms. An arena is given back by the one thread that is using it when a stop comes (mcp_enc
 * while it encodes, mcp_net while it sends), else by the stopping thread.
 *
 * Wire layout (this build; PROTOCOL.md leaves the details, see the hand-back):
 *   STREAM_START / STREAM_SET payload, 4 bytes: screens (1 top, 2 bottom, 3 both, +4 right eye), quality (0..3),
 *     scale (1 full, 2 half), max fps (0 = the console's default, above 60 = 60). Reply OK with no payload.
 *   FRAME (type 0x2B, stream role, console to Mac): frame flags bit 0 = same picture, bit 1 = stopped, bits 4..7 = the
 *     ladder rung in force. A stopped record (STREAM_F_STOPPED) has 6 bytes: u16 code of PROTOCOL.md 5, u32 detail.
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
#define STREAM_F_STOPPED 0x0002u /* frame flag bit 1: the stream ended by itself (v3.4) */
#define STREAM_STOPPED_LEN 6u
/* F1: the stopped record of a stream that put nothing on the wire for tune.noframe_ms is MCP_E_IO with this detail:
 * bits 24..31 the main reason (STREAM_WHY_*), bits 16..23 frames dropped as stale, 8..15 refused by the socket, 0..7
 * replaced by a newer capture (each count saturates at 255). */
#define STREAM_WHY_STALE 1u    /* most drops: a finished frame was older than stale_ms at its turn */
#define STREAM_WHY_REFUSED 2u  /* most drops: the socket took no byte of a new frame */
#define STREAM_WHY_REPLACED 3u /* most drops: a waiting frame was replaced by a newer capture before it was sent */
#define STREAM_WHY_ERRORS 5u   /* most drops: encode errors (L2: counted in n_errors, not in a drop count) */
#define STREAM_WHY_SILENT 4u   /* no drop at all: no frame was ever finished (mcp_enc makes nothing) */
#define STREAM_PIN_MASK 0x007Eu /* STREAM_START / SET frame flags: bit n (1..6) = rung n is never taken */
#define STREAM_RUNG_SHIFT 4u  /* frame flag bits 4..7 */
#define STREAM_JPEG_FMT 16u   /* image header format code of a JPEG (PROTOCOL.md 9) */
#define STREAM_HF_TORN SHOT_F_TORN
#define STREAM_HF_HALF SHOT_F_HALF
#define STREAM_HF_STRIP SHOT_F_STRIP

/* BUSY details of the stream commands (the plan names no better code). */
#define STREAM_BUSY_RUNNING 1u /* START while a stream (or its last encode) is still there */
#define STREAM_BUSY_QUIET 2u   /* START while QUIET is on */
#define STREAM_BUSY_IDLE 3u    /* SET with no stream running */
#define STREAM_BUSY_MENU 4u    /* START while the Rosalina menu is open (PLAN 2.4) */
#define STREAM_LOWMEM_FLOOR 0u /* LOW_MEMORY: free memory would fall under the floor, or could not be read */
#define STREAM_LOWMEM_ARENA 1u /* LOW_MEMORY: the arena hook refused */

/* ---- the degrade ladder (PLAN 5.4), a pure function ---------------------------------------------------------------- */

/* Rungs, cumulative: rung n keeps every change of the rungs below it. PLAN order: drop frames, lower max_fps, quality one
 * level down (to low at the least), half size (2 x 2 average), top screen only. */
enum {
    RUNG_FULL = 0, /* the settings asked for */
    RUNG_DROP,     /* the reported state "frames are being dropped"; this changes nothing in the settings */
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
    uint32_t send_stall_ms; /* a frame partly sent: the link closes when no byte was taken for this long (H3) */
    uint32_t err_stop_ms;   /* an encoder error (not TOO_BIG) that lasts this long stops the stream (H3) */
    uint32_t noframe_ms;    /* F1: no frame accepted by the socket for this long (nothing half sent): a stopped record says why */
} StreamTune;

extern const StreamTune STREAM_TUNE_DEFAULT;

typedef struct {
    uint8_t screens; /* 1 top, 2 bottom, 4 right eye, as SHOT */
    uint8_t quality; /* MJ_Q_LOW .. MJ_Q_BEST */
    uint8_t scale;   /* 1 full, 2 half */
    uint8_t fps;     /* 1 .. STREAM_FPS_MAX, already defaulted */
    uint8_t pin;     /* bit n (1..6): the Mac pinned rung n, it is never taken */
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
/* The ladder forced one rung down at once (a frame that does not fit the arena), ignoring down_after and down_hold_ms.
 * *at_bottom is 1 when there was no rung left (the state is then unchanged). Pure. */
LadderState ladder_force_down(const StreamTune *t, const StreamReq *req, LadderState cur, uint32_t now_ms, int *at_bottom);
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
    uint32_t payload_cap;                 /* most payload bytes of a frame (STREAM_PAYLOAD_MAX; a host test lowers it) */
    /* under plat_lock */
    uint8_t running;
    uint8_t state;
    uint8_t abort;                        /* stopped while mcp_enc encodes or mcp_net sends: that thread gives the buffer back */
    uint8_t tx_busy;                      /* mcp_net is inside a send call (the lock is dropped) */
    uint8_t kind;                         /* of the READY frame */
    uint8_t frame_rung;                   /* rung the READY frame was made at */
    Session *sess;
    Session *tx_sess;                     /* the connection a half-sent frame is on (state SENDING) */
    Session *note_sess;                   /* a stopped record is owed to this connection */
    uint16_t note_code;
    uint32_t note_detail;
    uint8_t note_rung;
    StreamReq req;
    LadderState lad;
    uint8_t *out;                         /* the arena: [16 header][payload][8 tag] */
    uint32_t payload_len;
    uint64_t same_tick;
    uint32_t ready_ms;
    uint32_t last_start_ms;               /* when the last capture began (pacing); mcp_enc's clock only */
    uint8_t started;                      /* F1: a capture has begun since START (the first one is due at once, whatever the clocks) */
    uint32_t pump_ms;                     /* F1: mcp_net's clock at its last pump pass: an age on mcp_net's own clock, skew-free */
    uint32_t errors_at_start;             /* L2: n_errors when this stream began (the stop reason counts only this stream's errors) */
    uint32_t noframe_from_ms;             /* M3: mcp_net's clock when its last pump gap over 500 ms ended (the no-frame count starts no earlier) */
    uint32_t last_emit_ms;                /* last real or same frame accepted by the socket */
    uint32_t refused_since_ms;            /* the socket has taken nothing since this time (stalled-peer clock) */
    uint8_t refusing;
    uint32_t last_real_seq;               /* wire seq of the last real frame sent */
    int have_real;
    uint32_t tx_off;                      /* bytes of the frame the socket has taken */
    uint32_t tx_total;
    uint32_t tx_seq;
    uint32_t tx_t0;                       /* before the tag: the send time counts it (S8) */
    uint32_t tx_progress_ms;              /* when a byte was last taken */
    uint8_t tx_kind;
    uint8_t err_active;                   /* an encoder error run is being timed */
    uint32_t err_since_ms;
    uint32_t enc_ms;
    uint32_t send_ms;
    uint32_t cand_cap_tk;                 /* the READY frame's capture (the CRC pass) and encode, in ticks: the timing ring's t[0], t[2] */
    uint32_t cand_enc_tk;
    uint64_t tx_t0_tk;                    /* ticks at tx_t0: the ring's send time is in ticks too */
    uint32_t drops;                       /* since the last ladder step */
    uint32_t cand_crc[3];                 /* of the READY real frame; committed to last_crc when it is sent */
    uint32_t last_crc[3];
    uint32_t cand_key;
    uint32_t last_key;                    /* the settings and screen set of the last frame sent */
    int last_valid;
    uint32_t n_real, n_same, n_dropped, n_skipped, n_errors; /* counters, for STATUS and the tests */
    uint32_t n_drop_stale, n_drop_refused, n_drop_replaced, n_drop_unusable; /* F1: n_dropped by reason (the close paths are in none) */
    uint32_t skew_ms;                     /* F1: the most a cross-thread clock read was seen behind the other (0 = never) */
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

/* Stop the stream (STREAM_STOP, REBOOT's stop path, Mcp_OnPreTerm). Safe at any time on any thread; while mcp_enc encodes
 * or mcp_net sends, that thread gives the buffer back when it notices (a frame half on the wire is finished first). The
 * arena hooks therefore run on mcp_net and on mcp_enc and must be thread-safe; teardown (miniSocExit) waits for
 * stream_quiesced. No stopped record is sent. */
void stream_stop(struct CmdCtx *c);
/* A stop the Mac is told about (PROTOCOL.md 4, stopped record): code is an MCP_E_ code, detail its detail. stream_pump
 * sends the record on the connection once nothing is half sent. Same thread rules as stream_stop. */
void stream_stop_why(struct CmdCtx *c, unsigned code, uint32_t detail);
/* The glue's 500 ms memory poll: a running stream stops with LOW_MEMORY 0 when free SYSTEM memory is under the floor. */
void stream_mem_poll(struct CmdCtx *c, uint64_t free_bytes);
/* 1 when the stream is running on connection s (the session's 60 s idle rule skips it then; the Mac sends nothing). */
int stream_owns(const struct CmdCtx *c, const Session *s);
/* 1 when no thread holds the arena any more: idle, no buffer, no abort pending. The teardown waits for it. mcp_enc at
 * priority 0x3F can be starved for seconds under a busy app: until it runs, an aborted encode keeps the arena (H3 measures
 * the time from stop to arena back), and a START in that time answers BUSY 1. */
int stream_quiesced(const struct CmdCtx *c);
/* mcp_net, at the top of session_send for a stream connection: finishes a frame that is half sent, so that no other record
 * lands inside it (send_all rule: progress-based, MCP_SEND_STALL_MS). 0 = done or nothing was in flight, 1 = close. */
int stream_tx_finish(struct CmdCtx *c, Session *s);
/* A session ended (called by cmd_session_gone): stops the stream when s is its connection. */
void stream_session_gone(struct CmdCtx *c, const Session *s);
/* 1 while a stream is running (STATUS byte 118). */
int stream_running(const struct CmdCtx *c);

/* mcp_enc: is a frame due? 1 = the caller must now call stream_encode (state is ENCODING). 0 when QUIET is on (mcp_net's
 * stream_pump does the stop). A READY frame that is waiting holds the next capture off; past tune.stale_ms it is replaced,
 * counted as dropped and given to the ladder. */
int stream_want_frame(struct CmdCtx *c, uint32_t now_ms);
/* mcp_enc: capture and encode one frame into the arena. 0 = a frame is READY, or nothing is to be sent (an unchanged
 * picture inside same_ms); else a negative MCP_E_ code and the frame is counted as dropped. */
int stream_encode(struct CmdCtx *c);
/* mcp_net, every pass for the stream connection (also after a stop, until stream_quiesced): sends the READY frame (a "same"
 * frame is built here, it needs the wire seq) with one non-blocking plat_net_send per call. A socket that takes no byte
 * of a new frame drops it; a frame taken in part stays SENDING and is continued on the next calls, and the link closes
 * only when no byte was taken for tune.send_stall_ms. Also sends an owed stopped record. 0 keep, 1 close (also: no frame
 * accepted for MCP_SEND_STALL_MS). */
int stream_pump(struct CmdCtx *c, Session *s);
/* One thread doing all three, for the fake and the tests. Returns what stream_pump returns. */
int stream_step(struct CmdCtx *c);

#endif

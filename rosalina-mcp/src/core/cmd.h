/* SPDX-License-Identifier: GPL-3.0-or-later
 * The command layer: what an authenticated session may ask (PROTOCOL.md section 4). This slice: PING, STATUS (cmd_sys.c)
 * and SHOT (cmd_shot.c); every other type is answered ERR UNSUPPORTED. Role rule (section 4.2): STATUS and SHOT need the
 * control role, PING any role; a command on the wrong role is ERR UNSUPPORTED (the plan names no better code).
 */
#ifndef MCP_CMD_H
#define MCP_CMD_H

#include <stddef.h>
#include <stdint.h>

#include "cmd_shot.h"
#include "journal.h"
#include "proto.h"
#include "radio.h"
#include "session.h"
#include "sha256.h"
#ifdef MCP_AUTO_UPDATE
#include "trial.h"
#endif

/* Frame type of SHOT (proto.h has no name for it yet). */
#define CMD_T_SHOT 0x20u

#define CMD_STRIP_BYTES 16384u /* buf_shot: one strip */

/* ---- M1b-2: S commands, the pending list, the worker (PROTOCOL.md 4.1; PLAN 6.2, 9.3) ---------------------------------
 * The network thread (session_pump -> cmd_dispatch) only ACCEPTS an S command: it checks the op id, puts the command on
 * the pending list (state PEND_QUEUED) and answers nothing yet. The worker (cmd_worker_step, mcp_work on the console) takes
 * the oldest queued command, writes its journal `begin` line (then it is in the op ring), runs it, writes `done` and
 * leaves the reply in the entry; the network thread sends it (cmd_deliver, called by session_pump). A queued command whose
 * session ends is removed and never runs. A running one finishes; its reply is dropped. OP_QUERY answers `pending` from
 * this list and everything else from the ring, in memory.
 * Commands that do something to the link itself after OK (NET_RELEASE, REBOOT) have `post` set: the OK is delivered first,
 * then the worker runs the post step, then writes `done`. If the OK never reached the Mac the post step is not run (the
 * journal gets `cancel`). */
#define CMD_PEND_MAX 8u
#define CMD_REPLY_MAX 40u     /* bytes of an OK payload a command can leave in its pending entry (M6a: 40 = FS_WRITE_BEGIN, FS_HASH) */
#define CMD_PROGRESS_MS 5000u /* PROTOCOL 6.4: a PROGRESS frame every 5 s while a command is queued or running */
#define CMD_PROGRESS_LEN 19u  /* u8 job kind, u64 done, u64 total, u16 seconds in the current SD or AM call */

/* PEND_TAKEN (B1): the worker has picked the entry and is writing its `begin` line (it may block on the SD). The entry is
 * in use (accept and find_id skip it), OP_QUERY answers it `pending`, and a session that ends meanwhile only clears
 * `owner`: after the write the worker sees owner 0 and writes `cancel` instead of running it. */
enum { PEND_FREE = 0, PEND_QUEUED, PEND_RUNNING, PEND_REPLY, PEND_POST, PEND_TAKEN };
/* job kinds (PROTOCOL.md 8) */
enum { JOB_NONE = 0, JOB_WRITE, JOB_READ, JOB_HASH, JOB_INSTALL, JOB_TITLE_DELETE, JOB_STAGED, JOB_RECOVERY, JOB_OTHER };

#define CMD_T_OP_QUERY 0x16u
#define CMD_T_REBOOT 0x19u
#define CMD_T_CLOCK_SET 0x1Fu /* control, S: op_id(16), u64 the console's new local time, ms since 2000 */
#define CMD_T_SELF_REMOVE 0x51u
#define CMD_T_SELFTEST 0x60u /* debug builds only (MCP_SELFTEST); release answers UNSUPPORTED */
#ifdef MCP_SELFTEST
extern const char mcp_tag_selftest[]; /* T5a's tag (PLAN 3.5), read by cmd_selftest */
#endif

#define REBOOT_FORCE 1u
#define REBOOT_OFF 2u /* switch off instead of restarting; never carries force */
#define SELF_REMOVE_CXI "/luma/sysmodules/rosalina.cxi"
#define SELF_REMOVE_OFF "/luma/sysmodules/rosalina.cxi.off"
/* SELFTEST (host and debug builds): payload op_id(16), u8 selector, u32 argument. Selectors 0x10 = a fake long job of
 * <arg> seconds that is a hash (a new SD call every second), 0x11 = a fake job of <arg> seconds that is ONE stalled SD
 * call. Roles control and bulk. PROTOCOL.md's selectors 1 to 5 are the console glue's (CmdCtx.selftest_glue; NULL answers UNSUPPORTED). */
#define SELFTEST_FAKE_HASH 0x10u
#define SELFTEST_FAKE_STALL 0x11u
#define SELFTEST_MAX_S 3600u
/* S1-1: the 5-byte form (PROTOCOL.md section 3): u8 selector, u32 argument. Debug builds only, role control or bulk (8 and 9:
 * bulk only). 6 = send the timing record and the ring (OK u32 length, DATA, END). 7 = set the lever mask (argument 0..15;
 * OK 1 byte, the mask). 8 = the send test (argument = byte count 1..8 MB; OK u64 count; DATA frames of 64 KB of a fixed
 * pattern; END hashed). 9 = a burst; the argument packs: bits 0..1 screen (0 top, 1 bottom, 2 right eye), bit 2 half size,
 * bits 8..23 frame count (1..65535), every other bit 0. Reply: nothing while it captures (one frame per pass), then OK with a
 * 21 byte image header of one frame (bytes = one frame) and u16 frames; DATA frames of at most 64 KB, each image after the
 * other; END (u64 total, hashed). A refusal or a stop is ERR (TOO_BIG, LOW_MEMORY, BAD_FB, BUSY). The 21 byte host form
 * keeps selectors 0x10 and 0x11 only; a selector in the wrong form is BAD_FRAME. */
#define SELFTEST_TIMING 6u
#define SELFTEST_LEVERS 7u
#define SELFTEST_SENDTEST 8u
#define SELFTEST_BURST 9u
#define SELFTEST_SEND_MAX 0x800000u /* 8 MB */
#define BURST_MAX_BYTES 0x800000u   /* 8 MB: the burst arena (PLAN 2.4) */

typedef struct CmdPend {
    uint8_t state;
    uint8_t type;
    uint8_t kind;       /* job kind for PROGRESS */
    uint8_t post;
    uint8_t delivered;  /* the reply was sent whole */
    uint8_t reply_len;
    uint8_t reply_close;
    uint8_t arg8;
#if defined(MCP_TITLES) || defined(MCP_LAUNCH)
    uint8_t defer;      /* M7-1: the command writes its own `begin` / `done` / `cancel` lines (cmd_title.c): the worker writes none */
#endif
    uint8_t nolog;      /* M6a: a command without an op id: no `begin` / `done` / `cancel` line of its own */
    uint16_t big_len;   /* M6a: the OK payload is this many bytes of CmdFs.res, not `reply` (FS_LIST, FS_STAT) */
    uint16_t code;      /* 0 = OK, else the ERR code of the reply */
    uint32_t owner;     /* Session.serial of the connection; 0 once it ended */
    uint32_t order;     /* arrival order */
    uint32_t arg32;
    uint32_t detail;
    uint8_t op_id[16];
    uint8_t reply[CMD_REPLY_MAX];
} CmdPend;

/* The one job the worker is inside of for more than a step (the fake long jobs of SELFTEST; the real ones come with M6/M7). */
typedef struct CmdJob {
    int active;
    uint8_t kind;
    uint8_t slot;           /* index in CmdCtx.pend */
    uint32_t start_ms;
    uint32_t end_ms;
    uint32_t call_start_ms; /* the current SD or AM call began */
    uint64_t done;
    uint64_t total;
} CmdJob;

/* State shared by every session of the link. The glue (or the fake console) fills the first block. */
struct StreamCtx;
struct CmdTitle;

/* S1-1: the one resumable bulk send of the link (SELFTEST 8 and 9). A burst captures one frame per pass (BS_CAPTURE), then
 * sends (BS_SEND); the send test only sends. Owned by the bulk session whose serial is stored. */
enum { BS_NONE = 0, BS_CAPTURE, BS_SEND };
typedef struct BulkSend {
    uint8_t phase;
    uint8_t kind;            /* SELFTEST_SENDTEST or SELFTEST_BURST */
    uint8_t half;
    uint32_t serial;         /* Session.serial of the owner */
    uint8_t *arena;          /* burst: frames x frame_bytes, from c->burst_take */
    ShotGeom g;              /* burst: the geometry of the first frame (every frame must match it) */
    uint32_t frames;
    uint32_t frame_bytes;
    uint32_t done_frames;    /* captured */
    uint64_t total;          /* bytes to send */
    uint64_t off;            /* bytes sent */
    Sha256Ctx sha;
} BulkSend;

#ifdef MCP_RADIO
/* WO-1 (WIRELESS-OFF.md 26.2.1 3e): what the deferred `done` line needs after run_post has released the pending slot. */
typedef struct {
    uint8_t pending_done;  /* 1 from the post until cmd_radio_tick has written the `done` line */
    uint8_t type;          /* CMD_T_RADIO_OFF */
    uint32_t secs;         /* the op's own requested seconds (L4: the backstop is taken from it) */
    uint32_t t0_ms;        /* plat_now_ms() at the post */
    uint8_t note_failed;   /* 1 when the last attempt ended on a failed note write (STATUS byte 130 = 9) */
    uint8_t op_id[16];
} CmdRadio;
#endif

#ifdef MCP_LAUNCH
/* LF-1 (LAUNCH-FIX-PLAN 4.1): the staged request of an APP_LAUNCH / APP_CLOSE (the pending entry has no room for 36 bytes) and the
 * deadline of a caught context. Written on mcp_net at accept and read by the worker, always under plat_lock. */
typedef struct {
    uint8_t req_state;   /* 0 free, 1 staged */
    uint8_t media;
    uint8_t mode;        /* 0 NS launch, 1 wait for a launch by someone else */
    uint8_t flags;       /* bit 0 catch */
    uint32_t order;      /* the pending entry this request belongs to */
    uint32_t owner;      /* the session serial that sent it */
    uint32_t ns_flags;
    uint16_t wait_ms;
    uint8_t caught_live; /* 1 from an OK with caught = 1 until a client took the context, or the deadline released it */
    uint32_t caught_ms;  /* plat_now_ms() of that OK */
    uint64_t tid;
} CmdApp;
#endif

typedef struct CmdCtx {
    uint32_t boot_count;   /* STATUS: from /3ds-mcp/link/epoch */
    uint32_t journal_line; /* STATUS: the journal's current line (journal_current_line) */
    uint32_t sys_floor;    /* bytes; the SYSTEM-memory floor in force (PLAN 2.4) */
    uint32_t held_cap;     /* bytes; the total-held cap the glue ledger enforces: 0 = none (the default), 960 KB a setting (PLAN 2.4) */
    uint32_t link_start_ms; /* plat_now_ms() when the link started: STATUS uptime */
    uint8_t perm_bits;      /* STATUS byte 108 (M2-1, from mcp.ini; sent when STATUS grows past 94 bytes): bit 0 allow_write, bit 1 allow_install; 0xFF = not read */
    uint8_t delete_setting; /* STATUS byte 109 (M2-1): 0 off, 1 own, 2 any; 0xFF = not read */
    uint8_t launch_setting; /* LF-1: allow_launch of mcp.ini, 0 off, 1 own, 2 any; 0xFF = not read (APP_LAUNCH / APP_CLOSE refuse it) */
    uint16_t state_flags;  /* HELLO_R / STATUS flags except bit 0 (paired), which the session sets */
    uint16_t last_error;   /* the last ERR code sent on any session; STATUS reports it */
    LinkState link;        /* roles, the pairing code and the QUIET / KEEP_AWAKE / NET_RELEASE timers (session.h) */
    /* M1b-2. journal: caller-owned and static. NULL = none attached: S commands then get ERR JOURNAL, unless
     * allow_no_journal is 1 (S7: only the quick unit tests set it; then no op id is checked and no line is written).
     * auto_worker = 1 (the default): session_pump runs the worker itself, so a test or the fake needs no second thread;
     * the console sets it to 0 and runs mcp_work. Locking (B1): everything in this struct that both threads touch (pend,
     * job, link.release_*, link.bulk_running, the journal's ring) is read and written under plat_lock. */
    Journal *journal;
#ifdef MCP_HOST_TEST
    int allow_no_journal; /* host tests only: the console build has no such switch (R-N3) */
    uint32_t test_status_len; /* host fault switch --status-len: when 72 or more, the STATUS reply is cut to this many bytes */
#endif
    int auto_worker;
    /* CLOCK_SET: the asked time and plat_now_ms() when it came in (mcp_net writes them before the entry is queued; one CLOCK_SET at a time) */
    uint64_t clock_ms;
    uint32_t clock_at_ms;
    uint32_t sess_serial;  /* last Session.serial handed out */
    uint32_t pend_order;
    uint32_t test_job_secs; /* host fault switch --hash-s: when not 0, every SELFTEST fake job lasts this long */
    CmdJob job;
    /* M1c-1: the SD free reading STATUS byte 74 sends (all ones = not read). Written by cmd_sd_free_poll (the worker),
     * read by cmd_status (mcp_net): both under plat_lock. The rest is the worker's bookkeeping for when to read again. */
    uint64_t sd_free;
    /* STATUS bytes 72 and 73 as the last read gave them (0xFF = the read failed). Written by cmd_battery_store (the worker),
     * read by cmd_status (mcp_net): both under plat_lock. bat_read: 0 until the first read. */
    uint32_t bat_ms; /* plat_now_ms() of the last read */
    uint8_t bat[2];
    uint8_t bat_read;
    uint32_t sd_read_ms;   /* plat_now_ms() of the last reading */
    /* The stored free memory (cmd_mem_tick, STATUS), by PLAT_REGION_*; written by mcp_net, read by the menu
     * page too (cmd_mem_shown). mem_have: bit i set once read. */
    uint64_t mem_free[3];
    uint32_t mem_ms[3];
    uint8_t mem_have;
    uint32_t mem_hold_ms; /* no first read before this long after link_start_ms; CMD_MEM_HOLD_MS, 0 in host tests */
#ifdef MCP_LAUNCH
    /* LF-2B F1: the running application's title id STATUS byte 94 sends (all ones = not read, 0 = none). Written by cmd_title_poll
     * (the worker), read by cmd_status: both under plat_lock. */
    uint64_t running_title;
    uint32_t title_read_ms; /* plat_now_ms() of the last reading */
    int title_polled;       /* 0 until the first reading (link start) */
#endif
    int sd_polled;         /* 0 until the first reading (link start) */
    int sd_dirty;          /* a command finished since the last reading: the card may have changed */
    struct StreamCtx *stream; /* M8b: the live screen (cmd_stream.h); NULL = none, STREAM_* answer UNSUPPORTED */
    uint32_t caps_extra;      /* M8b: capability bits the glue adds to HELLO_R (bit 10 stream) */
    CmdPend pend[CMD_PEND_MAX];
    uint8_t strip[CMD_STRIP_BYTES]; /* shared by three users that never overlap (all run on the network thread's session pump):
                                       SHOT whole/split/strip blocks (cmd_shot.c), send_pattern (session.c), bsend_capture */
    /* M6a: the file commands' state (cmd_fs.h), caller-owned and static. NULL = no file layer attached: every FS_* and
     * GRANT_* type is then answered ERR UNSUPPORTED, as before M6a. */
    struct CmdFs *fs;
    /* M7-1: the title commands' state (cmd_title.h), caller-owned and static. NULL = every title type answers UNSUPPORTED. */
#ifdef MCP_TITLES
    struct CmdTitle *title;
#endif
    /* S1-1: the burst arena's take and give hooks, passed in by the glue as the stream's are (cmd_stream.h stream_init).
     * NULL = no burst: SELFTEST 9 answers UNSUPPORTED. The hook refuses (NULL) unless no other arena is held; the core has
     * already checked the SYSTEM floor. */
    volatile int enc_core;        /* STATUS byte 119: the core mcp_enc runs on (3 or 1), written by mcp_enc; anything else = not running, sent as 0xFF */
    uint32_t (*held_total)(void); /* bytes now held in all arenas (page-rounded); NULL = unknown, recorded as 0 */
    uint8_t *(*burst_take)(size_t bytes);
    void (*burst_give)(uint8_t *p);
    /* M2-2: the console glue's SELFTEST selectors (PROTOCOL.md section 3: 1 to 5; the glue serves 4 `wireless_off` and 5 a fake
     * teardown delay). NULL = UNSUPPORTED. Returns 0 (the core answers OK, no payload), PLAT_E_INVAL (TOO_BIG: the argument is
     * out of range), PLAT_E_NOSYS (UNSUPPORTED: not this selector) or another negative code (IO). Debug and host builds only. */
    int (*selftest_glue)(unsigned selector, uint32_t arg);
#ifdef MCP_RADIO
    CmdRadio radio;
#endif
#ifdef MCP_LAUNCH
    CmdApp app;
#endif
#ifdef MCP_AUTO_UPDATE
    /* AU2a: the update trial (cmd_fs_set_trial). NULL = no handle: 0x52 and 0x53 answer UNSUPPORTED and STATUS 136..153 are 0xFF. The flags are the glue's
     * cached readings (boot marker present, .bad present), filled after the early check and after an apply, a commit, a keep and a go-back. */
    Trial *trial;
    uint8_t trial_auto;      /* the ini's auto-update bit */
    uint8_t trial_marker;
    uint8_t trial_bad;
#endif
    BulkSend bsend;
    ShotJpeg sjpeg;          /* M8b-2: the JPEG SHOT pending on mcp_enc (cmd_shot.h) */
    uint8_t low_memory;      /* 1 after a burst or a send stopped on the floor; the glue shows "low memory (an applet may be open)" */
} CmdCtx;

/* S1-1 (cmd_shot.c): the bulk send under way. begin: 0, or an MCP_E_ code (BUSY, TOO_BIG, LOW_MEMORY, BAD_FB, UNSUPPORTED,
 * BAD_FRAME) with nothing taken. A begun send holds sleep (HOLD_SEND) until bsend_end, which is safe to call twice. capture:
 * one frame; 0 = more, 1 = all captured, negative = -MCP_E_ code. */
int bsend_begin_test(CmdCtx *c, const Session *s, uint32_t bytes);
int bsend_begin_burst(CmdCtx *c, const Session *s, unsigned screen, int half, unsigned frames);
int bsend_capture(CmdCtx *c);
void bsend_end(CmdCtx *c);
void bsend_burst_ok(const BulkSend *b, uint8_t out[SHOT_HDR_LEN + 2u]);

/* M8b-2 (cmd_shot.c): the JPEG SHOT, PLAN 5.5. cmd_shot answers BUSY / LOW_MEMORY / BAD_FB clean, else takes the 64 KB output
 * arena (the stream's hook) and the snapshot arena, copies the first group, and posts the job; no reply yet.
 *   mcp_enc  : if (shot_jpeg_want(c)) shot_jpeg_encode(c);   (touches StreamCtx's strip, store and work: the stream is off)
 *   mcp_net  : shot_jpeg_pump(c, s) for every session on each pass, and once with s = NULL (frees what an ended session left).
 *              Sends OK, the DATA frames and END when the job is done; a failed encode answers ERR (TOO_BIG for the sink's
 *              overflow, else IO); the SHOT_JPEG_DEADLINE_MS deadline answers ERR IO and raises abort. 0 keep, 1 close s.
 *   shot_jpeg_session_gone: cmd_session_gone's hook. shot_jpeg_quiesced: the teardown waits for it (both arenas back).
 * While pending or sending, HOLD_SEND is counted in link.send_active. */
int shot_jpeg_want(CmdCtx *c);
int shot_jpeg_encode(CmdCtx *c);
int shot_jpeg_pump(CmdCtx *c, Session *s);
void shot_jpeg_session_gone(CmdCtx *c, const Session *s);
int shot_jpeg_quiesced(const CmdCtx *c);

void cmd_init(CmdCtx *c, uint32_t boot_count, uint32_t journal_line, uint32_t sys_floor, uint32_t link_start_ms);

/* Free memory is stored, not read on a short period: the kernel walks its free lists for it without a lock, which crashed
 * a console (INSTALL-CRASH-359). A stored value is renewed at most this often, and never while a job runs. */
#define CMD_MEM_RENEW_MS 30000u
#define CMD_MEM_HOLD_MS 15000u /* after the start: HOME may be opening an application (OPEN-APP L5) */

/* mcp_net, about once a second: renews the stored SYSTEM value when due, and on a renewal sets CmdCtx.low_memory and
 * stops a running stream that is under the floor. */
void cmd_mem_tick(CmdCtx *c, uint32_t now_ms);

/* The stored free memory of region (below 3), or UINT64_MAX before its first read. Reads no region, so any thread may ask at
 * any time; the status page does while the link is up (STREAMFIX F2). Takes plat_lock. */
uint64_t cmd_mem_shown(const CmdCtx *c, unsigned region);

/* Answer one authenticated frame (never HELLO, AUTH, PAIR_*, BYE or DATA: the session handles those). Returns 0 to keep
 * the connection, 1 to close it. A failed send is a close. */
int cmd_dispatch(Session *s, const ProtoHeader *h, const uint8_t *payload);

/* STATUS reply layout (PROTOCOL.md section 8 names the fields and their order; this build carries the ones that exist,
 * little-endian, 94 bytes since M1c-1: bytes 0..71 below, then 72..93 as the table that follows says). A later slice that adds a field must say where in this table it goes.
 *   0 u16 fork build   2 u8 Luma major   3 u8 Luma minor   4 [4] Luma commit   8 u32 link uptime s
 *  12 u32 console clock s (since 2000)   16 u64 tick counter   24 u16 state flags   26 u32 boot count
 *  30 u32 journal line   34 u32 free SYSTEM   38 u32 free BASE   42 u32 free APPLICATION (all saturate at 2^32-1)
 *  46 u32 floor   50 u8 job (0 none)   51 u64 job bytes done   59 u64 job bytes total   67 u16 seconds in the SD/AM call
 *  (M1b-2: 26 and 30 come from the attached journal when there is one; 50..68 from CmdCtx.job)
 *  69 u8 random source (0 PS, 1 fallback)   70 u16 last error code
 *
 * PROTOCOL.md v3.3 section 8.1 fixes the bytes from 72 on. This build (M1c-1) sends bytes 0..93 (CMD_STATUS_LEN 94):
 * 72 and 73 as nr until the M2 glue fills them, 74 and 82..93 from the core; bytes 94 and up are not sent yet. APPEND-ONLY: a
 * field keeps its offset for good, a new one goes after byte 119 with a plan note. "nr" = the "not read" value, which
 * the console sends for a reading it does not have, could not take, or cannot place in range. Whole table: 120 bytes. This build (M8b-2 fix) sends all 120: the fields no slice fills yet (94..107, 110..113, 118) hold their "not read" value.
 *  72 u8  battery percent, at least        nr 0xFF                M2 glue (ptm:u)
 *  73 u8  charging 0 no, 1 yes             nr 0xFF                M2 glue (ptm)
 *  74 u64 SD free bytes                    nr all ones            M1c-1 (plat_fs_free_space, by mcp_work)
 *  82 u32 quiet ms left (0 off)            nr 0xFFFFFFFF          M1c-1 (LinkState)
 *  86 u32 keep-awake ms left (0 off)       nr 0xFFFFFFFF          M1c-1 (LinkState)
 *  90 u32 release ms left (0 none)         nr 0xFFFFFFFF          M1c-1 (LinkState)
 *  94 u64 running title id (0 HOME)        nr all ones            MCP_LAUNCH builds only (LF-2B F1, cmd_title_poll); the others send 0xFF
 * 102 u16 CPU clock MHz, 268 or 804        nr 0xFFFF              M2 glue (svcGetSystemInfo 0x10001)
 * 104 u32 module headroom: no value, always nr   nr 0xFFFFFFFF   never (the Mac reads MANIFEST.json, PLAN 3.5; any other
 *         value is the anomaly module_headroom_out_of_range, fix round 3 R2-S1)
 * 108 u8  permission bits: 0 allow_write, 1 allow_install, 2..7 zero        nr 0xFF   M2-1 (mcp.ini)
 * 109 u8  delete setting 0 off, 1 own, 2 any                                  nr 0xFF   M2-1 (mcp.ini)
 * 110 u8  input 0 off, 1 on by hand, 2 on by the link                         nr 0xFF   M5-1 (plat_arm_state)
 * 111 u8  debugger, as 110                                                    nr 0xFF   M5-1 (plat_arm_state)
 *         (110 and 111 also settle a lost ARM / DISARM reply after OP_QUERY done ok, PROTOCOL.md 11)
 * 112 u8  granted folders 0..16            nr 0xFF                M6a
 * 113 u8  staged update 0 none, 1 waiting  nr 0xFF (no file layer)  M6d (cmd_update_info: only a file that passed the read-back)
 * 114 [4] staged SHA-256, first 4 bytes    all zero unless 113 is 1 (0xFF included)   M6d
 * 118 u8  stream 0 off, 1 running          nr 0xFF                M8b
 * 119 u8  encoder core, 3 or 1             nr 0xFF (thread not running)   M8b-2 fix (CmdCtx.enc_core, the glue's McpStream_Core)
 * Service and card readings (72..81, 94..103) are mcp_work's last ones (link start, every 5 s with no job, SD free also
 * after each command that changed the card); STATUS answers from memory and never waits. A failed read is nr, never an
 * older value. The Mac reads len >= 72, a field only when the payload holds all of it, and ignores the bytes of a version it does not know. 120..135 are the radio's block (below); 136..153 are the update trial's, only in a
 * build with MCP_AUTO_UPDATE (cmd_sys.c status_tail; trial.h trial_status_fill: state, result, boots, stuck, seconds left, the old module, this module, flags, 0xFF).
 * From byte 72 on, an out-of-range value is read as nr plus an anomaly, never a violation (PROTOCOL.md 8.1, v3.3
 * fix round 2); the length rules stay strict. Bytes 0..71 are read as before: only their length is checked (fix round 3,
 * nit 6). This console never sends an out-of-range value. */
#ifdef MCP_AUTO_UPDATE
#define CMD_STATUS_LEN 154u /* AU2a: the trial's 18 bytes at 136; a build with no radio sends 120..135 as 0xFF filler */
#elif defined(MCP_RADIO)
#define CMD_STATUS_LEN 136u /* WO-1: 120..129 filler 0xFF (the sensors plan's), 130 end reason, 131 count, 132 off_ms */
#else
#define CMD_STATUS_LEN 120u
#endif
#define CMD_CAP_RADIO (1u << 14) /* capability bit 14: RADIO_OFF exists (WO-1); set at run time from plat_radio_state.usable */
#define CMD_CAP_APP (1u << 15)    /* capability bit 15: APP_LAUNCH and APP_CLOSE exist (LF-1); cmd_app_init sets it from plat_app_available */
#define CMD_CAP_APP_FRONT (1u << 18) /* capability bit 18: APP_LAUNCH mode 2 (bit 17 is kept for another plan); cmd_app_init sets it */
#define CMD_CAP_PAIROPS (1u << 2)  /* capability bit 2: OP_QUERY, QUIET, KEEP_AWAKE, NET_RELEASE; cmd_init sets it (cmd.c is always in the build) */
#define CMD_CAP_FILES (1u << 4)    /* capability bit 4: the file commands; cmd_fs_init sets it */
#define CMD_CAP_UPDATE (1u << 5)   /* capability bit 5: SELF_UPDATE; cmd_fs_init sets it (the staged update rides the file layer) */
#define CMD_CAP_CLOCK (1u << 19)  /* capability bit 19: CLOCK_SET exists; cmd_init sets it */
#define CMD_CAP_REBOOT (1u << 11)  /* capability bit 11: REBOOT and SELF_REMOVE; cmd_init sets it */
#define CMD_CAP_POWER_OFF (1u << 21) /* capability bit 21: REBOOT takes REBOOT_OFF; cmd_init sets it (bits 17 and 20 stay reserved) */
#define CMD_CAP_GRANTS (1u << 12)  /* capability bit 12: GRANT_ADD, GRANT_REVOKE, GRANT_LIST; cmd_fs_init sets it */
#ifdef MCP_AUTO_UPDATE
#define CMD_CAP_TRIAL (1u << 16) /* capability bit 16: UPDATE_APPLY and UPDATE_COMMIT exist and the trial bytes are real; cmd_fs_set_trial sets it (AU2a) */
#endif
#define CMD_CAP_ARM (1u << 3) /* capability bit 3: ARM and DISARM exist (M5-1); the glue and the fake set it in CmdCtx.caps_extra */
/* The ceilings of the timer fields (the "Values" column of PROTOCOL.md 8.1); cmd_status sends 0 for a time left above them (a stale deadline), never the ceiling. */
#define CMD_STATUS_QUIET_MAX_MS 3600000u
#define CMD_STATUS_KEEP_MAX_MS 1800000u
#define CMD_STATUS_RELEASE_MAX_MS 3600000u
#define CMD_SD_POLL_MS 5000u
/* Worker side (mcp_work and the fake's worker call it every pass). Reads plat_fs_free_space when no job runs and: it is
 * the first call (link start), or a command finished since the last reading, or 5 s passed. The call is made outside the
 * lock; the store is under it. A failed read stores all ones. Returns 1 when it took a reading. */
int cmd_sd_free_poll(CmdCtx *c);
#ifdef MCP_LAUNCH
/* LF-2B F1: reads plat_running_title into running_title (all ones when the read fails). force 0: only at link start and every
 * CMD_SD_POLL_MS with no job (the worker's loop calls it as often as it calls cmd_sd_free_poll); force 1: now (after APP_LAUNCH, APP_CLOSE).
 * Returns 1 when it read. */
int cmd_title_poll(CmdCtx *c, int force);
#endif

int cmd_ping(Session *s, const ProtoHeader *h, const uint8_t *payload);
int cmd_status(Session *s, const ProtoHeader *h, const uint8_t *payload);
int cmd_shot(Session *s, const ProtoHeader *h, const uint8_t *payload);

/* cmd_link.c (M1b-1): control commands that are plat.h calls plus a timer in LinkState. All need the control role (a
 * session of another role gets ERR UNSUPPORTED, as STATUS and SHOT do). A payload of the wrong length is BAD_FRAME and
 * the connection closes. */
#define CMD_T_ARM 0x12u
#define CMD_T_DISARM 0x13u
#define CMD_T_QUIET 0x14u
#define CMD_T_KEEP_AWAKE 0x15u
#define CMD_T_NET_RELEASE 0x18u
#define CMD_T_APP_LAUNCH 0x44u /* LF-1: launch an SD application, optionally caught before main (MCP_LAUNCH; PROTOCOL.md 4) */
#define CMD_T_APP_CLOSE 0x45u  /* LF-1: end the running SD application */
#define CMD_T_RADIO_OFF 0x1Du /* WO-1: wireless off on request (MCP_RADIO; PROTOCOL.md 4) */
/* ARM / DISARM / NET_RELEASE are S commands: the payload starts with the 16-byte op_id (PROTOCOL.md 4.1). Since M1b-2
 * they go through cmd_s_accept: op id check, pending list, journal lines, deferred reply (see the block at the top).
 *   ARM payload: op_id(16), u8 bits (1 input, 2 debugger). DISARM the same.
 *   reply of both (10 bytes): for input then debugger: u8 state (0 not asked, 1 started / stopped, 2 already on / not ours,
 *   3 failed), i32 LE code (0 unless state 3). ERR UNSUPPORTED when the build has no arming (plat_arm: PLAT_E_NOSYS).
 *   ARM with no control address: ERR BUSY, detail 1 (N2: a refusal, nothing changed).
 *   QUIET: u32 ms (0 ends; over 3,600,000: ERR TOO_BIG, N1). KEEP_AWAKE: u16 minutes, 0 to 30 (over 30: ERR TOO_BIG). NET_RELEASE: op_id(16), u16 minutes
 *   1 to 60 (0: BAD_FRAME; over 60: TOO_BIG); OK, then disarm, then plat_net_release; the connection closes. */
#define CMD_ARM_REPLY_LEN 10u
int cmd_arm(Session *s, const ProtoHeader *h, const uint8_t *payload, int disarm);
int cmd_quiet(Session *s, const ProtoHeader *h, const uint8_t *payload);
int cmd_keep_awake(Session *s, const ProtoHeader *h, const uint8_t *payload);
int cmd_net_release(Session *s, const ProtoHeader *h, const uint8_t *payload);

/* ---- M1b-2 ---------------------------------------------------------------------------------------------------------- */

int cmd_op_query(Session *s, const ProtoHeader *h, const uint8_t *payload);
int cmd_reboot(Session *s, const ProtoHeader *h, const uint8_t *payload);
int cmd_clock_set(Session *s, const ProtoHeader *h, const uint8_t *payload);
int cmd_self_remove(Session *s, const ProtoHeader *h, const uint8_t *payload);
int cmd_selftest(Session *s, const ProtoHeader *h, const uint8_t *payload);

/* Locking summary (B1). Network side: cmd_s_accept, cmd_session_gone, cmd_outstanding, cmd_deliver (copies the reply out
 * under the lock, sends after the unlock), cmd_progress, cmd_op_query and cmd_status take the lock themselves. Worker side:
 * cmd_worker_step, finish, run_post and the job/link writes in cmd_sys.c and cmd_link.c. Nothing holds it across a plat_*
 * call except plat_now_ms. */

/* Network side. cmd_s_accept: the checks every S command shares, then a PEND_QUEUED entry. Payload is op_id(16) then the
 * command's own fields, already length-checked by the caller; arg8 / arg32 / kind go into the entry for the worker. Returns
 * like cmd_dispatch (0 keep, 1 close); on 0 either the entry is queued or an ERR was sent (BAD_OP_ID: the id is ahead of
 * the console's or already known; BUSY: this connection already has a command outstanding, or the list is full). */
int cmd_s_accept(Session *s, const ProtoHeader *h, const uint8_t *payload, uint8_t kind, uint8_t arg8, uint32_t arg32);
/* M6a. The same for a command without an op id (FS_LIST, FS_READ, FS_HASH, FS_WRITE_END, ...): nothing is checked against
 * the journal and the worker writes no line of its own for it (CmdPend.nolog). *queued is set to 1 when an entry was queued
 * and 0 when an ERR was sent instead (the caller then undoes what it staged). Same return as cmd_s_accept. */
int cmd_w_accept(Session *s, const ProtoHeader *h, uint8_t kind, uint8_t arg8, uint32_t arg32, int *queued);
/* The op-id form with the queued answer (the file layer stages a request before it accepts). */
int cmd_s_accept_q(Session *s, const ProtoHeader *h, const uint8_t *payload, uint8_t kind, uint8_t arg8, uint32_t arg32,
                   int *queued);
/* 1 while the session has a command queued or running (no 60 s idle close then; a PROGRESS frame every 5 s). */
int cmd_outstanding(const Session *s);
/* Send the replies that are ready for this session. 0 keep, 1 close (a reply asked for it, or a send failed). */
int cmd_deliver(Session *s);
/* Send a PROGRESS frame when 5 s have passed since the last one on this connection. 0 keep, 1 close. */
int cmd_progress(Session *s);
/* A session ended (session_wipe): queued commands of it are removed and never run. */
void cmd_session_gone(Session *s);

/* Worker side. One step: a post step, or the running job's tick, or the oldest queued command. Returns 1 when it did
 * something (call again), 0 when idle or waiting for the clock. Never blocks. */
int cmd_worker_step(CmdCtx *c);
/* The battery (MODULE-NEXT-PLAN 6 and 7). The worker alone calls both. cmd_battery_due: 1 when a read is to be made now (the
 * first pass, then once a minute; never while the menu is open). cmd_battery_store: what ptm:u answered; level is its 0 to 5,
 * stored as the lowest percent of that band. ok 0 = the read failed: both bytes are 0xFF. */
#define CMD_BATTERY_EVERY_MS 60000u
#define CMD_BATTERY_OLD_MS 180000u /* a reading older than this is not sent */
int cmd_battery_due(const CmdCtx *c);
void cmd_battery_store(CmdCtx *c, int ok, uint8_t level, uint8_t charging);
/* M2-2 S1: after the link ended (a stop, a release, low memory) the worker keeps stepping while cmd_work_busy; when the job will
 * not end by itself, cmd_work_cancel closes every handle, journals `cancel` and clears the job. */
int cmd_work_busy(CmdCtx *c);
void cmd_work_cancel(CmdCtx *c);

/* The worker's helpers, shared by cmd_link.c and cmd_sys.c. cmd_exec_*: run the command; return 0 when it is finished
 * (code and reply set by cmd_pend_ok / cmd_pend_err), 1 when a long job began (CmdCtx.job). cmd_post_*: the step after OK
 * for a command with `post` set; it writes the closing `done` line itself (REBOOT needs it before the reset call). */
/* Journal lines for a command of the worker: a middle step before the call it names, and the closing `done` (result = ERR
 * code, 0 = ok; a `done` that cannot be written is owed to the journal, journal_owe_done). No-ops without a journal. */
int cmd_journal_step(CmdCtx *c, const CmdPend *p, JournalStep step);
void cmd_journal_done(CmdCtx *c, const CmdPend *p, unsigned code);
void cmd_pend_ok(CmdPend *p, const uint8_t *reply, size_t len);
void cmd_pend_err(CmdPend *p, unsigned code, uint32_t detail);
#ifdef MCP_RADIO
/* WO-1. RADIO_OFF (control, S): payload op_id(16), u32 seconds 10..1,209,600. Accept, exec, post, the undelivered hook and the
 * tick that writes the deferred `done` (cmd_link.c). cmd_radio_refusal: 0, or the BUSY detail (0x1D01, 0x1D02, 0x1D03, 0x1D05)
 * of accept checks 3 to 6; worker and network side both call it (it takes plat_lock itself). */
int cmd_radio_off(Session *s, const ProtoHeader *h, const uint8_t *payload);
uint32_t cmd_radio_refusal(CmdCtx *c, const CmdPend *self);
void cmd_radio_init(CmdCtx *c); /* sets or clears CMD_CAP_RADIO from plat_radio_state().usable; the glue calls it at link start */
int cmd_exec_radio(CmdCtx *c, CmdPend *p);
int cmd_post_radio(CmdCtx *c, CmdPend *p);
void cmd_radio_undelivered(CmdCtx *c, CmdPend *p);
void cmd_radio_tick(CmdCtx *c);
#endif
int cmd_exec_link(CmdCtx *c, CmdPend *p);
int cmd_post_link(CmdCtx *c, CmdPend *p);
int cmd_exec_sys(CmdCtx *c, CmdPend *p);
int cmd_post_sys(CmdCtx *c, CmdPend *p);
void cmd_job_tick(CmdCtx *c, CmdPend *p, int *finished);
const char *cmd_name(uint8_t type);

#endif

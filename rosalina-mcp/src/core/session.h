/* SPDX-License-Identifier: GPL-3.0-or-later
 * One connection of the link: HELLO, auth by key (PROTOCOL.md section 3), the frame loop, and the replies every command
 * layer uses. Pure C over plat.h (sockets, time, random, key), proto.c, hmac.c. One Session per connection, no heap.
 *
 * Driving it: session_init once, then session_pump whenever the network thread has time (it is non-blocking: it reads
 * what is waiting, answers every complete frame, and returns). 0 = keep the connection, 1 = close it (the caller closes
 * the socket and calls session_wipe).
 *
 * Before auth only HELLO, AUTH, BYE and the PAIR_* types (answered UNSUPPORTED: pairing by code is capability bit 2,
 * from M2) are accepted; any other type is BAD_FRAME and ends the connection. After auth every frame but DATA is tagged;
 * a DATA frame from the Mac is BAD_FRAME in this build (no upload exists yet).
 */
#ifndef MCP_SESSION_H
#define MCP_SESSION_H

#include <stddef.h>
#include <stdint.h>

#include "proto.h"

/* PROTOCOL.md section 5, the whole table. */
enum {
    MCP_E_BAD_FRAME = 1, MCP_E_BAD_AUTH = 2, MCP_E_NOT_PAIRED = 3, MCP_E_BUSY = 4, MCP_E_POLICY = 5,
    MCP_E_PERM_OFF = 6, MCP_E_NOT_FOUND = 7, MCP_E_EXISTS = 8, MCP_E_TOO_BIG = 9, MCP_E_LOW_MEMORY = 10,
    MCP_E_SYSTEM_TITLE = 11, MCP_E_RUNNING_TITLE = 12, MCP_E_BAD_CIA = 13, MCP_E_HASH_MISMATCH = 14, MCP_E_IO = 15,
    MCP_E_AM = 16, MCP_E_INERT = 17, MCP_E_UNSUPPORTED = 18, MCP_E_TORN = 19, MCP_E_JOURNAL = 20,
    MCP_E_BAD_OP_ID = 21, MCP_E_NOT_OWNED = 22, MCP_E_NO_TITLE_DB = 23, MCP_E_AM_BUSY = 24, MCP_E_BAD_MODULE = 25,
    MCP_E_PROTECTED = 26, MCP_E_NOT_EMPTY = 27, MCP_E_NO_SPACE = 28, MCP_E_BAD_FB = 29,
    MCP_E_NO_CATCH = 30, MCP_E_NS = 31 /* LF-1: APP_LAUNCH (PROTOCOL 5 v3.8) */
#ifdef MCP_AUTO_UPDATE
    , MCP_E_TRIAL = 32 /* AU2a: UPDATE_APPLY and UPDATE_COMMIT; the detail is one of MCP_TRIAL_D_* below */
#endif
};
#ifdef MCP_AUTO_UPDATE
#define MCP_TRIAL_D_TRIAL_OPEN 1u  /* a trial record exists */
#define MCP_TRIAL_D_NO_TRIAL 2u    /* commit: no trial */
#define MCP_TRIAL_D_TRIAL_ENDED 3u /* commit: the trial is over (rolled back, or stuck) */
#define MCP_TRIAL_D_DUPLICATE 4u   /* apply: the staged module is the running one */
#define MCP_TRIAL_D_KEY_MISMATCH 5u /* apply: the request's key is not this module's frozen key, or this build has none */
#endif

/* Roles of AUTH (PROTOCOL.md section 1). */
#define MCP_ROLE_CONTROL 1u
#define MCP_ROLE_BULK 2u
#define MCP_ROLE_STREAM 3u

/* The build this core reports in HELLO_R and STATUS. Luma base: v13.4, commit b3282131 (rosalina-mcp/pins.env). */
#ifndef MCP_BUILD_NUMBER /* build.sh passes -DMCP_BUILD_NUMBER=<n>u (PLAN 3.5); 1u is the host build and never matches a manifest */
#define MCP_BUILD_NUMBER 1u
#endif
/* n10: the linked ELF carries "MCP-BUILD <n>u" (n = MCP_BUILD_NUMBER, with the define's own u), so build.sh can grep for it and
 * catch a MCP_DEFINES that never reached the compile. Referenced from the HELLO_R builder so --gc-sections keeps it. */
#define MCP_STR_(x) #x
#define MCP_STR(x) MCP_STR_(x)
#define MCP_BUILD_MARKER_TEXT "MCP-BUILD " MCP_STR(MCP_BUILD_NUMBER)
extern const char mcp_build_marker[];

#define MCP_LUMA_MAJOR 13u
#define MCP_LUMA_MINOR 4u
#define MCP_LUMA_COMMIT0 0xB3u
#define MCP_LUMA_COMMIT1 0x28u
#define MCP_LUMA_COMMIT2 0x21u
#define MCP_LUMA_COMMIT3 0x31u

/* Capability bits (PROTOCOL.md section 7) that this build sets: bit 0 hello, auth, ping, status; bit 1 raw shot. */
#define MCP_CAPS 0x00000003u

/* HELLO_R state flags (section 3.1). Bit 0 is set by the session itself from the key. */
#define MCP_SF_PAIRED 0x0001u
#define MCP_SF_CODE_SHOWN 0x0008u /* bit 3: a pairing code is on the page */

#define MCP_AUTH_TIMEOUT_MS 5000u  /* PROTOCOL.md section 1 */
#define MCP_IDLE_TIMEOUT_MS 60000u
#define MCP_SEND_STALL_MS 60000u   /* a peer that stopped reading */

#define SESSION_RX_CAP (PROTO_HEADER_LEN + PROTO_MAX_LEN_CMD + PROTO_TAG_LEN)
#define SESSION_DATA_CHUNK 16384u /* payload of one DATA frame the console sends (buf_shot, PLAN 2.3) */
#define SESSION_TX_CAP (PROTO_HEADER_LEN + SESSION_DATA_CHUNK + PROTO_TAG_LEN)

enum { SESS_NEW = 0, SESS_HELLO = 1, SESS_AUTHED = 2, SESS_PAIRING = 3 /* PAIR_R sent, PAIR_FINISH due */ };

struct CmdCtx;

/* ---- link-wide state: roles, the pairing code, the timers of QUIET / KEEP_AWAKE / NET_RELEASE ------------------------
 * One per link, inside CmdCtx (caller-owned, static). Every session of the link reaches it through s->cmd->link. */
#define LINK_MAX_CONNS 3u             /* PROTOCOL.md section 1: a fourth connection is answered ERR BUSY */
#define PAIR_CODE_LEN 8u              /* base32 characters, 40 bits (PLAN 8.3) */
#define PAIR_CODE_TTL_MS 300000u      /* valid for 5 minutes ... */
#define PAIR_MAX_WRONG 3u             /* ... or 3 wrong attempts, then a new code */
#define KEEP_AWAKE_MAX_MIN 30u        /* per call; it expires 30 minutes after the last renewal */
#define NET_RELEASE_MAX_MIN 60u
#define QUIET_MAX_MS 3600000u         /* one hour; more is ERR TOO_BIG (N1) */
#define CONTROL_RECENT_MS 60000u      /* a control authentication in the last 60 s is a sleep hold reason (PLAN 4.5; S1) */

typedef struct LinkState {
    uint8_t conns;                    /* sessions admitted by session_open and not yet wiped */
    struct Session *sess[LINK_MAX_CONNS]; /* the admitted sessions (S4: pre-auth eviction; S5: role replacement) */
    uint8_t role_taken[4];            /* index = role 1..3 */
    int control_addr_ok;
    uint32_t control_addr;            /* IPv4 of the control connection: the filter address of ARM */
    int control_seen;
    uint32_t control_last_ms;         /* last control authentication (frames do not refresh it, S1) */
    uint32_t key_gen;                 /* bumped when pairing replaces the key: older sessions end */
    int code_active;                  /* a code is on the page (the glue opened it) */
    char code[PAIR_CODE_LEN];
    uint32_t code_expires_ms;
    uint8_t code_wrong;
    uint32_t codes_made;
    int quiet_on;
    uint32_t quiet_until_ms;
    int keep_on;
    uint32_t keep_until_ms;
    int release_on;
    uint32_t release_until_ms;
    int bulk_running;                 /* set by the bulk layer (M6); a sleep hold reason */
    uint8_t send_active;              /* S1-1: SHOTs and SELFTEST 8 / 9 sends under way (set before the first byte, cleared on
                                       * every exit path, under plat_lock); a sleep hold reason (HOLD_SEND) */
} LinkState;

typedef struct Session {
    int conn;
    int state;
    uint8_t role;
    int have_key; /* 1 once auth has finished: key is the session key and tags are on */
    ProtoSeq tx;
    ProtoSeq rx;
    uint8_t key[PROTO_KEY_LEN];
    uint8_t nc[16]; /* the console nonce of this connection's HELLO_R */
    uint8_t nm[16]; /* the Mac nonce of PAIR_BEGIN, and */
    uint8_t np[16]; /* the console's pairing nonce, while state is SESS_PAIRING */
    int counted;    /* admitted by session_open: session_wipe gives the slot back */
    int holds_role; /* this session holds link.role_taken[role] */
    int evicted;    /* S4 / S5: the console closed this connection; session_pump returns 1, the glue closes and wipes */
    uint32_t key_gen;
    uint32_t serial; /* M1b-2: names this connection in the pending list; 0 = none (never initialised or wiped) */
    uint32_t last_progress_ms;
    uint32_t start_ms;
    uint32_t last_rx_ms;
    size_t rx_len;
    uint32_t data_left; /* M6a: payload bytes of the DATA frame being taken (its header is already consumed); rx_buf's front is payload */
    uint8_t data_drop;  /* M6a: a failed upload: this connection's DATA frames are dropped silently until the next command */
    int pull_blocked;        /* N-B1: a download found the socket full and the clock below runs */
    uint32_t pull_block_ms;  /* when it first found the socket full (valid while pull_blocked) */
    struct CmdCtx *cmd;
    uint8_t rx_buf[SESSION_RX_CAP];
    uint8_t tx_buf[SESSION_TX_CAP];
} Session;

/* Little-endian helpers shared by the command files. */
static inline void wr_u16(uint8_t *p, uint16_t v)
{
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
}
static inline void wr_u32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
    p[2] = (uint8_t)(v >> 16);
    p[3] = (uint8_t)(v >> 24);
}
static inline void wr_u64(uint8_t *p, uint64_t v)
{
    wr_u32(p, (uint32_t)v);
    wr_u32(p + 4, (uint32_t)(v >> 32));
}
static inline uint16_t rd_u16(const uint8_t *p)
{
    return (uint16_t)((uint16_t)p[0] | (uint16_t)((uint16_t)p[1] << 8));
}
static inline uint32_t rd_u32(const uint8_t *p)
{
    return (uint32_t)rd_u16(p) | ((uint32_t)rd_u16(p + 2) << 16);
}
static inline uint64_t rd_u64(const uint8_t *p)
{
    return (uint64_t)rd_u32(p) | ((uint64_t)rd_u32(p + 4) << 32);
}

/* The glue's way in: admits a connection (at most LINK_MAX_CONNS at once). Otherwise it is session_init and a slot is held
 * until session_wipe; returns 0. When all slots are in use:
 *  - and every session has finished AUTH: it sends an untagged ERR BUSY on conn, initialises nothing, returns 1 (the caller
 *    closes the socket);
 *  - and one has not (S4: any LAN host can open three silent connections): nothing is sent, nothing admitted, it returns 2.
 *    The glue then takes session_oldest_preauth(), closes that socket, calls session_wipe on it, and calls session_open
 *    again (it may reuse the wiped Session). BUSY is thus sent only when all three are authenticated.
 * S5: a connection that completes AUTH for a role that is taken replaces the older holder: the older Session gets
 * `evicted` (and is wiped); its next session_pump returns 1 and the glue closes the socket and wipes it again (harmless). */
int session_open(Session *s, int conn, struct CmdCtx *cmd);
/* The admitted session with the oldest start that has not finished AUTH (state not SESS_AUTHED), or NULL. */
Session *session_oldest_preauth(const struct CmdCtx *cmd);

/* Pairing by code (PROTOCOL.md 3.2, PLAN 8.3). The page calls link_code_new when it opens (or when the code must be
 * replaced), link_code_clear when it closes. link_code_new returns 0 and fills text (PAIR_CODE_LEN characters, no
 * terminator), or a negative PLAT_E_* when no random bytes could be had (then no code is active). link_code_check is
 * for the page's clock: 1 when the code had expired and was replaced (read the new one with link_code_text). */
int link_code_new(struct CmdCtx *c);
void link_code_clear(struct CmdCtx *c);
int link_code_text(const struct CmdCtx *c, char text[PAIR_CODE_LEN]); /* 1 when a code is active */
int link_code_check(struct CmdCtx *c);

/* conn = the id plat_net_* uses; cmd = the command layer's context (may be shared by all sessions; not owned). */
void session_init(Session *s, int conn, struct CmdCtx *cmd);
/* Zero the key material. Call when the connection is closed. */
void session_wipe(Session *s);

/* Read what is waiting, answer every complete frame, apply the 5 s auth and 60 s idle limits. 0 keep, 1 close. */
int session_pump(Session *s);

/* ---- the sleep handshake of PLAN 4.5, as a pure function ---------------------------------------------------------
 * sleep_step(state, in, out): the machine owns no clock, no event and no socket. The glue (Mcp_OnSleepQuery in Rosalina's
 * main thread, mcp_net, the notification handler) feeds it the event and does what the out actions say.
 *
 *   SE_QUERY     handler: a sleep query arrived. in.hold_mask, in.soc_enabled (miniSocEnabled).
 *   SE_NET_WOKE  mcp_net woke on the wake event (step 3 begins). in.hold_mask is read again: a bulk job that started
 *                since step 1 makes the answer SLA_STAY_UP (nothing is torn down, the job lives) instead of SLA_TEARDOWN.
 *   SE_STEP4     handler: mcp_net signalled "link down", or the 300 ms wait ended. in.soc_enabled decides.
 *   SE_DENIED    PTMNOTIFID_SLEEP_DENIED (Mcp_OnSleepDenied).
 *   SE_TICK      the 10 s timer, or any periodic call with the clock: it fires step 4a once the time is up.
 *   SE_WAKE      the wake notification.
 */
typedef enum { SE_QUERY = 1, SE_NET_WOKE, SE_STEP4, SE_DENIED, SE_TICK, SE_WAKE } SleepEvent;
typedef enum { SL_IDLE = 0, SL_TEARDOWN, SL_DENIED_TEARDOWN, SL_ALLOWED } SleepPhase;
typedef enum { SR_NONE = 0, SR_ALLOW, SR_DENY } SleepReply;

#define HOLD_INPUT_DEBUGGER 1u /* input or the debugger is on (the stock rule) */
#define HOLD_BULK 2u           /* a bulk job is running */
#define HOLD_KEEP_AWAKE 4u     /* KEEP_AWAKE is active (30 minutes after the last renewal) */
#define HOLD_CONTROL_RECENT 8u /* a control connection was authenticated in the last 60 s */
#define HOLD_SEND 16u          /* a SHOT or a SELFTEST 8 / 9 send is under way (S1-1, G1 rev3 review-2 m7) */

#define SLA_SIGNAL_NET 1u   /* step 2: set sleep_wanted, signal mcp_net's wake event */
#define SLA_WAIT_300 2u     /* step 2: wait on the handler's event for at most 300 ms, then raise SE_STEP4 */
#define SLA_TEARDOWN 4u     /* step 3: mcp_net stops accepting, closes every link socket, miniSocExit, signals the handler */
#define SLA_STAY_UP 8u      /* step 3: a hold reason appeared; clear sleep_wanted and leave the link as it is */
#define SLA_START_LINK 16u  /* step 4a / 5: floor check, miniSocInit, listen again (waits for Wi-Fi first after a wake) */
#define SLEEP_DENIED_WINDOW_MS 10000u /* step 4a: the link starts again at most this long after a "deny" in teardown */

typedef struct {
    SleepPhase phase;
    uint32_t restart_at_ms; /* SL_DENIED_TEARDOWN: when step 4a fires */
} SleepState;

typedef struct {
    SleepEvent ev;
    uint32_t now_ms;
    uint32_t hold_mask;
    int soc_enabled;
} SleepIn;

typedef struct {
    SleepReply reply; /* what to tell PTM now; SR_NONE while the handler is still waiting */
    uint32_t actions; /* SLA_* bits */
} SleepOut;

void sleep_init(SleepState *st);
/* One step. Returns 0, or -1 for a NULL argument or an event out of range (then *out is empty). */
int sleep_step(SleepState *st, const SleepIn *in, SleepOut *out);
/* The hold reasons now true (HOLD_* bits). input_or_debugger comes from the glue: it is not link state. */
uint32_t link_hold_mask(const LinkState *l, uint32_t now_ms, int input_or_debugger);
/* Clears the *_on flag of every timer that is due (or outside its cap): the pump calls it. Takes plat_lock itself, so
 * the caller must not hold it. */
void link_timers_expire(LinkState *l, uint32_t now_ms);

/* The would-block rule (S1-1, G1 rev3 review-2 M2), called by plat_net_send in the glue and in host/plat_posix.c alike.
 *   code      the send's real result: bytes sent (>= 0), a negative converted soc error, or an IPC failure
 *   writable  the POLLOUT answer of the poll before the send (levers s0, s1) or of the one poll after it (s2 on); -1 when
 *             that poll set POLLERR, POLLHUP or POLLNVAL, or failed
 *   *wb_run   a per-connection count of would-blocks in a row
 * Returns the bytes sent (and *wb_run = 0); 0 for a would-block while the socket is full (*wb_run = 0); PLAT_E_IO for any
 * other negative code, an error bit, or the second would-block in a row while POLLOUT says writable (a full socket is not
 * writable, so two in a row mean a fault; the first is counted in *wb_run). */
#define NET_E_AGAIN (-11) /* -EAGAIN as minisoc converts it (EWOULDBLOCK is the same value) */
int session_send_judge(int32_t code, int writable, uint8_t *wb_run);

/* Send one frame (tagged when auth has finished and the type is not DATA). 0, or a negative PLAT_E_* / ProtoStatus. */
int session_send(Session *s, uint8_t type, uint16_t flags, const uint8_t *payload, size_t len);
/* ERR: u16 code, u32 detail. OK: payload as given. Same returns. */
int session_err(Session *s, unsigned code, uint32_t detail);
int session_ok(Session *s, const uint8_t *payload, size_t len);
/* S1-1 lever s1: a DATA frame (untagged, so no tail) whose payload is sent straight from the caller's buffer: the 16 byte
 * header from the stack, then the payload, as two sends. No copy into tx_buf. len <= 65536. Same returns as session_send. */
int session_send_data_direct(Session *s, const uint8_t *payload, size_t len);

/* The resumable bulk sender (S1-1; SELFTEST 8 and 9), built like pull_download: pump_tail calls this on the bulk session.
 * At most one capture or one 64 KB DATA frame per call, only when the socket is writable, the 60 s stall rule, the
 * low-water check between frames. 0 keep, 1 close. */
int bulk_send_pump(Session *s);
/* Apply lever s3 and s4 to this connection's socket (session_open does it for each new one; SELFTEST 7 for the open ones). */
void session_apply_sockopts(Session *s);
/* 1 while this session owns a bulk send under way (no idle close then). */
int bulk_send_owns(const Session *s);

#endif

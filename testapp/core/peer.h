/* Pure-C core of the test app's peer mode (MC-4, MULTI-CONSOLE.md 3.2 and 3.3): the run file, the tick decisions,
 * the message frames, the evidence lines with their caps, the round-trip figures and the app's own verdict.
 * No libctru; only <stdint.h>, <stddef.h>, <string.h>, so it builds on the host. */
#ifndef MCP_PEER_H
#define MCP_PEER_H

#include <stddef.h>
#include <stdint.h>

#define PEER_TICKS_PER_S 268111856ULL     /* the console's tick rate (STATUS carries the same counter) */
#define PEER_LATE_START_S 60u             /* a start later than start_tick + this is "start missed" */
#define PEER_RUN_MAX 4096u                /* the run file is read up to this many bytes; more is bad */
#define PEER_GID_MAX 32u                  /* characters, NUL excluded */
#define PEER_ADDR_MAX 16u                 /* "255.255.255.255" */
#define PEER_STEP_MAX 8u
#define PEER_PORT_DEFAULT 40500u
#define PEER_SCAN_S_DEFAULT 30u
#define PEER_SCAN_S_MAX 600u
#define PEER_RETRY_MS 2000u               /* scans and connects retry this often */
#define PEER_MSG_HDR 16u
#define PEER_MSG_MIN 16u
#define PEER_MSG_MAX 1024u                /* below UDS_DATAFRAME_MAXSIZE (0x5C6) */
#define PEER_ECHO_MAX 10000u
#define PEER_HOLD_MAX_S 3600u
#define PEER_JOINS_MAX 5u
#define PEER_EV_FILE_MAX (256u * 1024u)   /* the evidence file's cap, bytes */
#define PEER_EV_LINE_MAX 4096u            /* one line's cap, bytes, newline included */
#define PEER_EV_RESERVE 1024u             /* bytes kept free for the closing lines */

enum { PEER_ROLE_HOST = 1, PEER_ROLE_JOIN = 2 };
enum { PEER_TR_SOCK = 1, PEER_TR_UDS = 2 };
enum { PEER_STEP_ECHO = 1, PEER_STEP_HOLD = 2 };

typedef struct {
	uint8_t kind;      /* PEER_STEP_* */
	uint32_t a;        /* echo: message count; hold: seconds */
	uint32_t b;        /* echo: message size in bytes; hold: 0 */
} peer_step;

typedef struct {
	uint8_t role, transport;
	char gid[PEER_GID_MAX + 1];
	uint64_t fit_tick, start_tick, end_tick;
	char peer[PEER_ADDR_MAX + 1];   /* sockets, join only: the host's dotted address; never written back anywhere */
	uint16_t port;
	uint32_t scan_s;                /* scans and connects retry every 2 s up to this many seconds */
	uint32_t joins;                 /* host: how many joins to expect (1 to PEER_JOINS_MAX) */
	uint8_t n_steps;
	peer_step steps[PEER_STEP_MAX];
} peer_run;

/* The host never runs its script: it echoes until every join's BYE or end_tick. The parser still wants a non-empty
 * script for it. */
/* Parse the run file: one flat JSON object. Keys: role ("host"|"join"), transport ("sock"|"uds"), gid ([A-Za-z0-9_-],
 * 1 to 32), fit_tick, start_tick, end_tick (unsigned integers, fit <= start < end), script (array of "echo <count>
 * <size>" or "hold <seconds>"), and optional peer (join + sock: dotted IPv4), port, scan_s, joins. Unknown keys, a
 * repeated key, a missing required key, a value out of range, trailing text, or a file over PEER_RUN_MAX are refused.
 * Returns 0 and fills `out`, or -1 and writes a short reason (no run-file text in it) into `err`. */
int peer_run_parse(const char *buf, size_t len, peer_run *out, char *err, size_t errcap);

/* Dotted IPv4 to four bytes; 0 ok, -1 bad (strict: four decimal fields 0..255, no leading zeros, no spaces). */
int peer_parse_ipv4(const char *s, uint8_t out[4]);

/* ---- ticks (S7) ---- */
enum { PEER_T_WAIT = 0, PEER_T_GO = 1, PEER_T_REBOOTED = 2, PEER_T_MISSED = 3 };
/* now < fit_tick: the console rebooted after the fit (a reboot resets the tick near zero) -> REBOOTED. now >
 * start_tick + 60 s -> MISSED. now >= start_tick -> GO. Otherwise WAIT. */
int peer_tick_check(uint64_t now, const peer_run *r);
int peer_past_end(uint64_t now, const peer_run *r);       /* 1 when now >= end_tick */
uint32_t peer_ticks_to_ms(uint64_t ticks);                /* saturates at 0xFFFFFFFF */
/* Milliseconds a retry loop may still run: min(scan_s * 1000 since `since_tick`, until end_tick); 0 = stop. */
uint32_t peer_scan_left_ms(uint64_t now, uint64_t since_tick, const peer_run *r);

/* S2: a blocking UDS call (scan, connect, create) may start only with at least PEER_BLOCK_GUARD_S before end_tick. */
#define PEER_BLOCK_GUARD_S 10u
int peer_may_block(uint64_t now, const peer_run *r);
/* Milliseconds past end_tick (0 when now is before it); saturates. For the "closed" line. */
uint32_t peer_over_ms(uint64_t now, const peer_run *r);

/* ---- messages: 16-byte header (magic "MCPP", gid hash u32, seq u32, type u8, 0, length u16), then a fill the
 * receiver checks. All little-endian. ---- */
enum { PEER_MSG_DATA = 0, PEER_MSG_BYE = 1 };
enum { PEER_MC_OK = 0, PEER_MC_SHORT = -1, PEER_MC_MAGIC = -2, PEER_MC_GID = -3, PEER_MC_LEN = -4, PEER_MC_FILL = -5 };
uint32_t peer_gid_hash(const char *gid);   /* FNV-1a, 32 bit */
/* Build a message of `size` bytes (PEER_MSG_MIN..PEER_MSG_MAX) into buf (cap >= size); returns size or -1. */
int peer_msg_build(uint8_t *buf, size_t cap, uint32_t gid_hash, uint32_t seq, uint8_t type, size_t size);
/* Check a whole message; fills seq and type; returns PEER_MC_OK or a PEER_MC_* error. */
int peer_msg_check(const uint8_t *buf, size_t len, uint32_t gid_hash, uint32_t *seq, uint8_t *type);
/* Stream framing: how many bytes the first message needs. Returns the total length once the header is in
 * (have >= 16) and sane, 0 when more bytes are needed to know, -1 when the header is bad. */
int peer_msg_frame_len(const uint8_t *buf, size_t have);

/* ---- round trips and counters ---- */
typedef struct {
	uint32_t n, min_us, max_us;
	uint64_t sum_us;
} peer_rtt;
void peer_rtt_init(peer_rtt *r);
void peer_rtt_add(peer_rtt *r, uint32_t us);
uint32_t peer_rtt_avg(const peer_rtt *r);   /* 0 when empty */

typedef struct {
	uint32_t sent, recv, bad, lost, errors;
	uint32_t joins_seen, byes;   /* host */
	int connected;               /* join: 1 once connected; host: 1 once listening or the network is up */
	int script_done;             /* 1 once every step ran to its end */
	uint8_t steps_done;          /* join: steps that ran to their end (an echo step sent all its messages, a hold ran its seconds) */
	int init_failed;             /* 1 when udsInit failed: the release did not free the radio */
	int quit;                    /* 1 when the app was closed (HOME then close, or killed) before the run ended */
	peer_rtt rtt;
} peer_stats;
void peer_stats_init(peer_stats *s);

/* S5: the host takes one message from `src` (a UDS node id, or a socket's index; below 32). DATA counts in recv and
 * returns 1 (echo it back). BYE counts in byes once per src (`*byed` is the host's bitmask) and returns 0; a repeated
 * BYE changes nothing. Neither counts BYE in recv. */
int peer_host_take(peer_stats *s, uint32_t *byed, unsigned src, uint8_t type);

/* ---- the app's own verdict (the Mac decides the group's; this is one app's reading of its own run) ---- */
enum { PEER_V_PASS = 0, PEER_V_FAIL = 1, PEER_V_MISSED = 2, PEER_V_ENDED = 3 };
/* why: PEER_V_MISSED is the start check (tick below fit_tick, or later than start + 60 s, or a bad run file);
 * ENDED is end_tick reached with the script unfinished. Fills `reason` (short, fixed words). */
int peer_verdict(const peer_run *r, const peer_stats *s, int tick_state, int hit_end, const char **reason);
const char *peer_verdict_name(int v);   /* "PASS", "FAIL", "MISSED", "ENDED" */

/* ---- evidence lines (one JSON object per line) ---- */
typedef struct {
	char *buf;
	size_t cap, len;
	int err, first;
} peer_jw;
void peer_jw_begin(peer_jw *w, char *buf, size_t cap);
void peer_jw_str(peer_jw *w, const char *key, const char *val);   /* escapes " \ and control characters */
void peer_jw_u(peer_jw *w, const char *key, uint64_t val);
void peer_jw_hex(peer_jw *w, const char *key, uint32_t val);      /* "0x%08x" as a string, for result codes */
/* Close the object, add "\n"; returns the length, or -1 if anything overflowed (cap or PEER_EV_LINE_MAX). */
int peer_jw_end(peer_jw *w);

typedef struct {
	uint32_t total;      /* bytes admitted so far */
	uint32_t lines;
	uint32_t dropped;    /* lines refused (too long, or the file's cap) */
	int closed;          /* 1 after the final line */
} peer_ev;
void peer_ev_init(peer_ev *e);
/* Ask to write a line of `len` bytes (a return of -1 from peer_jw_end counts as refused: call peer_ev_refuse).
 * Ordinary lines stop PEER_EV_RESERVE bytes short of the cap; the final line may use the reserve. Returns 1 when the
 * line may be written, 0 when it is refused (and counted). Nothing is admitted after the final line. */
int peer_ev_admit(peer_ev *e, size_t len, int is_final);
void peer_ev_refuse(peer_ev *e);

/* Whole lines the peer mode writes; each returns the length or -1 (see peer_jw_end). `tick` is the console tick. */
int peer_fmt_start(char *buf, size_t cap, const peer_run *r, uint64_t tick, uint32_t gid_hash);
int peer_fmt_event(char *buf, size_t cap, const peer_run *r, uint64_t tick, const char *ev, uint32_t n);
/* Like peer_fmt_event, plus the call's elapsed milliseconds ("scan", "connected" lines; S2). */
int peer_fmt_timed(char *buf, size_t cap, const peer_run *r, uint64_t tick, const char *ev, uint32_t n, uint32_t ms);
/* After udsExit / socExit returned: `what` names the call, over_ms is peer_over_ms at that moment (S2). */
int peer_fmt_closed(char *buf, size_t cap, const peer_run *r, uint64_t tick, const char *what, uint32_t over_ms);
int peer_fmt_err(char *buf, size_t cap, const peer_run *r, uint64_t tick, const char *what, uint32_t rc);
int peer_fmt_summary(char *buf, size_t cap, const peer_run *r, uint64_t tick, const peer_stats *s, const peer_ev *e);
/* The last line: the app's own verdict. */
int peer_fmt_verdict(char *buf, size_t cap, const peer_run *r, uint64_t tick, int verdict, const char *reason);
/* A run file that did not parse: no gid is known; role/transport are absent. */
int peer_fmt_badrun(char *buf, size_t cap, uint64_t tick, const char *reason);

#endif

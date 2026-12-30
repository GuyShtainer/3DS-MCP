/* SPDX-License-Identifier: GPL-3.0-or-later
 * Host implementation of the M1s-1 half of src/core/plat.h (screens, memory, time, random, sockets, key) and the
 * test-side controls of it. Host files only: BSD sockets, or Winsock2 under _WIN32, behind the small shim below.
 * The file calls of plat.h are plat_mem.c's business; this file does not define them.
 *
 * Connections: ids below PX_LOOP_BASE are TCP sockets set with px_conn_set; ids from PX_LOOP_BASE are in-memory
 * loopbacks the unit tests feed and drain by hand (px_loop_*), so a session can be driven frame by frame.
 * The synthetic framebuffers live in a 6 MiB VRAM image at SHOT_VRAM_PA; plat_scr_copy of any other address fails.
 */
#ifndef MCP_HOST_PLAT_POSIX_H
#define MCP_HOST_PLAT_POSIX_H

#include <stddef.h>
#include <stdint.h>

#include "../src/core/plat.h"

/* ---- the socket shim ---- */
typedef long long PxSock; /* -1 = none */
#define PX_NOSOCK (-1LL)
int px_net_startup(void); /* 0 or -1; call once before any socket (WSAStartup on Windows, SIGPIPE ignored on POSIX) */
PxSock px_listen(unsigned port, unsigned *actual_port); /* 127.0.0.1 only; port 0 picks one */
PxSock px_accept(PxSock listener, uint32_t timeout_ms);  /* PX_NOSOCK on timeout or error */
PxSock px_connect(unsigned port);                       /* 127.0.0.1 */
void px_close(PxSock s);
int px_wait_readable(PxSock s, uint32_t timeout_ms);    /* 1 readable (or closed), 0 timeout, -1 error */
long px_sock_send(PxSock s, const void *buf, size_t len); /* all of len, blocking; len or -1 */
long px_sock_recv(PxSock s, void *buf, size_t cap);       /* blocking: bytes, 0 closed, -1 error */

#define PX_CONNS 4
#define PX_LOOP_BASE 100
#define PX_LOOPS 4
void px_conn_set(int conn, PxSock s);
void px_loop_feed(int conn, const void *p, size_t n); /* bytes "from the Mac" */
size_t px_loop_take(int conn, void *buf, size_t cap); /* bytes the console sent so far; removes them */
size_t px_loop_pending(int conn);
void px_loop_reset(int conn);                          /* a fresh loopback for a new connection (the old one must be unused) */
void px_loop_close(int conn);                         /* the peer closed: recv says CLOSED after the bytes */

/* ---- the fake console's world ---- */
typedef void (*PxCopyHook)(unsigned long copy_index); /* called after each plat_scr_copy; may change px.regs */

#ifdef MCP_LAUNCH
/* LF-1: the fake application launcher (plat.h plat_app_*). The defaults after px_fake_reset: ns:s usable, the debugger on, a launch
 * works and the application appears and attaches (without MCP_APP_CLOSE a close is refused by the core, never reaching the platform; with it, plat_app_close is served). The knobs set what goes wrong; the counters let a test prove that a
 * failure path disarmed. No real waiting: with px.manual_time the wait moves the fake clock by what it would have waited. */
typedef struct {
    int unavailable;       /* plat_app_available = 0 (ns:s cannot be opened at link start) */
    int dbg_off;           /* the debugger is off: plat_app_arm = PLAT_E_APP_NODBG, plat_app_debugger_on = 0 */
    int arm_err;           /* plat_app_arm returns this (a PLAT_E_APP_*), nothing armed */
    int32_t ns_err;        /* plat_app_launch_ns fails with this NS result (a raw result code) */
    int ns_busy;           /* plat_app_launch_ns and plat_app_close: the ns:s port is full (PLAT_E_BUSY) */
    int no_launch;         /* the launch never happens: the wait times out */
    int disarm_timeout;    /* LF-6b: plat_app_disarm answers PLAT_E_BUSY and leaves the arm */
    int uncaught;          /* the title runs but never attaches to the context (catch: PLAT_APP_UNCAUGHT) */
    uint64_t other_title;  /* another title launches instead of the asked-for one (and attaches, when armed) */
    /* The three knobs and the counter of plat_app_close (MCP_APP_CLOSE; present in every host build so the struct is one size) */
    int close_stuck;       /* plat_app_close: the title is not gone at the end of the poll (PLAT_E_IO) */
    int32_t close_ns_err;  /* plat_app_close: the APT close order was refused with this (no kill) */
    int home_route;        /* 1 = a HOME press was played, HOME is in front: the APT order is accepted. 0 (default) = the app is in front: the order is refused NS 0xC8A0CFF0 */
    int taken;             /* a client took the caught context (plat_app_taken) */
    uint32_t pid;          /* the process id the launch gets (default 0x42 when 0) */
    int armed;             /* state: a context is armed, not yet attached */
    int caught;            /* state: a process is attached and stopped */
    uint64_t caught_title;
    unsigned arm_calls, launch_calls, wait_calls, release_calls, disarm_calls, close_calls;
    uint64_t launch_tid;   /* what the last plat_app_launch_ns / plat_app_close was asked for */
    uint8_t launch_media;
    uint32_t launch_flags;
    unsigned wait_catch;   /* the last wait's catch argument */
    uint32_t wait_ms;      /* the last wait's wait_ms */
    unsigned late_calls;   /* plat_app_late calls (LF-2B F5) */
    /* mode 2 (front): HOME's note and the NS restart */
    int note_store_err;    /* plat_app_note_store answers PLAT_E_IO, nothing stored */
    int note_store_err_after; /* the same, only after this many stores worked (0 = the knob above alone) */
    int note_load_err;     /* plat_app_note_load answers PLAT_E_IO */
    int note_bad;          /* the note reads back with one bit changed */
    int restart_fail;      /* plat_app_restart returns PLAT_E_IO: the console is still up */
    uint8_t note[0x40];    /* what is stored now */
    uint8_t note_sent[0x40]; /* the last note stored that was not all zeros */
    unsigned note_stores, note_loads, restart_calls;
    uint64_t front_title;  /* set by a restart that worked: the title of the note, 0 for none */
} PxApp;
#endif

#ifdef MCP_RADIO
/* WO-1: the fake radio (plat.h plat_radio_*). One struct so px_fake_reset clears it with the rest; default after reset: the
 * byte reads on, the service is usable, the off lands at the call (land_mode 0, land_passes 0), the on call works, no forced
 * connection, nothing on by hand. The tick machine is WIRELESS-OFF.md 26.2.1 step 4, in fake time (plat_now_ms). */
enum { PX_LAND_PASSES = 0, PX_LAND_AT_MENU_CLOSE = 1, PX_LAND_NEVER = 2, PX_LAND_MS = 3 };
typedef struct {
    int not_usable;          /* 1: plat_radio_state.usable = 0 (nwm::EXT unusable) */
    uint8_t byte;            /* the wireless byte (the wireless-enabled byte stand-in): 1 on, 0 off */
    int land_mode;           /* PX_LAND_*: when the off call's effect shows in the byte */
    uint32_t land_ms;        /* PX_LAND_MS: the byte reads off from the first tick this many ms after the call */
    uint32_t land_passes;    /* PX_LAND_PASSES: the byte reads off from the tick that is this many passes after the call (0 = at the call) */
    unsigned on_fail_calls;  /* the next N on calls leave the byte off (ON_RETRY); 0xFFFFFFFF forever */
    uint32_t assoc_ms;       /* how long ASSOC lasts in fake time */
    int svc_on[2];           /* input, debugger running (the two upstream globals plat_radio_hand_on reads) */
    int forced;              /* a forced wireless connection is set */
    int note_fail;           /* plat_radio_note_write returns this PLAT_E_* (0 = works) */
    int fail_disarm;         /* 3a: a service the link armed stays on */
    int park_timeout;        /* 3b: the network does not park in 3 s */
    int net_held;            /* 3c: minisoc still held after the park */
    int hold_verdict;        /* L4: the plat never gives a verdict: the tick does not move the machine (phase and done stay as they are) */
    int selftest4;           /* a debug SELFTEST 4 holds the radio: phase SELFTEST4 while idle */
    uint8_t note[RADIO_NOTE_LEN];
    int note_present;
    /* the machine */
    uint8_t phase, end, pend_end, done, seen_off, page_req, late_logged, on_failed_logged, boot_line, ncr_set;
    uint8_t boot, stage, boot_watch_end; /* BOOT_ON (C12, C24, S1): a boot that found the note; boot_watch_end counts the watch's ends */
    uint32_t t_watch;
    uint32_t done_detail, count, passes_since_call;
    uint64_t deadline_ms;    /* u64, as the glue's deadlines are */
    uint32_t call_ms, off_seen_ms, confirm_ms, last_tick_ms, window_ms, phase_ms, retry_ms, off_ms_last;
    int off_ms_set;
    /* counters the tests read */
    unsigned long off_calls, on_calls, late_off_calls, resume_calls, tick_calls, note_writes, note_deletes;
    uint32_t last_seconds;
} PxRadio;
#endif

typedef struct {
    PlatFbRegs regs[3];
    uint8_t *vram; /* SHOT_VRAM_SIZE bytes at SHOT_VRAM_PA */
    uint64_t free_bytes[3];
    unsigned long region_reads[3]; /* plat_region_free calls per region */
    int menu_open;
    int arena_fail; /* the next this-many plat_arena_take calls return NULL */
    int arena_live;
    size_t job_cap; /* 0 = 512 KiB: the size the stub's take hands out (fakeconsole --fs-arena) */
    int job_live;  /* S2: per-job file arenas taken and not yet given (the stub below; plat_am.c counts its own in am.arena_live) */
    unsigned long arena_takes;
    size_t arena_last;
    unsigned long flush_calls;
    unsigned long copy_calls;
    unsigned long bytes_copied;
    PxCopyHook hook;
    int manual_time; /* 1: plat_now_ms returns now_ms and plat_sleep_ms advances it */
    uint32_t now_ms;
    uint32_t skew_ms; /* added to plat_now_ms in manual time: one core's clock ahead of another's (stream F1 tests) */
    uint64_t ticks;
    uint8_t key[32];
    int have_key;
    int key_io_error;
    uint8_t rnd_queue[64]; /* served first by plat_random */
    size_t rnd_len;
    size_t rnd_pos;
    uint64_t rnd_state;
    uint8_t rnd_source;
    /* M1b-1 */
    int key_write_fail;          /* plat_key_write returns PLAT_E_IO */
    unsigned long key_writes;
    uint32_t peer_addr[PX_CONNS + PX_LOOPS]; /* plat_net_peer: loop i is index PX_CONNS + i; 0 means 127.0.0.1 */
    int peer_fail;
    uint32_t quiet_ms;           /* last plat_quiet argument */
    unsigned long quiet_calls;
    uint32_t keep_min;
    unsigned long keep_calls;
    uint32_t release_min;
    unsigned long release_calls;
    int net_room_on;             /* M8b: 1 = a loopback send takes at most net_room bytes in all (a peer that stopped reading) */
    size_t net_room;
    int net_room_conn;           /* the cap applies to this connection only (-1 = every connection) */
    int arm_enabled;             /* 0: plat_arm / plat_disarm return PLAT_E_NOSYS */
    PlatArmResult arm_result;    /* what an enabled plat_arm / plat_disarm fills */
    unsigned arm_bits;           /* last arm / disarm arguments */
    uint32_t arm_peer;
    unsigned long arm_calls;
    unsigned long disarm_calls;
    /* M5-1: the model of the two services. 0 (the default of every older test): plat_arm / plat_disarm return arm_result as
     * they always did, and plat_arm_state reports arm_cur. 1: the answers follow arm_cur (each 0 off, 1 on by hand, 2 on by
     * the link), unless arm_force (--arm-state) is set, which keeps the arm_result answer (the model still moves). */
    int arm_model;
    int arm_force;
    uint8_t arm_cur[2];          /* index 0 input, 1 debugger */
    int arm_byte_set[2];         /* STATUS byte 110 / 111 always reads arm_byte_val (--arm-byte-input, --arm-byte-debugger) */
    uint8_t arm_byte_val[2];
    /* M1b-2 */
    uint64_t running_title;      /* plat_running_title: 0 = HOME */
    int running_title_fail;
    /* CLOCK_SET: the user time is the base clock (now_ms under manual_time, else the Mac's) plus clock_off_ms */
    int64_t clock_off_ms;
    uint64_t clock_rtc_off_ms; /* the raw clock is the base plus this */
    int clock_set_fail;
    unsigned long clock_set_calls;
    int clock_set_half;                  /* the set moves the clock, then returns PLAT_E_IO: user time set, system time not */
    uint64_t title_starts_at_clock_get;  /* not 0: an application runs from the next plat_clock_get on */
    int stop_fail;               /* plat_stop_link returns PLAT_E_IO */
    unsigned long stop_calls;
    int reboot_fail;             /* plat_reboot returns PLAT_E_IO */
    unsigned long reboot_calls;
    int reboot_pending;          /* set by plat_reboot; the fake console acts on it */
    int reboot_off;              /* plat_reboot's last `off`: switch off, not restart */
    void (*reboot_hook)(void);   /* a test's look at the world at the moment of the reset call */
    unsigned long order_disarm;  /* order_clock when plat_disarm / plat_stop_link / plat_reboot last ran */
    unsigned long order_stop;
    unsigned long order_reboot;
    unsigned long order_clock;
    /* S1-1: the send model of the glue (plat_net_send runs session_send_judge as the glue does), the socket options, the
     * arena ledger with the total-held cap */
    int wb_as_minus1;            /* a full socket's raw send gives -1 (minisoc), mapped to NET_E_AGAIN by the post-poll */
    int poll_err;                /* every poll sets the error bit: -1 */
    int force_writable;          /* every poll says writable, even with no room */
    int32_t send_fail_code;      /* when not 0, the raw send returns this code (NET_E_AGAIN, another negative) */
    unsigned long pre_polls;     /* polls before a send (levers s2 off) */
    unsigned long post_polls;    /* polls after a would-block (s2 on) */
    unsigned long send_calls;
    unsigned long fault_calls;   /* send passes made while an injected fault (send_fail_code, poll_err) was armed */
    uint8_t wb_run[PX_CONNS + PX_LOOPS];
    uint32_t send_rate_bps;      /* manual time: each send of n bytes advances now_ms by n * 1000 / rate */
    uint64_t send_rate_acc;
    void (*send_hook)(int conn, size_t n); /* after each send that moved bytes */
    void (*region_hook)(void);             /* runs inside plat_region_free: what another thread does meanwhile */
    unsigned long setopt_calls[2];  /* 0 TCP_NODELAY, 1 SO_SNDBUF */
    int setopt_last[2];
    int setopt_conn[2];
    int32_t setopt_code;         /* what the real call would answer (0 = ok) */
    int setopt_fail;             /* plat_net_setopt returns PLAT_E_IO */
    size_t cap_bytes;            /* total-held cap in bytes (0 = none beyond the floor); counted in 4096 byte pages */
    size_t held_other;           /* bytes held on purpose (px_hold), in the ledger total */
    struct { void *p; size_t bytes; } ledger[8];
    int burst_held;
    void *burst_p;
    unsigned long arena_refused; /* takes the ledger refused */
#ifdef MCP_RADIO
    PxRadio radio;
#endif
#ifdef MCP_LAUNCH
    PxApp app;
#endif
} PxFake;

extern PxFake px;
#ifdef MCP_RADIO
/* The user turns wireless on (the byte reads on): a hand-on, or the system doing it. */
void px_radio_hand_on(void);
/* A boot that found the radio note: byte 130 = 5 and the page's boot line (the glue's boot check is WO-2's). */
void px_radio_boot_with_note(void);
/* A fake reboot: the radio state starts over (counters and bytes 130 to 132 are this boot's), the knobs and nothing else stay. */
void px_radio_reboot(void);
/* The glue's boot check (McpPlat_RadioBoot, in fake time): the note in px.radio.note, a boot count `boot`; sets ncr_set as the first
 * reasons McpNet_Start gets, and the BOOT_ON machine when the note is from an earlier boot. Returns ncr_set. */
unsigned px_radio_boot_start(uint32_t boot);
/* start_link running again (the page's stop and start, the low-memory start): the link starts parked when the phase is not IDLE. */
void px_radio_link_restart(void);
#endif

void px_fake_reset(void);                 /* frees and re-creates everything; default screens (565, 400/320 lines) */
void px_random_seed(uint64_t seed);
/* S1-1 arena ledger: bytes held by arenas (page-rounded) plus px_hold. 0 when the cap is off. */
size_t px_ledger_total(void);
uint32_t px_held_total(void);     /* the same, as the core's held_total hook */
int px_hold(size_t bytes);        /* hold bytes on purpose (a probe hold); 0, or -1 when the cap refuses */
void px_unhold(void);
uint8_t *px_burst_take(size_t bytes); /* CmdCtx.burst_take: NULL while any arena is held or a burst is */
void px_burst_give(uint8_t *p);
void px_random_queue(const uint8_t *p, size_t n);
/* The colour of the synthetic picture at stored column col, row row of screen: deterministic. */
void px_pattern(unsigned screen, unsigned col, unsigned row, uint8_t *r, uint8_t *g, uint8_t *b, uint8_t *a);
/* Paint screen's active buffer (named by px.regs[screen]) in VRAM with the pattern, pad bytes 0xEE. 0, or -1 when the
 * buffer is not inside the VRAM image. */
int px_fake_paint(unsigned screen);

#endif

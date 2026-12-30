/* SPDX-License-Identifier: GPL-3.0-or-later
 * FROZEN 2026-11-18 at the end of slice M1b-2: later slices add nothing here without the main loop's word (a change
 * is a change to the console glue as well). M1b-2 added the last block, "reboot and the running title". The fix round
 * after the as-built review added plat_lock / plat_unlock (B1) and the S2 / S3 contract text.
 *
 * The platform seam of the pure-C core: file calls (M1a-2) and, from M1s-1, screens, memory, time, random, sockets and
 * the key. The console implements these in mcp_plat.c over FSUSER/FSFILE; the host tests implement them in
 * host/plat_mem.c (an in-memory file system). Nothing in src/core may call the OS except through here.
 *
 * Contract for every implementer:
 *  - paths are absolute SD paths ("/3ds-mcp/link/journal.log"), NUL-terminated, at most PLAT_PATH_MAX bytes;
 *  - every call returns PLAT_OK (0) or a negative PLAT_E_* code; no call blocks forever;
 *  - plat_fs_rename NEVER replaces an existing target (it returns PLAT_E_EXIST). The core never relies on a rename
 *    onto an existing name (PLAN 6.2a): it deletes first;
 *  - data written is durable only after plat_fs_flush or plat_fs_close of that handle;
 *  - the lock (plat_lock) is never held across another plat_* call except plat_now_ms.
 */
#ifndef MCP_PLAT_H
#define MCP_PLAT_H

#include "radio.h"
#include <stddef.h>
#include <stdint.h>

#define PLAT_PATH_MAX 255u /* bytes of a path, without the NUL (PLAN 6.3 path form) */
#define PLAT_NAME_MAX 255u /* bytes of one directory entry name */

#define PLAT_OK 0
#define PLAT_E_IO (-1)       /* any other failure of the card or the file system */
#define PLAT_E_NOENT (-2)    /* path (or its parent folder) does not exist */
#define PLAT_E_EXIST (-3)    /* target exists */
#define PLAT_E_INVAL (-4)    /* bad argument, bad handle, or a path longer than PLAT_PATH_MAX */
#define PLAT_E_NOSPC (-5)    /* the card is full */
#define PLAT_E_NOTEMPTY (-6) /* delete of a folder that has entries */
#define PLAT_E_ISDIR (-7)    /* a file call on a folder */
#define PLAT_E_CLOSED (-8)   /* the peer closed the connection (plat_net_recv, after the last byte was delivered) */
#define PLAT_E_NOSYS (-9)    /* this build has no such service (plat_arm in a build before M5): the core answers UNSUPPORTED */
#define PLAT_E_BUSY (-10)    /* M7-1: a service could not be opened without waiting (plat_am_open) */

/* ---- the one process-wide lock (B1) ------------------------------------------------------------------------------
 * mcp_net (session_pump) and mcp_work (cmd_worker_step) share the pending list, the op ring, the job and the link
 * timers; this is the lock between them. A LightLock on the console, a pthread mutex or a counter on the host. It is NOT
 * recursive. Contract: it is never held across another plat_* call except plat_now_ms, so a thread never waits on the SD
 * or a socket while it holds it. The core holds it for a few memory reads or writes at a time. */
void plat_lock(void);
void plat_unlock(void);

typedef int32_t PlatFile; /* a handle; valid values are >= 0 */

#define PLAT_O_READ 1u   /* read only, the file must exist */
#define PLAT_O_RDWR 2u   /* read and write, the file must exist */
#define PLAT_O_CREATE 4u /* with PLAT_O_RDWR: create when missing (never truncates) */

typedef struct {
    int is_dir;      /* 1 for a folder */
    uint64_t size;   /* bytes, 0 for a folder */
    uint64_t mtime;  /* modified time, Unix seconds UTC (FS_STAT and FS_LIST carry it). On the 3DS this is
                      * FSUSER_ControlArchive(ARCHIVE_ACTION_GET_TIMESTAMP) per file; 0 when unknown */
} PlatStat;

typedef struct {
    char name[PLAT_NAME_MAX + 1u];
    int is_dir;
    uint64_t size;
    uint64_t mtime; /* as PlatStat.mtime */
} PlatDirEnt;

int plat_fs_open(const char *path, unsigned flags, PlatFile *out);
/* Reads up to len bytes at offset off; *got = bytes read (0 at or past the end). */
int plat_fs_read(PlatFile f, uint64_t off, void *buf, size_t len, size_t *got);
/* Writes all len bytes at offset off (extends the file); a short write is an error. */
int plat_fs_write(PlatFile f, uint64_t off, const void *buf, size_t len);
int plat_fs_flush(PlatFile f);
int plat_fs_set_size(PlatFile f, uint64_t size);
/* Flushes, then releases the handle. The handle is dead afterwards even when an error is returned. */
int plat_fs_close(PlatFile f);
/* Deletes a file or an empty folder: the port must handle BOTH (FSUSER has separate calls for each; try the file
 * call, and on a folder answer use the folder call). A folder with entries returns PLAT_E_NOTEMPTY. */
int plat_fs_delete(const char *path);
/* Renames a file or a folder: the port must handle BOTH (separate FSUSER calls). Never replaces (PLAT_E_EXIST). */
int plat_fs_rename(const char *from, const char *to);
int plat_fs_stat(const char *path, PlatStat *out);
int plat_fs_mkdir(const char *path); /* PLAT_E_EXIST when it exists; the parent must exist */
/* Entry number index of folder dir (0-based, in the card's own order). Returns 1 with *out filled, 0 when index is
 * past the last entry, or a negative error. SLOW on the 3DS: reaching entry n by index reads the n entries before it
 * (O(n^2) over a whole listing), so the port should keep an open directory handle for sequential indexes and reopen
 * only when index goes backwards or the folder changes. A caller lists in order and paginates. */
int plat_fs_list(const char *dir, uint32_t index, PlatDirEnt *out);
/* FS_FREE: free bytes and total bytes of the card (either pointer may not be NULL). */
int plat_fs_free_space(uint64_t *free_bytes, uint64_t *total_bytes);

/* ---- M1s-1: screens ------------------------------------------------------------------------------------------- */

/* One register set of one screen (PLAN 5.1): select, address 1, address 2, format, stride, as the GPU registers hold
 * them (physical addresses). screen 0 = top left, 1 = bottom, 2 = top right (its addresses are the right-eye pair;
 * select, format and stride are the top screen's registers). */
typedef struct {
    uint32_t sel;
    uint32_t addr1;
    uint32_t addr2;
    uint32_t fmt;
    uint32_t stride;
} PlatFbRegs;

/* Read the register set of screen (0, 1 or 2). PLAT_OK or PLAT_E_INVAL / PLAT_E_IO. */
int plat_scr_regs(unsigned screen, PlatFbRegs *out);
/* Write back and drop the data cache over [paddr, paddr + len) so the next copy reads fresh bytes (PLAN 5.1). The core
 * calls it before each strip copy and has checked the range first. */
int plat_scr_flush(uint32_t paddr, size_t len);
/* Copy len bytes (at most 16 KB per call) from physical address paddr into dst. */
int plat_scr_copy(uint32_t paddr, void *dst, size_t len);
/* 1 while the Rosalina menu is open (no new arena then, PLAN 2.4). */
int plat_menu_is_open(void);

/* ---- M1s-1: memory --------------------------------------------------------------------------------------------- */

#define PLAT_REGION_SYSTEM 0u
#define PLAT_REGION_BASE 1u
#define PLAT_REGION_APPLICATION 2u

/* Free bytes of a memory region. */
int plat_region_free(unsigned region, uint64_t *bytes);
/* The shot arena (PLAN 2.4): exactly bytes, or NULL when refused. The core has already tested the floor. One at a time. */
void *plat_arena_take(size_t bytes);
void plat_arena_give(void *p);

/* ---- M1s-1: time and random ------------------------------------------------------------------------------------ */

uint32_t plat_now_ms(void);          /* monotonic milliseconds; wraps at 2^32 (compare by subtracting) */
uint64_t plat_ticks(void);           /* the console's tick counter */
uint32_t plat_clock_secs2000(void);  /* seconds since 2000-01-01, the console clock */
/* CLOCK_SET. *user_ms: the time HOME shows, *rtc_ms: the raw hardware clock (0 when it cannot be read), both ms since 2000.
 * set changes the user time (the offset from the hardware clock) as the Rosalina menu's NTP item does. PLAT_OK or PLAT_E_IO. */
int plat_clock_get(uint64_t *user_ms, uint64_t *rtc_ms);
int plat_clock_set(uint64_t user_ms);
void plat_sleep_ms(uint32_t ms);
/* n random bytes. PLAT_OK or PLAT_E_IO. */
int plat_random(void *buf, size_t n);
uint8_t plat_random_source(void);    /* 0 = the console's PS service, 1 = the fallback of PLAN 9.1 */

/* ---- M1s-1: sockets and the key ------------------------------------------------------------------------------- */

/* Non-blocking, one call per connection id. send: *sent bytes were taken (0 when the socket is full). recv: *got bytes
 * were read (0 when none are waiting); PLAT_E_CLOSED once the peer has closed and everything was delivered. */
int plat_net_send(int conn, const void *buf, size_t len, size_t *sent);
int plat_net_recv(int conn, void *buf, size_t cap, size_t *got);
/* 1 when a send on this connection would take bytes now (the peer reads), 0 when it is full or the id is bad. Never blocks. */
int plat_net_writable(int conn);
/* The 32-byte key K (/luma/mcp/key.bin). PLAT_OK, PLAT_E_NOENT when there is none (not paired), PLAT_E_IO for a file
 * that cannot be read or is not exactly 32 bytes. It returns the RAM copy the glue loaded before mcp_net exists and
 * never touches the SD (PLAN 2.3: mcp_net never waits on the card). */
int plat_key_read(uint8_t key[32]);
/* S1-1 (G1 rev3 2026-11-19, the one addition after the freeze; the main loop's word at merge): set one socket option on
 * connection conn. level, name and val are the soc's own numbers (shot_timing.h NET_LVL_* / NET_OPT_*), passed straight to
 * minisoc's socSetsockoptCode. PLAT_OK, or PLAT_E_IO; *code is the real result either way (0, the converted soc error,
 * or the IPC failure), for the timing record. The core calls it for lever s3 (TCP_NODELAY) and s4 (SO_SNDBUF). */
int plat_net_setopt(int conn, int level, int name, const void *val, size_t len, int32_t *code);

/* ---- M1b-1: pairing, quiet, keep-awake, release, arm ----------------------------------------------------------- */

/* Store the 32-byte key K (/luma/mcp/key.bin), replacing any older one; durable when it returns PLAT_OK. Called only by
 * a pairing by code whose tag verified. PLAT_E_IO on failure (nothing is then stored). This is the one documented SD
 * call on mcp_net (PLAN 2.3 table note): a person stands at the console, it happens once per pairing, a stall shows on
 * the console's page. The glue updates the RAM copy plat_key_read returns only after the SD write is durable. */
int plat_key_write(const uint8_t key[32]);
/* The IPv4 address (host byte order) of the peer of connection conn. The control connection's address is the "paired
 * Mac's address" the ARM filters use (PROTOCOL.md 3.3). */
int plat_net_peer(int conn, uint32_t *addr);
/* QUIET: ms = 0 ends it; else the stream stops and bulk jobs pause until the time is up. The core keeps the deadline
 * too; the glue acts on it. */
int plat_quiet(uint32_t ms);
/* KEEP_AWAKE: minutes (1 to 30), 0 ends it. */
int plat_keep_awake(uint32_t minutes);
/* NET_RELEASE: minutes (1 to 60). The glue closes every connection, calls miniSocExit and starts the link again when the
 * time is up. The core has sent OK and disarmed (plat_disarm) before this call. */
int plat_net_release(uint32_t minutes);

#define PLAT_ARM_INPUT 1u
#define PLAT_ARM_DEBUGGER 2u
/* Per service (index 0 input, 1 debugger): state 0 = not asked, 1 = started (ARM) or stopped (DISARM), 2 = already on
 * (ARM) or not ours (DISARM), 3 = failed with code[i] (a libctru result code or a PLAT_E_*). */
typedef struct {
    uint8_t state[2];
    int32_t code[2];
} PlatArmResult;
/* 1 when this build can arm at all (M5 and later). 0: ARM and DISARM answer ERR UNSUPPORTED whatever their payload. */
int plat_has_arm(void);
/* ARM with the peer filter set to peer_addr before the threads start (PLAN 4.3). PLAT_E_NOSYS when this build has no
 * arming; else PLAT_OK with *out filled (a service's own failure is in *out, not in the return value). */
int plat_arm(unsigned bits, uint32_t peer_addr, PlatArmResult *out);
/* DISARM: only services the link started; same shape. */
int plat_disarm(unsigned bits, PlatArmResult *out);
/* M5-1 (STATUS bytes 110 and 111): who runs each service now, read from the services themselves at every call, never
 * from a flag of ours. st[0] input, st[1] debugger; each 0 off, 1 on by hand, 2 on by the link. Never blocks (mcp_net calls
 * it from the STATUS handler). PLAT_E_NOSYS in a build without arming: the core then sends 0xFF in both bytes. */
int plat_arm_state(uint8_t st[2]);

/* ---- M1b-2: reboot and the running title ------------------------------------------------------------------------- */

/* The title id of the application that is running (0 while HOME or nothing runs). PLAT_OK, or a negative code when it
 * cannot be read (the core then refuses REBOOT, it never guesses). */
int plat_running_title(uint64_t *tid);
/* The stop path of PLAN 4.4 for a REBOOT: stop the stream, end the bulk job, close every socket, miniSocExit. Called
 * after the core has sent OK and disarmed. PLAT_OK, or a negative code (the core then cancels the reboot). When it
 * fails half-way the glue brings back whatever it stopped, exactly as for SLA_START_LINK: the link is never left stopped. */
int plat_stop_link(void);
/* APT_HardwareResetAsync (PLAN 4.8), or with off != 0 the menu's "Power off" (notification 0x203). Called last, after the
 * journal's `done` line. Returns only when it failed; when it returns, the glue starts the link again exactly as for
 * SLA_START_LINK (the stop path already closed it). */
int plat_reboot(int off);

/* ---- M7-1: titles (AM) -------------------------------------------------------------------------------------------
 * The title part of the seam (the main loop's word, brief M7-1). Only the worker (mcp_work) calls any of it, never mcp_net.
 * Return convention of every plat_am_* call: 0 (PLAT_OK) = done, positive = the call's own documented answer, and a
 * negative value is either a PLAT_E_* code (small) or a raw AM result code (libctru Result, always below -0x10000000).
 * The core tells them apart with plat_am_is_invalid_state, never by the number. One AM session at a time: plat_am_open,
 * the calls, plat_am_close. Every handle is closed by plat_am_close at the latest. */
#define PLAT_AM_PRODUCT_LEN 16u
typedef struct {
    uint64_t id;
    uint64_t size;
    uint16_t version;
    char product[PLAT_AM_PRODUCT_LEN]; /* NUL padded, not necessarily terminated */
} PlatTitle;

/* Opens am:net without waiting (PLAT_E_BUSY or the service's code when it cannot). */
int plat_am_open(void);
void plat_am_close(void);
/* 1 when code is an AM answer of result summary 5 (InvalidState): ((code >> 21) & 0x3F) == 5, as 0xD8A08004 and 0xD8A08009. */
int plat_am_is_invalid_state(int32_t code);
/* *avail = 1 when the SD title database exists (AM_QueryAvailableExternalTitleDatabase). */
int plat_am_db_available(int *avail);
/* SD titles in AM's order: skip the first `start`, fill at most `max` entries, *got = entries filled, *more = 1 when
 * entries are left. A title whose info cannot be read is kept with its id and zeroed version, size and product code. */
int plat_am_title_list(uint32_t start, uint32_t max, PlatTitle *out, uint32_t *got, int *more);
/* One SD title: 0 installed (*version, *size filled), 1 not installed, negative = a failure that is not "not found". */
int plat_am_title_info(uint64_t tid, uint16_t *version, uint64_t *size);
/* Tickets, paged: the ids from index `skip`, at most cap; *got = count read (0 at the end). */
int plat_am_ticket_list(uint32_t skip, uint64_t *ids, uint32_t cap, uint32_t *got);
/* SD pending installs (AM_GetPendingTitleList), at most cap. */
int plat_am_pending_list(uint64_t *ids, uint32_t cap, uint32_t *got);
/* The CIA install: start (AM_StartCiaInstall, SD), write at the end of what was written, finish or cancel. At most one is
 * open. write: *written = bytes the call reported written. finish and cancel end the install handle in every case. */
int plat_am_start(void);
int plat_am_write(const void *buf, size_t len, size_t *written);
int plat_am_finish(void);
int plat_am_cancel(void);
int plat_am_delete_title(uint64_t tid);   /* AM_DeleteUserTitle (SD), never AM_DeleteTitle */
int plat_am_delete_ticket(uint64_t tid);  /* AM_DeleteTicket */
int plat_am_delete_pending(uint64_t tid); /* AM_DeletePendingTitle (SD) of this one title, never the delete-all call */
/* The job arena (PLAN 2.4, 4.4): a take of the 512 KB job buffer, NULL when refused; *cap = its size. The caller has set
 * link.bulk_running (alone: the job arena is held by it, job.active is not used) in one plat_lock section BEFORE it asks. plat_job_arena_give returns it. */
uint8_t *plat_job_arena_take(size_t *cap);
void plat_job_arena_give(uint8_t *p);


/* ---- WO-1: wireless off on request (radio.h; WIRELESS-OFF.md 26.2). The state machine of 26.2.1 step 4 is the plat's (the glue's
 * tick, the host's fake); the core decides what to accept, writes the note, calls plat_radio_off and journals the end. ---- */
#ifdef MCP_RADIO
/* What the radio is doing and how the last off ended. Filled by plat_radio_state; reads never block. */
typedef struct {
    uint8_t usable;      /* 0 when the service is unusable (nwm::EXT): the capability bit is then clear and bytes 130..135 read 0xFF */
    uint8_t phase;       /* RADIO_PH_* */
    uint8_t end;         /* STATUS byte 130 as the plat knows it (0 none ... 8); the core adds 9 itself */
    uint8_t done;        /* RADIO_DONE_*: the verdict of the latest off call for the journal: ok = the byte first read off */
    uint8_t settle;      /* 1 in ASSOC and SETTLE (the radio is on, the link is not back yet) */
    uint8_t boot_line;   /* 1 from a boot that found the note until the link is ready (the page's boot line) */
    uint32_t done_detail; /* RADIO_IO_* when done is FAILED */
    uint32_t off_ms;     /* STATUS 132: 0xFFFFFFFF none this boot, 0 never seen off */
    uint32_t count;      /* STATUS 131: offs confirmed this boot */
    uint32_t left_s;     /* seconds left of the off, for the page (0 outside OFF_PENDING and OFF) */
} PlatRadioState;
/* Contract notes (N6): the radio plat calls are made with no plat_lock held (the lock is a LightLock and is not recursive);
 * plat_radio_state is read from mcp_net too, so it never blocks; plat_radio_off resets `done` to PENDING; plat_radio_note_delete
 * logs its own failure (the core ignores the result). */
/* 1 when input or the debugger is on BY HAND (plat_arm_state word 1; word 2 does not count; PLAT_E_NOSYS counts as by hand). */
int plat_radio_hand_on(void);
/* 1 when a forced wireless connection is set (isConnectionForced). */
int plat_radio_forced(void);
/* Writes the RADIO_NOTE_LEN bytes to /3ds-mcp/link/radio-note and reads them back by length. PLAT_OK, or a PLAT_E_*. */
int plat_radio_note_write(const uint8_t note[RADIO_NOTE_LEN]);
int plat_radio_note_delete(void); /* PLAT_OK also when there was none */
/* Steps 3a to 3d: disarm what the link armed, park the network, require minisoc released, make the off call; from a made
 * call the phase is OFF_PENDING and the deadlines run. *disarm = the services the link armed that were on before (bit 0 input,
 * bit 1 debugger). Returns 1 when the off call was made; 0 when a post failure ended it (3a held, 3b park timeout, 3c network
 * held): the plat then has resumed the network and set `end`, `done` FAILED and `done_detail`, and the core deletes the note. */
int plat_radio_off(uint32_t seconds, unsigned *disarm);
/* One pass of the tick: reads the byte and moves the phase. Called by the plat's own work tick on every pass, started or not (the
 * core does not call it: the radio must come back on whatever happens to the service, WIRELESS-OFF.md W8). The host tests' pass()
 * and the fake console's loop call it the same way. */
void plat_radio_tick(void);
int plat_radio_state(PlatRadioState *st); /* PLAT_OK */
/* The page's A in PG_RADIO_OFF / PG_RADIO_RETRY: a request bit under plat_lock that the tick acts on. */
void plat_radio_page_on(void);
#endif

/* ---- LF-1: launching and closing an SD application (LAUNCH-FIX-PLAN 4.1 to 4.3; MCP_LAUNCH) ------------------------------
 * Only the worker (mcp_work) calls any of it, never mcp_net, and never while holding plat_lock: a wait runs for seconds.
 * Return convention as for plat_am_*: 0 = done, a small PLAT_E_* (below) or PLAT_E_BUSY, or a raw result code of the service
 * (always below -0x10000000), which the core reports as NS with the code as its detail. */
#ifdef MCP_LAUNCH
#define PLAT_E_APP_ARMED (-20)  /* a next-application context is already armed or caught (the menu's, or an earlier frame's) */
#define PLAT_E_APP_NOCTX (-21)  /* no free debugger context, or one already holds the port BASE+3 */
#define PLAT_E_APP_NODBG (-22)  /* the debugger is off */

typedef struct {
    uint8_t outcome;   /* PLAT_APP_SEEN, PLAT_APP_NOLAUNCH or PLAT_APP_UNCAUGHT */
    uint8_t caught;    /* 1: the new process stopped in the armed context (a catch) */
    uint32_t pid;
    uint32_t pm_flags; /* the launch flags PM reports for it (PMDBG_GetCurrentAppInfo): diagnostic */
    uint64_t title_id; /* the title of the process that was seen; 0 when none */
    uint16_t waited_ms;
} PlatAppSeen;
#define PLAT_APP_SEEN 1u     /* catch: a process attached to the context. no catch: the running title became the one asked for */
#define PLAT_APP_NOLAUNCH 2u /* nothing launched within wait_ms */
#define PLAT_APP_UNCAUGHT 3u /* catch only: the asked-for title runs but never attached to the context */

int plat_app_available(void);     /* 1 when ns:s can be opened at link start (capability bit 15), else 0; never blocks */
int plat_app_debugger_on(void);   /* 1 when the debugger is on (gdbServer.referenceCount != 0) */
/* Arms the next-application context exactly as the menu does, with the extra pre-check for a live BASE+3 context.
 * PLAT_OK, PLAT_E_APP_ARMED, PLAT_E_APP_NOCTX, PLAT_E_APP_NODBG. */
int plat_app_arm(void);
/* NS LaunchApplication of an SD title with the given launch flags word. Without waiting for the port: PLAT_E_BUSY when ns:s is
 * full (0xD0401834). *ns gets the NS result code (0 on success). */
int plat_app_launch_ns(uint64_t tid, uint8_t media, uint32_t flags, int32_t *ns);
/* Waits up to wait_ms (no plat_lock held) for the launch. PLAT_OK with *out filled, or a negative PLAT_E_*. */
int plat_app_wait(uint64_t tid, int catch_it, uint32_t wait_ms, PlatAppSeen *out);
void plat_app_release(void); /* lets the caught application run uncaught (detach, continue) and frees its context */
int plat_app_disarm(void);   /* drops an armed, not yet attached context; PLAT_OK (also when none is armed), or PLAT_E_BUSY when the task did not end in 2 s (the arm may still stand) */
void plat_app_late(void);    /* LF-2B F5: the worker's one late look after a disarm that found nothing queued; no-op when none is due */
int plat_app_taken(void);    /* 1 when a client took the caught context (a debugger connection is on BASE+3) */
#define PLAT_APP_NOTE_LEN 0x40u
/* APT StoreSysMenuArg and LoadSysMenuArg: the 0x40 bytes HOME reads when it starts. PLAT_OK or a negative PLAT_E_*. */
int plat_app_note_store(const uint8_t note[PLAT_APP_NOTE_LEN]);
int plat_app_note_load(uint8_t note[PLAT_APP_NOTE_LEN]);
/* NS RebootSystem (no launch): the restart that keeps the note. It does not return when it works; PLAT_E_IO when the console is
 * still up 20 s later, with the link started again as plat_reboot does. */
int plat_app_restart(void);
#ifdef MCP_APP_CLOSE
/* Ends the running application tid by the APT close order (the order HOME gives; no kill), then polls up to 5 s for it to be gone.
 * *ns and *pm are the two results (*pm is 0: no PM call), *gone_ms the time until it was gone. PLAT_OK = gone, PLAT_E_IO = still
 * there at the end of the poll, PLAT_E_BUSY = ns:s port full. Only with MCP_APP_CLOSE (a debug build, never a release). */
int plat_app_close(uint64_t tid, int32_t *ns, int32_t *pm, uint16_t *gone_ms);
#endif
#endif

#endif

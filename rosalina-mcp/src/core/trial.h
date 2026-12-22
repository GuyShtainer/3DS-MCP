/* SPDX-License-Identifier: GPL-3.0-or-later
 * The trial pair: the update-trial record, the boot decision, the forward apply with its own undo, the rollback, the
 * timer and the deadline decision (AUTO-UPDATE-PLAN draft 3, 4.4 - 4.8).
 *
 * FROZEN CODE (plan 4.2): pure C, no libctru, no plat.h, no journal, no malloc, no __FILE__/assert. Every card and
 * reboot call goes through the TrialFs_* functions below (the frozen trial file's own definitions on the console, a
 * counting adapter over plat_mem in the host test). Keep this file small and change it only with a new frozen key.
 *
 * A card call returns TRIAL_FS_OK (0), TRIAL_FS_NOENT (the file is not there) or another negative number (a failure).
 * Rename never replaces. All paths are fixed (below); the files this code may touch are the module's four names and the
 * record's two.
 */
#ifndef MCP_TRIAL_H
#define MCP_TRIAL_H

#include <stddef.h>
#include <stdint.h>

#define TRIAL_FS_OK 0
#define TRIAL_FS_NOENT (-2)
#define TRIAL_FS_ERR (-1)

#define TRIAL_PATH_CXI "/luma/sysmodules/rosalina.cxi"
#define TRIAL_PATH_BAK "/luma/sysmodules/rosalina.cxi.bak"
#define TRIAL_PATH_NEW "/luma/sysmodules/rosalina.cxi.new"
#define TRIAL_PATH_BAD "/luma/sysmodules/rosalina.cxi.bad"
#define TRIAL_PATH_REC "/3ds-mcp/link/update-trial"
#define TRIAL_PATH_REC_TMP "/3ds-mcp/link/update-trial.tmp"
#define TRIAL_PATH_RESULT "/3ds-mcp/link/update-result"

/* Byte 136 of STATUS (plan 4.10). The record file holds 1-5 and 7; ESCAPED and NONE live in RAM only. */
typedef enum {
    TRIAL_NONE = 0,
    TRIAL_APPLIED = 1,
    TRIAL_PENDING = 2,
    TRIAL_ROLLBACK_OWED = 3,
    TRIAL_ROLLED_BACK = 4,
    TRIAL_STUCK = 5,
    TRIAL_ESCAPED = 6,
    TRIAL_APPLYING = 7
} TrialState;

/* Byte 137 */
typedef enum {
    TRIAL_RES_NONE = 0,
    TRIAL_RES_COMMITTED = 1,
    TRIAL_RES_RB_TIMER = 2,
    TRIAL_RES_RB_BOOTS = 3,
    TRIAL_RES_RB_PAGE = 4,
    TRIAL_RES_APPLY_NOT_DONE = 5,
    TRIAL_RES_STALE = 6,
    TRIAL_RES_KEPT_BY_PAGE = 7
} TrialResult;

/* Byte 139 */
typedef enum {
    TRIAL_STUCK_NONE = 0,
    TRIAL_STUCK_COUNT_WRITE = 1,
    TRIAL_STUCK_FS_STEP = 2,
    TRIAL_STUCK_READBACK = 3,
    TRIAL_STUCK_NO_GOOD_COPY = 4,
    TRIAL_STUCK_CEILING = 5,
    TRIAL_STUCK_DUPLICATE = 6,
    TRIAL_STUCK_RECORD_DAMAGED = 7
} TrialStuck;

typedef enum { TRIAL_VERDICT_NONE = 0, TRIAL_VERDICT_TIMER = 1, TRIAL_VERDICT_PAGE = 2 } TrialVerdict;

#define TRIAL_BOOTS_MAX 255u
#define TRIAL_CEILING 3u          /* the written count at which no reboot is asked any more */
#define TRIAL_DEADLINE_NOREADY_MS 300000u
#define TRIAL_DEADLINE_READY_MS 180000u
#define TRIAL_REBOOT_RETRY_MS 30000u
#define TRIAL_SECS_NONE 0xFFFFu

typedef struct {
    uint8_t state; /* a record state: 1-5 or 7 */
    uint8_t verdict;
    uint8_t new_sha[32];
    uint32_t new_build;
    uint8_t bak_sha[32];
    uint32_t bak_build;
    uint8_t boots;
} TrialRecord;

#define TRIAL_REC_MAX 84u /* the record file is exactly this long */

/* The card, the reboot call and the lock: link-time functions, defined by the frozen glue file on the console and by the
 * host test's adapter (plan 4.1, ruling O). There is no exists call: TrialFs_Read answers TRIAL_FS_NOENT for a missing file and
 * any other negative number for a card error, so an unreadable card is never read as "not there". */
int TrialFs_Hash(const char *path, uint8_t out[32]);                               /* whole-file sha256 */
int TrialFs_Read(const char *path, uint8_t *buf, size_t cap, size_t *len);         /* whole file; a larger one fails */
int TrialFs_Write(const char *path, const uint8_t *data, size_t len);              /* new file (not there yet), flushed, closed */
int TrialFs_Rename(const char *from, const char *to);
int TrialFs_Del(const char *path);                                                 /* NOENT when gone */
int TrialFs_Reboot(void);                                                          /* 1 = reset taken, 0 = not taken after 20 s */
void TrialFs_MarkerDrop(void);                                                     /* delete the boot marker (best effort) */
void TrialFs_Lock(void);
void TrialFs_Unlock(void);

typedef struct {
    TrialRecord rec;
    int have_rec;       /* the record is on the card (parsed or just written) */
    uint8_t state;      /* RAM state (TrialState) */
    uint8_t result;     /* TrialResult */
    uint8_t stuck;      /* TrialStuck */
    uint8_t boots;      /* this boot's count */
    uint8_t self_sha[32];
    int self_ok;        /* the self hash worked and is nonzero */
    int ly;
    int reboot_owed;
    int trial_open;     /* a record exists: link-start recovery must leave module files alone (plan 4.9) */
    int armed;          /* the deadline is armed */
    uint64_t t_check_ms;
    uint64_t t_ready_ms;
    int ready;
    uint64_t next_ask_ms; /* the next reboot ask (ROLLBACK_OWED) */
    int fail_step;      /* the apply step that failed (1-7), for the IO reply's detail */
    int rec_tmp;        /* the only whole copy of the record is the temp file (a rename failed) */
    uint8_t buf[TRIAL_REC_MAX + 1u]; /* one byte more: a longer file is read whole and refused */
} Trial;

/* The trial handle: the glue owns exactly one static Trial and passes it to every call below. None of them checks the handle for
 * NULL (AU1c: the checks cost 140 B of frozen code), so a caller never passes NULL. */

/* The result file TRIAL_PATH_RESULT holds one ASCII digit and nothing else: the TrialResult number above ('0' none ... '7' kept by
 * page). Nothing on the Mac reads it yet; STATUS byte 137 carries the same value. */

/* What the glue does next. */
typedef enum {
    TRIAL_ACT_NONE = 0,   /* go on with the boot */
    TRIAL_ACT_PENDING,    /* trial boot: the deadline is armed, go on */
    TRIAL_ACT_REBOOTED,   /* the reset was taken: wait for it */
    TRIAL_ACT_REBOOT_ASK  /* ask the unfrozen reboot (refusal rules apply); the core renamed nothing */
} TrialAction;

/* Reply codes of apply / commit (plan 4.10 reasons). */
typedef enum {
    TRIAL_R_OK = 0,
    TRIAL_R_DUPLICATE,
    TRIAL_R_IO,
    TRIAL_R_NO_TRIAL,
    TRIAL_R_TRIAL_ENDED,
    TRIAL_R_SHA_MISMATCH,
    TRIAL_R_KEY_MISMATCH /* self hash zero */
} TrialReply;

/* ---- the record ---- */
size_t trial_rec_format(const TrialRecord *r, uint8_t *out, size_t cap); /* bytes written, 0 when cap is too small or r is bad */
int trial_rec_parse(const uint8_t *data, size_t len, TrialRecord *r);    /* 0 whole and valid, -1 damaged */

/* ---- the boot decision (plan 4.6 table), pure ---- */
typedef struct {
    int ly;
    int record_present;
    int record_damaged;
    int self_hash_ok;   /* nonzero self hash */
    int self_is_new;
    int self_is_bak;
    uint8_t rec_state;
    uint8_t verdict;
    uint8_t boots;      /* the record's count before this boot */
    int bak_good;       /* .bak exists with bak_sha, or .new holds bak_sha */
} TrialFacts;

typedef enum {
    TRIAL_D_ESCAPED,
    TRIAL_D_NONE,
    TRIAL_D_STUCK,         /* .stuck holds the reason; no count, no timer */
    TRIAL_D_OLD_RUNS,      /* delete the record, .result */
    TRIAL_D_STALE,         /* delete the record, result stale */
    TRIAL_D_PENDING,       /* write the count, then arm the timer */
    TRIAL_D_ROLLBACK       /* write the count, then roll back */
} TrialDecideKind;

typedef struct {
    TrialDecideKind kind;
    uint8_t result;
    uint8_t stuck;
    uint8_t new_boots;
} TrialDecision;

TrialDecision trial_decide(const TrialFacts *f);

/* ---- the steps (each runs under the trial lock) ---- */
void trial_init(Trial *t);

/* The early check (plan 4.6). self_sha is this boot's hash of rosalina.cxi (self_hash_ok 0 when it failed). sys_ok: wait_for_system
 * succeeded (R7). */
TrialAction trial_early_check(Trial *t, const uint8_t self_sha[32], int self_hash_ok, int ly_seen, int sys_ok, uint64_t now_ms);

/* Apply A1-A7 (plan 4.5); upd_sha = the staged build's verified sha. On success the state is APPLIED. On a failure after A2 its own undo ran (never the rollback, never the
 * marker, never a reboot). */
TrialReply trial_apply(Trial *t, const uint8_t upd_sha[32], uint32_t new_build, uint32_t bak_build);

/* 0x53. sha4 = the request's four bytes. */
TrialReply trial_commit(Trial *t, const uint8_t sha4[4]);

/* READY seen by the work loop (poll of McpMain_State). */
void trial_set_ready(Trial *t, uint64_t now_ms);
/* The deadline decision, shared by the frozen deadline thread and the work-loop tick. Past the deadline in PENDING: write verdict "timer"
 * (a failure is ignored) and go ROLLBACK_OWED, and return TRIAL_ACT_REBOOT_ASK; in ROLLBACK_OWED again TRIAL_REBOOT_RETRY_MS after the last
 * ask. Never renames. */
TrialAction trial_deadline_step(Trial *t, uint64_t now_ms);
uint64_t trial_deadline_ms(const Trial *t); /* the armed deadline, 0 when not armed */

/* Page actions (real press): A keeps this module, X goes back (the glue then reboots through the page). */
TrialReply trial_page_keep(Trial *t);
TrialAction trial_page_go_back(Trial *t, uint64_t now_ms);
/* 1 when a record exists (under the lock): link-start recovery must leave module files alone. */
int trial_is_open(Trial *t);

/* STATUS bytes 136-153 into out[18] (plan 4.10). */
#define TRIAL_STATUS_LEN 18u
void trial_status_fill(const Trial *t, uint64_t now_ms, int auto_update, int marker_present, int bad_present, uint8_t out[TRIAL_STATUS_LEN]);

#endif

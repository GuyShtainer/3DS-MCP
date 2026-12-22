/* SPDX-License-Identifier: GPL-3.0-or-later
 * The three replace sequences of PLAN 6.2a and their start-up recovery, as functions over plat.h and the journal.
 * A rename onto an existing name is never used: every replace is delete, then rename, with a journal line before
 * the delete so a power cut can be finished (or undone) at the next start.
 *
 *  file write   journal `replace` (path, size, sha) -> delete target -> rename <target>.mcp-part to target ->
 *               journal `done`
 *  list rewrite write <file>.tmp whole, flush, close -> delete <file> -> rename (mcp.ini, grants.txt). Not journaled:
 *               the recovery needs only the two files
 *  module swap  journal `swap` -> delete <cxi>.bak -> rename <cxi> to <cxi>.bak -> rename <cxi>.new to <cxi> ->
 *               journal `done`. A cut between the two renames leaves .new and .bak and no <cxi>: the built-in
 *               Rosalina boots, so the fork cannot finish it; `3ds-mcp rosalina check` reports it.
 *
 * The caller writes the `begin` line (and refuses the command if that fails) before calling a sequence. Policy
 * checks are the caller's too.
 *
 * Closing lines after an error (the old file may already be gone, so a blanket `cancel` would lie):
 *  - FSSEQ_E_INVAL, FSSEQ_E_JOURNAL, FSSEQ_E_NOENT: nothing was changed. The caller writes `cancel` (best effort).
 *  - FSSEQ_E_IO: the caller writes NO closing line. The sequence has already been given to the recovery path (the
 *    one the next start runs) inside the call: it is closed there, or, when the card still fails, left open for the
 *    next start. If that recovery finished the sequence the call returns FSSEQ_OK instead.
 *  - FSSEQ_DONE_UNLOGGED: the sequence is finished; the `done` line is owed. The journal writes it itself before its
 *    next `begin` (journal_owe_done) and refuses that begin (JOURNAL_E_OWED) while it cannot.
 * List rewrites are not journaled: after FSSEQ_E_IO the caller writes nothing, the start-up fsseq_list_recover
 * decides from the two files.
 *
 * SELF_REMOVE (a rename of the module to .off, journaled begin / delete_old / swap): an open one is closed at the next start by
 * where the module is: still under its own name = `cancel` (the rename did not happen), else `done` 0.
 *
 * Recovery acts only for the NEWEST open sequence of a target (part file names are per target). Older open ones on
 * the same target are closed with `done` and result FSSEQ_ERR_IO without touching any file.
 * Callers keep every Journal, OwnedList, GrantList and PolicyGrants static: none may sit on a Rosalina stack.
 */
#ifndef MCP_FSSEQ_H
#define MCP_FSSEQ_H

#include <stddef.h>
#include <stdint.h>

#include "journal.h"

#define FSSEQ_PART_SUFFIX ".mcp-part"
#define FSSEQ_OK 0
#define FSSEQ_DONE_UNLOGGED 1 /* success, but the closing `done` line could not be written (it is owed, see above) */
#define FSSEQ_E_INVAL (-1)
#define FSSEQ_E_JOURNAL (-2) /* a journal line before a state change failed: nothing was changed by this call */
#define FSSEQ_E_IO (-3)      /* a file call failed; recovery already ran in the call (see above): write no closing line */
#define FSSEQ_E_NOENT (-4)   /* swap: the staged .new file is missing; nothing was changed */
#define FSSEQ_E_TWIN (-5)    /* swap: .bak or .new is a copy of the live module (or unreadable): nothing was changed */
#define FSSEQ_SELF_REMOVE_CXI "/luma/sysmodules/rosalina.cxi" /* = SELF_REMOVE_CXI of cmd.h (host test checks); the recovery of SELF_REMOVE reads it */
#define FSSEQ_ERR_IO 15u     /* PROTOCOL 5 `IO`: the result code on a `done` line when the old file is lost */

typedef struct {
    uint8_t op_id[16];
    const char *command;
    uint32_t secs; /* console seconds for the lines written */
} FsSeqOp;

/* The part file must be complete, flushed and closed at <target>.mcp-part, and its hash already verified by the
 * caller (this function trusts size and sha only to write them into the journal for the recovery). */
int fsseq_file_replace(Journal *j, const FsSeqOp *op, const char *target, uint32_t size, const uint8_t sha[32]);

/* cxi = "/luma/sysmodules/rosalina.cxi"; the staged file is cxi + ".new". */
int fsseq_module_swap(Journal *j, const FsSeqOp *op, const char *cxi);

/* A list file (mcp.ini, grants.txt). data must end with end_line + "\n" when end_line is not NULL. */
int fsseq_list_replace(const char *final_path, const uint8_t *data, size_t len, const char *end_line);

typedef enum {
    FSSEQ_LIST_NOTHING = 0, /* nothing to do */
    FSSEQ_LIST_ADOPTED,     /* final was missing and the .tmp was whole: renamed into place */
    FSSEQ_LIST_TMP_DROPPED, /* both there: the .tmp was deleted */
    FSSEQ_LIST_TMP_REJECTED /* final missing, .tmp not whole: the .tmp was deleted */
} FsSeqListOutcome;

typedef int (*FsSeqValidateFn)(const uint8_t *data, size_t len); /* 0 = whole and valid (M1a-1's parser) */

/* buf/cap: scratch the .tmp is read into for validation (a larger .tmp is rejected). Returns the outcome (>= 0) or
 * a negative FSSEQ_E_*. With end_line NULL and validate NULL a lone .tmp is never adopted (fail closed). */
int fsseq_list_recover(const char *final_path, const char *end_line, FsSeqValidateFn validate, uint8_t *buf, size_t cap);

typedef struct {
    uint32_t found;     /* sequences with a `replace` or `swap` line and no end line */
    uint32_t recovered; /* finished or undone, with a closing journal line */
    uint32_t failed;    /* left for the next start */
} FsSeqReport;

/* Start-up: reads the kept journal, and for every file replace or module swap that has no `done`/`cancel`, finishes
 * or undoes it and writes the closing line. Run after journal_load, before the port opens. Returns 0 or a negative
 * FSSEQ_E_*; *rep is always filled. */
int fsseq_recover(Journal *j, uint32_t secs, FsSeqReport *rep);

/* m2: provided by the glue (mcp_work.c) and, on the host, by plat_mem.c: nonzero = the console is going off. fsseq_module_swap asks
 * it directly before its first rename and, when it says stop, returns FSSEQ_E_IO with the `swap` line open and no file touched
 * (the next start recovers). */
int fsseq_stop_now(void);

#ifdef MCP_AUTO_UPDATE
#include "trial.h"
/* AU2a: the trial record the recovery respects. While a record exists, recover_swap changes no file and writes no
 * line (the line stays open and fsseq_swap_left_open() answers 1). A twin of the module (.bak or .new equal to the
 * live module) closes the line with `cancel`, changes no file and clears it. FSSEQ_E_TWIN: nothing was changed. */
void fsseq_set_trial(Trial *t);
int fsseq_swap_left_open(void);
int fsseq_trial_record(void);                            /* 1 while the trial record exists */
int fsseq_is_twin(const char *live, const char *other); /* 1 = a copy of live, or unreadable; 0 = absent or different */
#endif

#endif

/* SPDX-License-Identifier: GPL-3.0-or-later
 * The kit app's crash-safe journal and file undo (KIT-PLAN 2.K10, "journal.txt", the seven steps, "Undo of <seq>";
 * K10-0 review B1, S1, S2, S3, S5, S8, N5, N11). Pure C: <stdint.h>, <stddef.h>, <string.h> and the fork's sha256.h
 * and crc32.h only, no libctru header (toolkit convention 4), no heap. Every FS call goes through the kitj_fs table,
 * so the host test runs it on a fake FS that dies at a chosen call (kill points), and the console glue (K10-2b)
 * fills the table with libctru's FS.
 *
 * journal.txt, one line per step, appended and flushed before the step it announces, each ending " crc=<8 hex>"
 * (CRC-32 of the line before that space). Fields are single-space separated (paths hold no space, K10-1a's ruling):
 *   begin <seq> <op> <T> pre=absent|pre=sha256:<h> new=absent|new=sha256:<n> run=<run id>
 *   mkdir <seq> <path>         saved <seq> sha256:<h>        end <seq> OK|FAILED
 *   undo <seq>                 undone <seq>                  unsure <seq>        cleared <seq>
 *   req <n>
 *   abegin <seq> ...           aend <seq> <word>             (K10-1d's archive lines: read and kept, never edited)
 * Plan gap, taken here: the plan's begin line has no run field, yet the start undoes "every locale and mod_write
 * older than the current run id", so the run id is recorded as the line's last field (run=). A delete of T (a
 * `locale clear=1`) is a begin with new=absent.
 *
 * The path check (B1, "Every path an undo touches is checked first") belongs to K10-1b's kitrules function. This part
 * takes it as a hook: the kitjournal_path_ok pointer is called for T, T.kit-tmp, backup, backup.tmp and every mkdir
 * path before any FS call that touches them. A NULL hook refuses every path (fail closed). K10-1b's real function is
 * wired to this pointer at merge.
 */
#ifndef KITJOURNAL_H
#define KITJOURNAL_H

#include <stddef.h>
#include <stdint.h>

#define KITJ_ROOT "/luma/kit"
#define KITJ_JOURNAL "/luma/kit/journal.txt"
#define KITJ_JOURNAL_TMP "/luma/kit/journal.txt.tmp"
#define KITJ_UNDO_DIR "/luma/kit/undo"
#define KITJ_SAVES_DIR "/luma/kit/saves"
#define KITJ_INBOX "/3ds-mcp/kit"

#define KITJ_PATH_MAX 255u
#define KITJ_LINE_MAX 640u       /* a journal line with its LF, at most */
#define KITJ_MAX_RECS 384u       /* seq records held at once (256 files of a mod_write and the archive ops); more is journal_too_big */
#define KITJ_MAX_MKDIR 512u
#define KITJ_MAX_SEQS_OUT 32u
#define KITJ_FULL_BYTES 262144u  /* a write op is refused past this (N11) */
#define KITJ_KEEP_RUNS 8u        /* rotation keeps the lines of the last 8 runs (N11) */
#define KITJ_KEEP_RES 64u        /* ... and the res-<n>.txt of the last 64 requests */
#define KITJ_STATUS_TAIL 20u

#if defined(KITCORE_BUILD_SHARED) && defined(_WIN32)
#define KITJ_API __declspec(dllexport)
#else
#define KITJ_API
#endif

/* ---- the FS table. Every call returns KITJ_FS_OK or a negative code; a non-zero result is a failure. ---- */
#define KITJ_FS_OK 0
#define KITJ_FS_NOENT (-1)
#define KITJ_FS_EXISTS (-2)
#define KITJ_FS_ERR (-3)

typedef int (*kitj_list_cb)(void *user, const char *name, int is_dir); /* non-zero stops the listing */

typedef struct {
	void *ctx;
	int (*stat)(void *ctx, const char *path, int *is_dir, uint32_t *size);
	int (*read)(void *ctx, const char *path, uint32_t off, uint8_t *buf, uint32_t cap, uint32_t *got);
	int (*write_new)(void *ctx, const char *path, const uint8_t *data, uint32_t n); /* create or truncate, flushed */
	int (*append)(void *ctx, const char *path, const uint8_t *data, uint32_t n);    /* create if absent, flushed */
	int (*remove)(void *ctx, const char *path);                  /* a file or an EMPTY folder */
	int (*rename)(void *ctx, const char *from, const char *to);  /* KITJ_FS_EXISTS when `to` exists (FAT) */
	int (*mkdir)(void *ctx, const char *path);                   /* KITJ_FS_EXISTS when present */
	int (*list)(void *ctx, const char *dir, kitj_list_cb cb, void *user);
} kitj_fs;

/* 1 when path lies inside the compiled write list (K10-1b's rule); 0 when it must not be touched. */
typedef int (*kitjournal_path_ok)(void *user, const char *path);

typedef enum {
	KITJ_OK = 0,
	KITJ_DAMAGED,        /* journal_damaged: a middle line fails its crc, a bad line, a lost journal with seq folders */
	KITJ_IO,             /* fs_error: the FS refused a call (journal left as it is, the next start's undo finishes) */
	KITJ_SEQ_TAKEN,      /* seq_taken: the seq's undo folder already exists, nothing touched */
	KITJ_BACKUP_BAD,     /* backup_bad: the backup does not hash to T's old bytes, T untouched */
	KITJ_SOURCE_CHANGED, /* source_changed: the staged source no longer hashes to what the begin line promised */
	KITJ_UNSURE,         /* journal_unsure: an undo found a file that is neither ours nor the old one, touched nothing;
	                        also a write op on a T with an open unsure line */
	KITJ_FULL,           /* journal_full: the journal is over KITJ_FULL_BYTES after its rotation */
	KITJ_NO_SEQ,         /* no_such_seq: the seq is not in the journal (or no open unsure for ack_unsure) */
	KITJ_PATH_REFUSED,   /* path_refused: the path hook said no for a write (an undo gives KITJ_UNSURE) */
	KITJ_TOO_BIG,        /* journal_too_big: more than KITJ_MAX_RECS seqs or KITJ_MAX_MKDIR folder lines */
	KITJ_BAD_ARG,
	KITJ__COUNT
} kitj_rc;

typedef enum { KITJ_START_STATUS = 0, KITJ_START_WRITE, KITJ_START_UNDO } kitj_start_kind;

typedef struct {
	uint32_t seq;
	int is_archive;          /* an abegin line (K10-1d): read and kept, never undone here */
	int archive_open;        /* abegin with no aend yet */
	char op[17];
	char run[17];
	char target[KITJ_PATH_MAX + 1];
	int pre_absent;
	char pre[65];            /* hex, when !pre_absent */
	int new_absent;
	char nw[65];
	int begun;
	int saved;
	char saved_hash[65];
	int end;                 /* 0 none, 1 OK, 2 FAILED */
	int undo_started;
	int undone;
	int unsure;              /* an unsure line, not closed by cleared */
	int cleared;
	int drop;                /* scratch of the rotation */
	/* K10-1d: the fields of an archive record (abegin ... aend); all zero for a file record. aok is 1 only when
	 * the abegin line carried every field in the documented shape: a record with aok 0 is never guessed at. */
	int aok;
	char aop[17];            /* save_out ext_out save_in ext_in save_wipe */
	char atitle[17];
	char akind[5];           /* save | ext */
	uint32_t afresh;         /* fresh=<seq> of the copy taken first, 0 for an out op */
	uint32_t acopy;          /* copy=<seq> the restore puts in, 0 for save_wipe and the out ops */
	char apre[65];           /* pre=manifest:<sha> of the fresh copy, "" for none */
	int aend;                /* KITJ_AEND_* */
	char asha[65];           /* aend ... manifest:<sha> of an out op's copy */
} kitj_rec;

enum { KITJ_AEND_NONE = 0, KITJ_AEND_OK, KITJ_AEND_FAILED, KITJ_AEND_UNCHANGED, KITJ_AEND_UNSURE };

typedef struct {
	uint32_t seq;
	char path[KITJ_PATH_MAX + 1];
} kitj_mk;

typedef struct {
	const kitj_fs *fs;
	kitjournal_path_ok path_ok;
	void *ok_user;
	kitj_rec recs[KITJ_MAX_RECS];
	unsigned nrecs;
	kitj_mk mk[KITJ_MAX_MKDIR];
	unsigned nmk;
	uint32_t max_seq;        /* largest seq in any journal line */
	uint32_t last_req;       /* largest `req` line, 0 when none */
	uint32_t file_size;
	int exists;              /* journal.txt is there */
	int torn_tail;           /* the last line was ignored (torn append) */
	int full;                /* journal over KITJ_FULL_BYTES (set after the start's rotation) */
} kitj;

typedef struct {
	unsigned undone;         /* seqs this call undid */
	unsigned unsure_new;     /* seqs that newly ended unsure */
	unsigned skipped;        /* seqs skipped for an open unsure on their T */
	uint32_t first_unsure;   /* the first newly-unsure seq, 0 when none */
} kitj_report;

typedef struct {
	unsigned n_unsure; uint32_t unsure[KITJ_MAX_SEQS_OUT];       /* every open unsure seq (S8) */
	unsigned n_would; uint32_t would_undo[KITJ_MAX_SEQS_OUT];    /* newest first: what a write op or undo would undo (S5) */
	uint32_t last_req;
} kitj_status;

KITJ_API void kitj_init(kitj *j, const kitj_fs *fs, kitjournal_path_ok ok, void *ok_user);
KITJ_API const char *kitj_rc_word(kitj_rc rc);

/* The start, in the order of KIT-PLAN "Start and undo": the rotation's crash recovery (S3), the load of
 * journal.txt (N5, S1 of rev 2), then, only for KITJ_START_WRITE and KITJ_START_UNDO (S5), the undo of every open
 * `begin` and of every locale and mod_write of a run other than `run`, newest seq first; then the size rotation (N11).
 * KITJ_START_STATUS touches no target and writes no line (only the S3 rename and the removal of a torn last line).
 * Returns KITJ_OK, KITJ_DAMAGED (nothing touched), KITJ_IO. Newly unsure seqs are not an error here: see rep. */
KITJ_API kitj_rc kitj_start(kitj *j, kitj_start_kind kind, const char *run, kitj_report *rep);

/* Re-read journal.txt into j (every public call below that appends a line does this itself). */
KITJ_API kitj_rc kitj_load(kitj *j);

/* What status lists (reads j only): the open unsure seqs and what the start would undo for `run`. */
KITJ_API void kitj_status_view(const kitj *j, const char *run, kitj_status *out);
/* The last n lines of journal.txt, LF separated, into buf (NUL terminated); returns the length. */
KITJ_API size_t kitj_tail(kitj *j, unsigned n, char *buf, size_t cap);

/* The next seq: one more than the largest in the journal, in undo/ and in any saves/<title>/ folder (S2). */
KITJ_API kitj_rc kitj_alloc_seq(kitj *j, uint32_t *seq);

/* The seven steps (hash-while-write, B1). src_path NULL deletes T (new=absent). Missing parent folders of T are
 * journalled as mkdir lines and made. Returns KITJ_OK, KITJ_SEQ_TAKEN, KITJ_UNSURE (T has an open unsure line),
 * KITJ_FULL, KITJ_PATH_REFUSED, KITJ_BACKUP_BAD, KITJ_SOURCE_CHANGED (both: `end FAILED` written, T untouched),
 * or KITJ_IO (a call failed; the begin stays open, the next start's undo closes it). */
KITJ_API kitj_rc kitj_write_file(kitj *j, uint32_t seq, const char *op, const char *run, const char *target,
                        const char *src_path);

/* Undo one seq by the hash rules. KITJ_OK (also when already undone or never changed T), KITJ_UNSURE (an `unsure`
 * line is written, nothing touched), KITJ_NO_SEQ, KITJ_IO. */
KITJ_API kitj_rc kitj_undo_seq(kitj *j, uint32_t seq);
/* `undo seq=<s>`: <s> and every newer not-undone seq on the same T, newest first (B1). */
KITJ_API kitj_rc kitj_undo_from(kitj *j, uint32_t seq, kitj_report *rep);
/* Every not-undone seq in first..last, whatever its target, newest first (a multi-file mod's all-or-nothing rollback). */
KITJ_API kitj_rc kitj_undo_range(kitj *j, uint32_t first, uint32_t last, kitj_report *rep);
/* `undo all`: every not-undone seq, newest first. */
KITJ_API kitj_rc kitj_undo_all(kitj *j, kitj_report *rep);
/* A request with ack_unsure=<seq>: closes an open unsure (S8). KITJ_NO_SEQ when there is none for that seq. */
KITJ_API kitj_rc kitj_ack_unsure(kitj *j, uint32_t seq);

/* ---- archive lines (K10-1d, B2): the whole-archive ops are not a file T, so they have their own two lines ----
 *   abegin <seq> <op> <title> <save|ext> fresh=<n> pre=manifest:<64 hex|none> copy=<n>
 *   aend <seq> OK|FAILED|UNCHANGED|UNSURE [manifest:<64 hex>]
 * Both are appended and flushed like every journal line; the journal is re-read after each. An abegin with no aend
 * is never dropped by the rotation and never undone here (kitsave's start check settles it, read only). */
KITJ_API kitj_rc kitj_archive_begin(kitj *j, uint32_t seq, const char *op, const char *title, const char *kind,
                           uint32_t fresh, const char *pre_manifest_sha /* 64 hex, or NULL for none */, uint32_t copy);
KITJ_API kitj_rc kitj_archive_end(kitj *j, uint32_t seq, const char *word, const char *manifest_sha /* NULL, or 64 hex */);

/* 0 when a write op on `target` must be REFUSED journal_unsure (an open unsure line names it), else 1. */
KITJ_API int kitj_write_allowed(const kitj *j, const char *target);

/* ---- requests (S1) ---- */
/* The lowest of ns[0..count) above the last `req` line; 0 when none. */
KITJ_API uint32_t kitj_pick_request(const kitj *j, const uint32_t *ns, size_t count);
/* Appends `req <n>` before the request acts. */
KITJ_API kitj_rc kitj_req_begin(kitj *j, uint32_t n);
/* Renames req-<n>.txt to req-<n>.done once the result is durable. */
KITJ_API kitj_rc kitj_req_done(kitj *j, uint32_t n);
/* Every req-<m>.txt in the inbox with m at or below the last `req` line is renamed req-<m>.stale and answered in
 * res-<m>-replayed.txt (REFUSED req_replayed, last_req=, nothing touched); an existing res-<m>-replayed.txt is
 * never overwritten and res-<m>.txt is never touched. *answered counts the requests moved aside. */
KITJ_API kitj_rc kitj_answer_replays(kitj *j, unsigned *answered);

/* ---- helpers the other parts reuse ---- */
/* SHA-256 of a file, lower-case hex into out[65]; *size gets its length (may be NULL). */
KITJ_API kitj_rc kitj_hash_file(const kitj_fs *fs, const char *path, char out[65], uint32_t *size);

#endif

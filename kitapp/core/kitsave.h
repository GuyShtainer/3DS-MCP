/* SPDX-License-Identifier: GPL-3.0-or-later
 * The kit app's save copies and archive ops (KIT-PLAN 2.K10: save_out, save_in, save_wipe, ext_out, ext_in; K10-0
 * review B1, B2, S2, S7, S8; IP revision IP-e 1 to 4). Pure C: <stdint.h>, <stddef.h>, <string.h>, kitjournal.h and
 * the fork's sha256.h, no libctru header (toolkit convention 4), no heap. The card goes through kitj_fs (1c), the
 * console's archives through the kitsave_arch table below, so the host test runs both on fakes that die at a chosen
 * call and K10-2b fills the table with FSUSER_OpenArchive and friends.
 *
 * A copy lives in /luma/kit/saves/<title>/<seq>/ :
 *   manifest.txt   <magic line "3ds-mcp-kit-" "manifest 1">, title=<16 hex>, kind=save|ext, seq=<n>,
 *                  (ext only) extdata=<16 hex>, then entries sorted by path, one per line:
 *                    dir <path>                           file <size> sha256:<64 hex> <path>
 *                  Paths are absolute inside the archive, 1..127 printable bytes, no space, no ".." part.
 *   console        the console tag and one LF; the tag never goes into the journal, a result or a reply (IP-e 1)
 *   files/<path>   every file of the archive
 * so manifest_sha= (the SHA-256 of manifest.txt) binds title, kind and seq (S2). The journal holds, per op, an
 * abegin line and an aend line through kitj_archive_begin/_end (kitjournal.h), closed OK, FAILED, UNCHANGED or UNSURE.
 * A copy-out is OK only with `aend <seq> OK manifest:<sha>` in the journal: that line is the kit's proof it made the
 * copy, and the hash in it must equal the manifest's hash now.
 *
 * What this part does not decide (K10-1b owns it): listed or owned titles, a running title, the archive allow table
 * (this part only ever opens kind save or ext of the request's own title), the path rules (the kitjournal_path_ok
 * hook is called for every card path written here). No secure-value call, no save crypto, no AM call but the one
 * extdata_id() slot.
 */
#ifndef KITSAVE_H
#define KITSAVE_H

#include <stddef.h>
#include <stdint.h>

#include "kitjournal.h"

#if defined(KITCORE_BUILD_SHARED) && defined(_WIN32)
#define KITSAVE_API __declspec(dllexport)
#else
#define KITSAVE_API
#endif

#define KITSAVE_MAX_ENTRIES 256u   /* files and folders of one archive; more is save_unsupported */
#define KITSAVE_PATH_MAX 127u      /* bytes of an archive path */
#define KITSAVE_MANIFEST_MAX 40000u /* bytes of a manifest */
#define KITSAVE_MAX_DEPTH 8u
#define KITSAVE_CHUNK 1024u        /* bytes per read and write */
#define KITSAVE_TAG_MIN 8u
#define KITSAVE_TAG_MAX 64u
/* the two FS results that mean "this title has no such archive" (S2, N4) live in ONE table, K10-1b's
 * kitrules_open_result (kitrules.h); K10-INT removed this part's own copy of the two codes. */

typedef enum { KS_KIND_SAVE = 0, KS_KIND_EXT = 1 } kitsave_kind;

typedef enum {
	KS_OK = 0,
	KS_BAD_ARG,
	KS_ARCHIVE_OPEN_FAILED, /* archive_open_failed: any open failure that is not one of the two "none" codes; res.fscode */
	KS_EXTDATA_ID_UNKNOWN,  /* extdata_id_unknown: AM gave an error or 0 and the request has no id */
	KS_SAVE_COPY_FOREIGN,   /* save_copy_foreign: not the kit's own copy of this title, console and kind, or a file changed */
	KS_RESTORE_REFUSED,     /* restore_refused: FS refused an open, a write or the commit; res.fscode; the fresh copy is kept */
	KS_RESTORE_PARTIAL,     /* restore_partial: an extdata restore stopped after its first delete */
	KS_ARCHIVE_UNSURE,      /* archive_unsure: the start check found a cut-off op and the archive matches neither copy */
	KS_SEQ_TAKEN,           /* seq_taken: the copy's folder already exists */
	KS_JOURNAL_FULL,        /* journal_full */
	KS_JOURNAL,             /* journal_error: a journal call failed (res.jrc) */
	KS_IO,                  /* fs_error: the card refused a call */
	KS_COPY_BAD,            /* copy_bad: a copy file read back from the card does not hash as written */
	KS_UNSUPPORTED,         /* save_unsupported: too many entries, too deep, a name that is not plain ASCII, a path too long */
	KS_PATH_REFUSED,        /* path_refused: the path hook said no */
	KS__COUNT
} kitsave_rc;

/* ---- the archive table. Every call returns 0 or the FS result code (non-zero is a failure). ---- */
typedef int (*kitsave_list_cb)(void *user, const char *name, int is_dir, uint32_t size); /* non-zero stops */

typedef struct {
	void *ctx;
	/* AM_GetTitleExtDataId: 16 hex digits into out[17] ("" for an id of 0) */
	uint32_t (*extdata_id)(void *ctx, const char *title, char out[17]);
	/* open the title's own save (kind 0) or extdata (kind 1, with ext = 16 hex) archive; write=0 opens read-only */
	uint32_t (*open)(void *ctx, int kind, const char *title, const char *ext, int write, void **h);
	uint32_t (*list)(void *ctx, void *h, const char *dir, kitsave_list_cb cb, void *user);  /* "/" is the root */
	uint32_t (*read)(void *ctx, void *h, const char *path, uint32_t off, uint8_t *buf, uint32_t cap, uint32_t *got);
	uint32_t (*create)(void *ctx, void *h, const char *path, uint32_t size);                 /* a file has its size from here on */
	uint32_t (*write)(void *ctx, void *h, const char *path, uint32_t off, const uint8_t *data, uint32_t n);
	uint32_t (*mkdir)(void *ctx, void *h, const char *path);
	uint32_t (*remove_file)(void *ctx, void *h, const char *path);
	uint32_t (*remove_dir)(void *ctx, void *h, const char *path);                            /* an empty folder */
	uint32_t (*commit)(void *ctx, void *h);   /* save only (ARCHIVE_ACTION_COMMIT_SAVE_DATA); never called for extdata */
	uint32_t (*close)(void *ctx, void *h);    /* closes without a commit: an uncommitted save restore is lost */
} kitsave_arch;

typedef struct {
	kitsave_rc rc;
	uint32_t seq;               /* out ops: the new copy; in/wipe: the fresh copy taken first; unsure: the fresh copy */
	char manifest_sha[65];      /* of the copy `seq` names */
	int archive_none;           /* OK with archive=none / extdata=none */
	uint32_t fscode;            /* the FS result behind archive_open_failed, restore_refused, restore_partial */
	uint32_t op_seq;            /* the abegin's seq of an in/wipe */
	uint32_t unsure_seq;        /* archive_unsure: the cut-off op's seq ... */
	uint32_t unsure_fresh;      /* ... and its fresh copy's */
	char unsure_title[17];      /* ... the open line's own title and kind (m-c (1)): the fresh copy belongs to these, not to the request's */
	char unsure_kind[5];
	unsigned files;             /* entries copied or restored */
	kitj_rc jrc;                /* the journal call behind KS_JOURNAL */
} kitsave_res;

typedef struct { char path[KITSAVE_PATH_MAX + 1]; int is_dir; uint32_t size; char sha[65]; } kitsave_ent;

typedef struct {
	kitj *j;
	const kitj_fs *fs;
	const kitsave_arch *arch;
	char tag[KITSAVE_TAG_MAX + 1];
	/* workspace (no heap): the entries of one archive or manifest, and the manifest text */
	kitsave_ent ent[KITSAVE_MAX_ENTRIES];
	unsigned nent;
	char mbuf[KITSAVE_MANIFEST_MAX + 1];
	uint32_t mlen;
	char mkind[5];              /* the manifest header just parsed */
	char mtitle[17];
	char mext[17];
	uint32_t mseq;
	int unsupported;            /* the last collect hit a limit */
} kitsave;

KITSAVE_API const char *kitsave_rc_word(kitsave_rc rc);
/* tag: the console tag, 8 to 64 lower-case hex digits, made by the glue's cfg:u call and held only here. */
KITSAVE_API kitsave_rc kitsave_init(kitsave *s, kitj *j, const kitj_fs *fs, const kitsave_arch *arch, const char *tag);

/* The read-only check of every archive line a cut-off run left open (B2), called after kitj_start, at every start.
 * It never writes the archive. An open save_out/ext_out line is closed FAILED; an open in/wipe line is closed
 * UNCHANGED (archive equals the fresh copy), OK (equals the copy put in, or empty for a wipe) or UNSURE (anything
 * else, or an archive it cannot read): KS_ARCHIVE_UNSURE with res->unsure_seq and res->unsure_fresh. */
KITSAVE_API kitsave_rc kitsave_start_check(kitsave *s, kitsave_res *res);

/* title: 16 hex. extdata: NULL, 16 hex or "none" (ext kind only). */
KITSAVE_API kitsave_rc kitsave_out(kitsave *s, const char *title, kitsave_kind kind, const char *extdata, kitsave_res *res);
/* in: copy and manifest_sha= from the request; takes a fresh copy first, then restores. */
KITSAVE_API kitsave_rc kitsave_in(kitsave *s, const char *title, kitsave_kind kind, uint32_t copy, const char *manifest_sha,
                         const char *extdata, kitsave_res *res);
KITSAVE_API kitsave_rc kitsave_wipe(kitsave *s, const char *title, kitsave_res *res);

#endif

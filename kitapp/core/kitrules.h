/* SPDX-License-Identifier: GPL-3.0-or-later
 * The kit app's rules (KIT-PLAN 2.K10, K10-1b; K10-0 review B1, N4, N6, N7, N10, S5, S6, S7). Pure C: <stdint.h>,
 * <stddef.h>, <string.h> and the fork's own lists.h (owned_parse, compiled from its path, never copied), no libctru
 * header (toolkit convention 4), so a host test and K10-3b's ctypes fake build it too.
 *
 * Everything here DECIDES; nothing here touches a file. kitapp/source/kitops.c (K10-2b) asks, then acts.
 * Every decision fails closed: a bad argument, a path that does not parse, a list that is absent or refused each
 * give a refusal, never a pass. A path is normalised first (kitpath_norm): ASCII case folded, then refused when it
 * is relative, has a device prefix (any ':'), a backslash, "." or ".." or an empty component (so "//" and a trailing
 * "/"), a short name (~ and a digit), a component with a leading space or a trailing dot or space, a byte outside
 * 0x20..0x7E or one of "*?<>|, or more than KITRULES_PATH_MAX bytes. Every list below is compared on the
 * normalised path, so a case trick, a short name or a long name never reaches a list.
 *
 * Reason words (kitrules_reason_word) go into the result's reason= beside kitreq's.
 */
#ifndef KITRULES_H
#define KITRULES_H

#include <stddef.h>
#include <stdint.h>

#include "kitreq.h"
#include "../../rosalina-mcp/src/core/lists.h"

#if defined(KITCORE_BUILD_SHARED) && defined(_WIN32)
#define KITRULES_API __declspec(dllexport)
#else
#define KITRULES_API
#endif

#define KITRULES_PATH_MAX 255u          /* the fork's PLAT_PATH_MAX (a test pins them equal) */
#define KITRULES_MOD_FILES_MAX 256u     /* mod_write bounds (N10; the lane may lower them, never raise them) */
#define KITRULES_MOD_DEPTH_MAX 8u       /* folders below romfs/ */
#define KITRULES_MOD_BYTES_MAX (64ull * 1024ull * 1024ull)
#define KITRULES_MOD_SPACE_SLACK (1024ull * 1024ull) /* free space must be the total plus this */
#define KITRULES_MOD_TARGET_PREFIX 36u  /* "/luma/titles/" + 16 hex + "/romfs/" */
#define KITALLOW_MAX 256u               /* lines of kit-allow.txt (N6) */
#define KITALLOW_FILE_MAX 16384u        /* bytes of kit-allow.txt (N6) */

#define KITARCHIVE_EXTDATA 0x6u         /* libctru fs.h */
#define KITARCHIVE_SDMC 0x9u
#define KITARCHIVE_USER_SAVEDATA 0x567890B2u

typedef enum {
	KR_OK = 0,
	KR_BAD_PATH,               /* the path does not normalise (form, device prefix, "..", short name, long name) */
	KR_PATH_NOT_ALLOWED,       /* a good path that is on no list for this action */
	KR_PATH_NOT_READABLE,
	KR_TITLE_NOT_LISTED,       /* in neither kit-allow.txt nor owned.txt, or not in the one this op needs */
	KR_TITLE_RUNNING,          /* S5, N10 */
	KR_GAME_PATCHING_OFF,
	KR_LOADER_OFF,             /* the plugin loader is off (plg:ldr command 2) */
	KR_ALLOW_LIST_BAD,         /* kit-allow.txt refused whole (S7, N6) */
	KR_OWNED_LIST_BAD,         /* owned.txt refused by the fork's owned_parse (N7) */
	KR_MOD_TOO_BIG,            /* N10: the verdict's bound names which */
	KR_CODE_IPS_NOT_OWNED,     /* a listed title's code.ips in K10's build */
	KR_CODE_IPS_NOT_MARKED,    /* K11-L's build: the key and the mark are both needed (S7) */
	KR_ARCHIVE_NOT_ALLOWED,    /* IP-e 4 */
	KR_ARCHIVE_OPEN_FAILED,    /* an FS code that is not one of the two "none" codes (N4, S2) */
	KR_EXTDATA_ID_UNKNOWN,
	KR_PLG_COMMAND_REFUSED,    /* plg:ldr command 3, or any command not on the list */
	KR_PLG_PERSISTENT_REFUSED, /* command 4 with persistent=1 */
	KR_BAD_ARGUMENT,           /* a missing or malformed field, an op out of range, a NULL */
	KR__COUNT
} kitrules_reason;

/* The word for result files ("ok" for KR_OK; "" for a value out of range). */
KITRULES_API const char *kitrules_reason_word(kitrules_reason r);

/* ---- paths ---- */

/* Normalise in (see above) into out (lower case, NUL-terminated). KR_OK or KR_BAD_PATH; a cap too small is
 * KR_BAD_PATH, never a cut path. cap 256 always fits a good path. */
KITRULES_API kitrules_reason kitpath_norm(const char *in, char *out, size_t cap);

/* ---- the two lists ---- */

typedef struct {
	uint64_t id;
	int code_ips;  /* the hand mark after the id (S7) */
} kitallow_entry;

/* Static or global only (about 4 KB). */
typedef struct {
	unsigned count;
	kitallow_entry e[KITALLOW_MAX];
} kitallow;

/* Parse kit-allow.txt (N6, S7): a UTF-8 BOM at the very start, CRLF line ends and lower-case hex are accepted
 * (hex is folded); a line is blank, a "#" comment, or 16 hex digits, optionally ONE space and the word code_ips.
 * Refused whole (KR_ALLOW_LIST_BAD, out emptied, *err_line the 1-based line, 0 when none applies): any other word,
 * a second mark, a bad id, a duplicate id, a NUL byte, more than KITALLOW_MAX lines or KITALLOW_FILE_MAX bytes.
 * err_line may be NULL. A NULL buf with len 0 is an empty file (an empty list). */
KITRULES_API kitrules_reason kitallow_parse(const uint8_t *buf, size_t len, kitallow *out, unsigned *err_line);
KITRULES_API int kitallow_find(const kitallow *a, uint64_t id); /* the index, or -1 */

/* owned.txt through the fork's owned_parse (N7): KR_OK or KR_OWNED_LIST_BAD (out emptied). */
KITRULES_API kitrules_reason kitowned_parse(const uint8_t *buf, size_t len, OwnedList *out);
KITRULES_API int kitowned_has(const OwnedList *o, uint64_t id); /* 1 or 0; NULL owns nothing */

/* A request's title: exactly 16 hex digits, either case. 0 and *id set, or -1. */
KITRULES_API int kittitle_parse(const char *hex16, uint64_t *id);

/* ---- what the kit app knows about the console when it decides ---- */
typedef struct {
	const kitallow *allow;   /* NULL: nothing listed */
	int allow_bad;           /* kit-allow.txt was refused: nothing is listed and the reason says why */
	const OwnedList *owned;  /* NULL: nothing owned */
	const uint64_t *running; /* title ids of the running processes (S5), n_running of them */
	unsigned n_running;
	int loader_on;           /* plg:ldr command 2 said on */
	int game_patching_on;
	int code_ips_build;      /* 0 in K10; K11-L's build sets 1 (a listed title's code.ips needs key and mark) */
} kitenv;

/* ---- file paths. A path is checked here by every op AND by every undo (B1) before any FS call. ---- */

/* Read list: /3ds-mcp/kit and /luma/kit (and below), exactly /luma/mcp/owned.txt and /luma/mcp/kit-allow.txt, and
 * /luma/titles/<listed or owned id> and below. Nothing else under /luma/mcp (key.bin, sense.key, grants.txt, ...). */
KITRULES_API kitrules_reason kitrules_read_ok(const kitenv *env, const char *path);

/* Write (and delete) list: /luma/kit and below (the kit's state, B1); /luma/titles/<id>/locale.txt and
 * /luma/titles/<id>/romfs and below for a listed or owned id; /luma/titles/<id>/code.ips for an owned id (a listed one
 * only in K11-L's build with its mark: KR_CODE_IPS_NOT_OWNED / KR_CODE_IPS_NOT_MARKED); each of the three with the
 * suffix ".kit-tmp" too. Never /3ds-mcp/kit (the inbox: only the request renames below), /cheats, /boot.firm,
 * /luma/config.ini, /luma/mcp, /luma/sysmodules, /luma/plugins, NAND. */
KITRULES_API kitrules_reason kitrules_write_ok(const kitenv *env, const char *path);

/* Folders the kit may create: /luma/kit and below; /luma/titles/<listed or owned id>, its romfs and below.
 * Never /luma/titles itself. */
KITRULES_API kitrules_reason kitrules_mkdir_ok(const kitenv *env, const char *path);

/* A rename is allowed when it is /3ds-mcp/kit/req-<n>.txt to req-<n>.done or req-<n>.stale (same n, no leading
 * zero), or when both ends pass kitrules_write_ok. */
KITRULES_API kitrules_reason kitrules_rename_ok(const kitenv *env, const char *from, const char *to);

/* The target of one staged mod file: rel is relative to the request's `from` folder ("romfs/..." or exactly
 * "code.ips"); out is "/luma/titles/<title>/romfs/..." or ".../code.ips". The title and the file names below
 * romfs keep the case written (Luma's romfs lookup may be case sensitive); "romfs" and "code.ips" are written lower case. KR_BAD_ARGUMENT (title), KR_BAD_PATH (form or length), KR_PATH_NOT_ALLOWED. */
KITRULES_API kitrules_reason kitrules_mod_target(const char *title_hex, const char *rel, char *out, size_t cap);

/* ---- the archive allow table (IP-e 4) ---- */

/* Only ARCHIVE_SDMC, and ARCHIVE_USER_SAVEDATA / ARCHIVE_EXTDATA on SD media with the request's own title
 * (path_title is the title the archive path names, req_title the request's, both non-zero and equal). */
KITRULES_API kitrules_reason kitrules_archive_ok(uint32_t archive_id, int media_sd, uint64_t path_title, uint64_t req_title);

/* The not-found table (N4, S2): after an archive open. A success (bit 31 clear) is OK; exactly 0xC8804478 and
 * 0xC92044FA are NONE (no such save or extdata); every other code is FAILED (-> archive_open_failed). */
#define KITRULES_FS_NOT_FOUND_A 0xC8804478u /* the two codes of the table; the only place they are written */
#define KITRULES_FS_NOT_FOUND_B 0xC92044FAu
typedef enum { KITOPEN_OK = 0, KITOPEN_NONE, KITOPEN_FAILED } kitopen;
KITRULES_API kitopen kitrules_open_result(uint32_t fs_code);
KITRULES_API kitrules_reason kitrules_open_reason(kitopen o); /* FAILED -> KR_ARCHIVE_OPEN_FAILED, else KR_OK */

/* The extdata id (S2): the request's extdata= field when present ("none" -> NONE, 16 hex -> USE, else UNKNOWN),
 * else AM's id when am_ok and non-zero, else UNKNOWN (never NONE, never derived from the title id). *id is set
 * only on USE (0 otherwise). */
typedef enum { KITEXT_USE = 0, KITEXT_NONE, KITEXT_UNKNOWN } kitext;
KITRULES_API kitext kitrules_extdata_decide(const kitreq *rq, int am_ok, uint64_t am_id, uint64_t *id);

/* ---- plg:ldr: command 2 (read the state) and command 4 with persistent=0 only; never command 3 ---- */
KITRULES_API kitrules_reason kitrules_plg_ok(uint32_t command, int persistent);

/* ---- one request ---- */

/* What the glue measured of the staged folder for mod_write (a request's `from`). max_dirs: the most folders
 * below romfs/ of any file. max_rel_len: the longest path below romfs/ (so the full target is
 * KITRULES_MOD_TARGET_PREFIX + max_rel_len). has_code_ips: a file code.ips at the folder's top. */
typedef struct {
	uint32_t files;
	uint32_t max_dirs;
	uint32_t max_rel_len;
	uint64_t total_bytes;
	uint64_t free_bytes;
	int has_code_ips;
} kitmod_scan;

typedef struct {
	kitrules_reason reason;
	const char *bound; /* KR_MOD_TOO_BIG: "files", "depth", "path", "bytes" or "space"; "" otherwise */
} kitverdict;

/* Decide one parsed request. Order: op and title shape, the title's list (owned or listed, or listed only),
 * not running (S5), the op's own gates (game patching, loader), the op's paths, then mod_write's bounds and
 * code.ips. status and undo always pass here (undo checks each seq's title with kitrules_undo_title_ok).
 * scan is read for mod_write only (NULL then is KR_BAD_ARGUMENT). v may be NULL. */
KITRULES_API kitrules_reason kitrules_decide(const kitenv *env, const kitreq *rq, const kitmod_scan *scan, kitverdict *v);

/* An undo never runs on a running title (S5). */
KITRULES_API kitrules_reason kitrules_undo_title_ok(const kitenv *env, uint64_t title);

/* K10-FIX M2: is a process list real enough to trust "this title is not running"? 1 only when no process failed to open
 * or read (open_failed == 0), the list is not empty and it holds the kit's own title id (self). */
KITRULES_API int kitrules_process_list_ok(const uint64_t *ids, unsigned n, unsigned open_failed, uint64_t self);

/* 1 for the ops whose start first undoes open journal entries (write ops and undo, S5); status, the copy-outs,
 * plugin_next and hbldr_target touch nothing. */
KITRULES_API int kitrules_op_undoes_at_start(kitreq_op op);

#endif

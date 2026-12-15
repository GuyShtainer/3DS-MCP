/* SPDX-License-Identifier: GPL-3.0-or-later
 * The kit app's request parser (KIT-PLAN 2.K10, "req-<n>.txt"; K10-0 review S1, S6, S8). Pure C: <stdint.h>, <stddef.h>
 * and <string.h> only, no libctru header (toolkit convention 4), so a host test and K10-3b's ctypes fake build it too.
 *
 * A request is text, at most KITREQ_MAX_FILE bytes, LF lines, printable ASCII only:
 *   line 1  KIT1
 *   then    op=<name>, id=<n> (the file's n), run=<1..16 of [0-9a-z]>, the op's keys, optional ack_unsure=<seq>
 *   last    crc=<8 hex>   (CRC-32 of every byte before that line, the fork's crc32.c)
 * Keys may come in any order. The parser reads only the n bytes it is given (no terminator needed), never aborts and
 * never allocates. On any fault it returns a reason and leaves out->op at KITOP_NONE, so no caller can act on it.
 * The first fault wins, checked in this order: size, bytes, line length, framing (final LF, magic, crc line), the
 * crc itself, then the keys in line order, then the op's own key table. So a bad crc is never hidden by a later
 * unknown key, and a request is refused before anything about its op is believed.
 *
 * What the parser does NOT decide (K10-1b owns it): whether a path lies under the right folder, whether a title is
 * listed or owned, the mod_write bounds, region and language word sets (here: 1 to 16 of [0-9a-z_]).
 */
#ifndef KITREQ_H
#define KITREQ_H

#include <stddef.h>
#include <stdint.h>

#define KITREQ_MAX_FILE 4096u /* bytes of a request file */
#define KITREQ_MAX_LINE 256u  /* bytes of a line, without its LF */
#define KITREQ_RUN_MAX 16u
#define KITREQ_PATH_MAX 255u  /* bytes of a path value (the line limit allows 251) */
#define KITREQ_ARGV_MAX 200u
#define KITREQ_WORD_MAX 16u   /* region, language */

/* The ops, closed list. codes_put is NOT one while K20 is parked (S6): it parses as KITREQ_UNKNOWN_OP. */
/* The shared library (K10-3b's ctypes) exports the three functions below; on Windows that takes dllexport. */
#if defined(KITCORE_BUILD_SHARED) && defined(_WIN32)
#define KITREQ_API __declspec(dllexport)
#else
#define KITREQ_API
#endif

typedef enum {
	KITOP_NONE = 0,
	KITOP_STATUS,
	KITOP_SAVE_OUT,
	KITOP_SAVE_IN,
	KITOP_SAVE_WIPE,
	KITOP_EXT_OUT,
	KITOP_EXT_IN,
	KITOP_PLUGIN_NEXT,
	KITOP_LOCALE,
	KITOP_MOD_WRITE,
	KITOP_UNDO,
	KITOP_HBLDR_TARGET,
	KITOP__COUNT
} kitreq_op;

typedef enum {
	KITREQ_OK = 0,
	KITREQ_EMPTY,          /* no bytes */
	KITREQ_TOO_BIG,        /* over KITREQ_MAX_FILE */
	KITREQ_NUL_BYTE,
	KITREQ_NON_ASCII,      /* a byte of 0x80 or more */
	KITREQ_BAD_BYTE,       /* a control byte other than LF (CR, tab, DEL, ...) */
	KITREQ_LINE_TOO_LONG,
	KITREQ_NO_FINAL_LF,
	KITREQ_BAD_MAGIC,      /* line 1 is not exactly KIT1 */
	KITREQ_CRC_MISSING,    /* the last line is not a crc= line */
	KITREQ_CRC_NOT_LAST,   /* a crc= line that is not the last */
	KITREQ_BAD_CRC_FORMAT, /* not exactly 8 hex digits */
	KITREQ_BAD_CRC,        /* the digits do not match the bytes before the line */
	KITREQ_BAD_LINE,       /* no '=', an empty key or a blank line */
	KITREQ_UNKNOWN_KEY,
	KITREQ_REPEATED_KEY,
	KITREQ_UNKNOWN_OP,
	KITREQ_MISSING_KEY,    /* a key the op needs (op, id and run included) */
	KITREQ_KEY_NOT_ALLOWED,/* a known key the op does not take, or two keys that exclude each other */
	KITREQ_BAD_VALUE,
	KITREQ_ID_MISMATCH,    /* id= differs from the file's n */
	KITREQ__COUNT
} kitreq_reason;

typedef struct {
	kitreq_op op;                    /* KITOP_NONE unless the parse returned KITREQ_OK */
	uint32_t id;                     /* id= */
	char run[KITREQ_RUN_MAX + 1];    /* run=, the run id */
	uint32_t request_crc;            /* the crc= value, the answer's req_crc= */
	int has_ack_unsure;              /* ack_unsure= was present (S8) */
	uint32_t ack_unsure;
	char title[17];                  /* 16 hex, as written */
	char path[KITREQ_PATH_MAX + 1];  /* plugin_next, hbldr_target: absolute, printable, no spaces */
	char from[KITREQ_PATH_MAX + 1];  /* mod_write */
	char argv[KITREQ_ARGV_MAX + 1];  /* hbldr_target: printable ASCII, spaces allowed */
	char region[KITREQ_WORD_MAX + 1];
	char language[KITREQ_WORD_MAX + 1];
	int clear;                       /* locale clear=1 */
	uint32_t seq;                    /* undo seq=<n> */
	int undo_all;                    /* undo seq=all */
	uint32_t copy;                   /* save_in, ext_in */
	char manifest_sha[65];           /* save_in, ext_in: 64 hex, as written */
	int has_extdata;                 /* ext_out, ext_in: extdata= present */
	char extdata[17];                /* 16 hex or "none" */
	int ips_listed;                  /* mod_write ips_listed=1 */
	unsigned err_line;               /* 1-based line of the fault, 0 when none or not tied to a line */
} kitreq;

/* Parse len bytes at buf (not NUL-terminated; NULL with len 0 is "empty"). file_id is the n of the file's name
 * req-<n>.txt. out may be NULL (validate only). */
KITREQ_API kitreq_reason kitreq_parse(const uint8_t *buf, size_t len, uint32_t file_id, kitreq *out);

/* The word the result file's reason= carries for a parse fault ("ok" for none): short, lower case, distinct. */
KITREQ_API const char *kitreq_reason_word(kitreq_reason r);

/* The op's name ("" for KITOP_NONE or out of range). */
KITREQ_API const char *kitreq_op_name(kitreq_op op);

#endif

/* SPDX-License-Identifier: GPL-3.0-or-later
 * The link's journal, /3ds-mcp/link/journal.log (PLAN 6.5, 9.3; PROTOCOL 4.1 and 10), as pure C over plat.h.
 *
 * Line (one per step, single spaces, '\n' at the end):
 *   <line> <boot> <secs> <op_id hex32> <command> <target> <step> <result> [<size> <sha256 hex64>]
 * The two last fields exist only on a `begin` or `replace` line of a file write. In <target> a space is %20 and a
 * percent sign %25. <line>, <boot>, <secs>, <result>, <size> are decimal without leading zeros; hex is lower case.
 * <result> is the error code of PROTOCOL 5 (0 = none), at most 255. The reader is strict: anything else is skipped.
 *
 * Only mcp_work writes it. Rotation at JOURNAL_ROTATE_BYTES into journal.1 (delete the old journal.1, rename the log
 * onto its name); two files are kept. The op ring (the newest 512 ops) lives in memory and answers OP_QUERY.
 */
#ifndef MCP_JOURNAL_H
#define MCP_JOURNAL_H

#include <stddef.h>
#include <stdint.h>

#include "plat.h"

#define JOURNAL_DIR "/3ds-mcp/link"
#define JOURNAL_LOG "/3ds-mcp/link/journal.log"
#define JOURNAL_PREV "/3ds-mcp/link/journal.1"
#define JOURNAL_ROTATE_BYTES 262144u
#define JOURNAL_RING_CAP 512u
#define JOURNAL_LINE_MAX 1024u /* a line with its newline, at most */
#define JOURNAL_COMMAND_MAX 32u
#define JOURNAL_TARGET_MAX PLAT_PATH_MAX

#define JOURNAL_OK 0
#define JOURNAL_E_INVAL (-1) /* a field cannot be written (bad character, too long, empty) */
#define JOURNAL_E_IO (-2)    /* the card refused; nothing counts as written */
#define JOURNAL_E_DUP (-3)   /* a begin whose op id is already in the ring: answer from the ring, never run it again */
#define JOURNAL_E_OWED (-4)  /* a begin refused: the `done` line an earlier sequence owes could not be written first */

typedef enum {
    JSTEP_BEGIN = 0,
    JSTEP_DELETE_OLD,
    JSTEP_REPLACE,
    JSTEP_SWAP,
    JSTEP_COMMIT,
    JSTEP_DONE,
    JSTEP_CANCEL,
    JSTEP_CANCEL_AT_BOOT,
    JSTEP_ARM,       /* LF-1 (PROTOCOL 10 v3.8): APP_LAUNCH, the debug-next context is armed */
    JSTEP_LAUNCH,    /* LF-1: APP_LAUNCH mode 0, the NS call is about to run */
    JSTEP_TERMINATE, /* LF-1: APP_CLOSE, the NS terminate is about to run */
    JSTEP_COUNT
} JournalStep;

typedef struct {
    uint32_t line; /* set by journal_write; filled by the reader */
    uint32_t boot; /* same */
    uint32_t secs; /* console seconds, from the caller */
    uint8_t op_id[16];
    char command[JOURNAL_COMMAND_MAX + 1u];
    char target[JOURNAL_TARGET_MAX + 1u]; /* unescaped */
    JournalStep step;
    uint8_t result;
    int has_file;   /* 1: size and sha are present (begin or replace of a file write only) */
    uint32_t size;
    uint8_t sha[32];
} JournalLine;

/* op states, as PROTOCOL 4.1 numbers them */
#define JOP_NOT_SEEN 0u
#define JOP_STARTED 1u
#define JOP_DONE_OK 2u
#define JOP_DONE_ERR 3u
#define JOP_CANCELLED 4u
#define JOP_UNKNOWN 5u

typedef struct {
    uint8_t id[8]; /* the 8 random bytes of the op id */
    uint32_t line; /* line number of its begin */
    uint8_t state; /* JOP_STARTED .. JOP_CANCELLED */
    uint8_t result;
    uint16_t reserved;
} JournalOp; /* 16 bytes (PLAN says 12: it also needs the begin line, see the hand-back notes) */

/* Static or global ONLY (about 9 KB): never a local, Rosalina's threads have 0x3000 to 0x4000 bytes of stack. */
typedef struct {
    uint32_t boot;             /* this boot's count */
    uint32_t next_line;        /* the number the next line gets */
    uint32_t boot_first_line;  /* first line number of this boot */
    uint32_t ring_oldest_line; /* every op that began at or after this line is in the ring */
    int parse_failed;          /* a kept line was skipped, or the history is gone */
    int unreadable;            /* a kept file could not be read */
    int evicted;               /* the ring has dropped its oldest ops */
    int tail_unknown;          /* the log's size and last byte must be read again before the next write */
    int need_newline;          /* the log does not end in '\n' */
    uint32_t log_size;
    uint32_t log_first_line; /* first line in journal.log (0 = empty) */
    uint32_t ring_start;
    uint32_t ring_count;
    JournalOp ring[JOURNAL_RING_CAP];
    int owed;               /* a `done` line fsseq could not write; written before the next begin (journal_owe_done) */
    JournalLine owed_line;
    char linebuf[JOURNAL_LINE_MAX + 3u]; /* " \n" for a torn tail, then the line */
} Journal;

/* Reads journal.1 then journal.log. Buffers live in the struct so a caller can keep it static. */
typedef struct {
    int stage; /* 0 = journal.1, 1 = journal.log, 2 = finished */
    int open;
    PlatFile f;
    uint64_t off;
    uint8_t chunk[256];
    size_t chunk_len;
    size_t chunk_pos;
    char line[JOURNAL_LINE_MAX + 1u];
    size_t line_len;
    int line_too_long;
    int line_stage; /* the stage the last returned line came from */
} JournalReader;

/* Parse and format. parse: 0 or -1 (strict). format: line number and boot taken from l; returns the length written
 * (with the '\n') into out, or JOURNAL_E_INVAL. */
int journal_parse_line(const char *s, size_t len, JournalLine *out);
int journal_format_line(const JournalLine *l, char *out, size_t cap);

int journal_reader_open(JournalReader *r);
/* 1 = a good line in *out, 2 = a line that did not parse (skipped), 0 = end, negative = card error (reader closed). */
int journal_reader_next(JournalReader *r, JournalLine *out);
void journal_reader_close(JournalReader *r);

/* Reads the kept files and builds the ring. Never fails hard: an unreadable file sets j->unreadable. boot is this
 * boot's count (from /3ds-mcp/link/epoch). Returns JOURNAL_OK. */
int journal_load(Journal *j, uint32_t boot);

/* Records a `done` line that fsseq could not write, so journal_write puts it before the next `begin`. */
void journal_owe_done(Journal *j, const JournalLine *done);

/* Assigns l->line and l->boot, writes the line and flushes it; on success updates the ring and the numbers. On any
 * failure NOTHING counts as written: the ring and the line number are unchanged (a torn tail is skipped by the next
 * reader and by the next write). A caller must refuse a command whose `begin` returns non-zero (ERR JOURNAL).
 * A `begin` whose op id is already in the ring returns JOURNAL_E_DUP without writing (a retried id never runs twice).
 * An owed `done` (journal_owe_done) is written before the next `begin`; if that fails the begin returns
 * JOURNAL_E_OWED. After a flush error whose bytes did land, the line is valid on the card but not in the ring and
 * its number is burned: a retried `begin` of that id then appears twice, and the next load flags it (parse_failed). */
int journal_write(Journal *j, JournalLine *l);

uint32_t journal_current_line(const Journal *j); /* the last line written (0 = none), for STATUS */
int journal_op_id_ok(const Journal *j, const uint8_t op_id[16]); /* 0 when the id is ahead (BAD_OP_ID) */
/* From memory only (PROTOCOL 4.1): JOP_NOT_SEEN .. JOP_UNKNOWN. The pending list (state 6) is the caller's. If the op
 * is in the ring, *result gets its result code (may be NULL). */
unsigned journal_query(const Journal *j, const uint8_t op_id[16], uint8_t *result);

#endif

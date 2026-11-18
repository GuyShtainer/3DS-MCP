/* SPDX-License-Identifier: GPL-3.0-or-later
 * Strict parsers and writers for the small state files the fork reads back (PLAN 9.1, N-10):
 *   /luma/mcp/owned.txt        "<16 hex title id> <version> <size>\n" lines then "end = 1\n", at most 256 lines (PLAN 7.3)
 *   /luma/mcp/grants.txt       "<folder path>\n" lines then "end = 1\n", at most 16 lines (PLAN 6.3a)
 *   /3ds-mcp/link/epoch        "<boot count> <64 hex pool>\n", exactly one line (PLAN 6.5, 9.1)
 * Every parser fails closed: on any violation it returns -1 and leaves an empty list (nothing owned, nothing
 * granted, boot count 0 and an all-zero pool, so the caller treats the epoch as unreadable). Violations: a byte
 * outside the form, a line without its newline (a CR is not tolerated here: the fork wrote the file), a blank
 * line, a number with a sign or a leading zero, upper-case hex, an overflow, a duplicate, too many lines, a file
 * over its size cap. owned.txt and grants.txt end with the line "end = 1" (PLAN 6.2a), so an empty list is a file
 * holding only that line and a torn or empty file is refused, never read as an empty list; a file without it is
 * refused. An empty file is an invalid epoch as well.
 * The parsers check the syntax. Whether an owned id is an SD application, or a granted folder is allowed, is the
 * policy layer's question.
 */
#ifndef MCP_LISTS_H
#define MCP_LISTS_H

#include <stddef.h>
#include <stdint.h>

#define LISTS_MAX_OWNED 256u
#define LISTS_MAX_GRANTS 16u
#define LISTS_PATH_MAX 255u
#define LISTS_END_LINE "end = 1\n" /* last line of owned.txt and grants.txt (PLAN 6.2a); pass "end = 1" to fsseq */
#define LISTS_END_LINE_LEN 8u
#define LISTS_OWNED_FILE_MAX (LISTS_MAX_OWNED * 44u + LISTS_END_LINE_LEN) /* 16 + 1 + 5 + 1 + 20 + newline */
#define LISTS_GRANTS_FILE_MAX (LISTS_MAX_GRANTS * (LISTS_PATH_MAX + 1u) + LISTS_END_LINE_LEN)
#define LISTS_EPOCH_POOL_LEN 32u
#define LISTS_EPOCH_FILE_MAX 76u /* 10 + 1 + 64 + newline */

typedef struct {
    uint64_t id;
    uint16_t version;
    uint64_t size;
} OwnedEntry;

/* Static or global ONLY (about 6 KB): never a local, Rosalina's threads have 0x3000 to 0x4000 bytes of stack. */
typedef struct {
    uint16_t count;
    OwnedEntry e[LISTS_MAX_OWNED];
} OwnedList;

/* Static or global ONLY (about 4 KB), like OwnedList. */
typedef struct {
    uint16_t count;
    char path[LISTS_MAX_GRANTS][LISTS_PATH_MAX + 1u]; /* NUL-terminated */
} GrantList;

typedef struct {
    uint32_t boot_count;
    uint8_t pool[LISTS_EPOCH_POOL_LEN];
} EpochRec;

/* Parse. Return 0 (list filled) or -1 (list emptied). data may be NULL only when len is 0 (which is then refused). */
int owned_parse(const uint8_t *data, size_t len, OwnedList *out);
int grants_parse(const uint8_t *data, size_t len, GrantList *out);
int epoch_parse(const uint8_t *data, size_t len, EpochRec *out);

/* Write in the same form. Return 0 and set *written, or -1 when cap is too small or the list holds something
 * the parser would refuse (a duplicate, a bad path, too many entries). No NUL is written. */
int owned_format(const OwnedList *l, char *out, size_t cap, size_t *written);
int grants_format(const GrantList *l, char *out, size_t cap, size_t *written);
int epoch_format(const EpochRec *r, char *out, size_t cap, size_t *written);

/* 1 when path is a syntactically valid granted-folder path: starts with '/', 2 to 255 bytes of printable ASCII
 * without \ : * ? " < > |, no trailing '/', no empty component, no component "." or "..". */
int grants_path_ok(const char *path);

#endif

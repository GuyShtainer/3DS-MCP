/* SPDX-License-Identifier: GPL-3.0-or-later
 * /luma/mcp/mcp.ini (PLAN 8.2, 9.1): strict parser and writer. Pure C, no heap, no I/O: the caller reads the
 * file and says whether it was there.
 *
 * Form: lines "key = value" ended by a newline (a CR before it is tolerated). Blank lines and lines starting
 * with '#' are skipped. Bytes outside 0x20..0x7E (other than the line ends) make the file damaged. The last
 * line that is not blank or a comment must be "end = 1"; a file without it, with anything after it, with a
 * final line that has no newline, a known key twice, a bad value, a line longer than 512 bytes or a file longer
 * than 4,096 bytes is damaged. An unknown key with a well-formed line is ignored.
 *
 * Three outcomes (PLAN 8.2): MISSING (the shipped defaults), WHOLE (the file's values; a key it does not have
 * keeps its shipped default), DAMAGED (the link off and every allow_* off: a broken file never widens what is
 * allowed).
 */
#ifndef MCP_INI_H
#define MCP_INI_H

#include <stddef.h>
#include <stdint.h>

#define INI_MAX_FILE 4096u
#define INI_MAX_LINE 512u
#define INI_MAX_PROTECT 16u
#define INI_PORT_MIN 1024u
#define INI_PORT_MAX 65535u
#define INI_FPS_MAX 60u
#define INI_FLOOR_KB_MIN 128u
#define INI_FLOOR_KB_MAX 32768u
#define INI_HELD_KB_MAX 65536u /* held_cap_kb: 0 = no cap (the default); the most a setting may ask for is 64 MB */

typedef enum { INI_DELETE_OWN = 0, INI_DELETE_ANY = 1, INI_DELETE_OFF = 2 } IniDelete;
typedef enum { INI_MISSING = 0, INI_WHOLE = 1, INI_DAMAGED = 2 } IniOutcome;

typedef struct {
    uint8_t enabled;
    uint16_t port;
    uint8_t allow_write;
    uint8_t allow_install;
    uint8_t allow_delete; /* IniDelete */
    uint8_t allow_launch; /* IniDelete (LF-1): who may be launched by APP_LAUNCH (APP_CLOSE is always refused since LF-CLOSE, without MCP_APP_CLOSE; with it, this also decides who may be closed); default any (G2) */
#ifdef MCP_AUTO_UPDATE
    uint8_t auto_update; /* 0/1: may the module fetch and apply its own update; default 0 (AU1b); with the switch off the key is an ignored unknown key */
#endif
    uint8_t protect_count;
    uint64_t protect[INI_MAX_PROTECT]; /* title ids */
    uint8_t stream_quality;            /* 0..3 */
    uint8_t stream_fps;                /* 1..INI_FPS_MAX */
    uint32_t sys_floor_kb;
    uint32_t held_cap_kb; /* the total-held cap in KB; 0 = none (PLAN 2.4); from M2-1 the glue passes it to CmdCtx.held_cap */
} McpIni;

/* The shipped defaults: enabled 0, port 4960, write and install allowed, delete "own", no protect ids of its own (the
 * built-in protect floor, TITLE_BUILTIN_PROTECT_FBI in cmd_title.h, applies in addition to the ini's ids), quality 2, 10 fps, floor 1,024 KB. */
void ini_defaults(McpIni *c);

/* The damaged state: link off, allow_write 0, allow_install 0, delete off, launch off, no protect ids, other fields default. */
void ini_deny_all(McpIni *c);

/* Parse. present = 0 means the file does not exist (data may then be NULL). Always fills *out (defaults for
 * MISSING, the deny-all state for DAMAGED). A NULL out is not allowed: returns INI_DAMAGED. */
IniOutcome ini_load(const uint8_t *data, size_t len, int present, McpIni *out);

/* Write c in the form above, ending with "end = 1\n". Returns 0 and sets *written, or -1 when cap is too small
 * or c holds a value ini_load would refuse. No NUL is written. */
int ini_format(const McpIni *c, char *out, size_t cap, size_t *written);

#endif

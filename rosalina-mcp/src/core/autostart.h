/* SPDX-License-Identifier: GPL-3.0-or-later
 * The start-up decisions of PLAN 4.1, 3.3 and 3.4 as pure functions: the L+Y read over the whole 5 s start delay (E3), what
 * to do with the ini, the self-check, the boot marker and the escape order (E2), the marker's 10 s rule, and the boot.log
 * line. No clock, no file and no OS call here: the glue (src/glue/mcp_work.c, mcp_main.c) feeds the numbers in. Pure C, no heap.
 */
#ifndef MCP_AUTOSTART_H
#define MCP_AUTOSTART_H

#include <stddef.h>
#include <stdint.h>

#include "ini.h"

#define AUTO_KEY_L 0x200u /* HID_PAD bits (Luma's menu.h: REG32(0x10146000) ^ 0xFFF): L is bit 9, Y is bit 11 */
#define AUTO_KEY_Y 0x800u
#define AUTO_DELAY_MS 5000u        /* PLAN 4.1 step 2 */
#define AUTO_MARKER_HOLD_MS 10000u /* PLAN 3.3 E2 */
#define AUTO_MARKER_CAP_MS 120000u /* no READY in this long: the marker goes anyway (no Wi-Fi is not a crash) */

/* ---- the 5 s start delay with the pad read the whole time (E3) ---- */
typedef struct {
    uint32_t start_ms;
    int ly_seen;  /* L and Y were both down in one sample at any moment so far */
    int samples;  /* how many samples were fed (for the tests and the boot.log line) */
} AutoDelay;

void autodelay_init(AutoDelay *d, uint32_t now_ms);
/* One pad sample (keys = the HID_PAD bits). Returns 1 once AUTO_DELAY_MS have passed since init; the sample just fed always
 * counts, so a press in the very last poll is seen. A NULL d returns 1 (the glue then goes on rather than waits for ever). */
int autodelay_step(AutoDelay *d, uint32_t now_ms, uint32_t keys);

/* ---- the self-check of PLAN 3.4 ---- */
typedef enum { AUTO_SELF_OK = 0, AUTO_SELF_VERSION, AUTO_SELF_OLD3DS } AutoSelf;
/* version = svcGetSystemInfo(0x10000, 0) ((major << 24) | (minor << 16) | (build << 8)), commit = (0x10000, 1),
 * family = (0x10000, 0x201) (0 = Old 3DS). The build's own base is MCP_LUMA_* of session.h, passed in by the caller. */
AutoSelf auto_selfcheck(uint32_t version, uint32_t commit, int64_t family, uint32_t base_version, uint32_t base_commit);

/* ---- the escape order of PLAN 3.3 ---- */
typedef enum {
    AUTO_WHY_RUN = 0,     /* start the link now */
    AUTO_WHY_INERT,       /* the self-check failed: no MCP services at all (3.4) */
    AUTO_WHY_INI_DAMAGED, /* mcp.ini is there and does not parse: the link stays off (8.2) */
    AUTO_WHY_OFF,         /* enabled = 0 (or no file): nothing to do */
    AUTO_WHY_LY,          /* E3: L+Y was held in the delay: skipped this boot */
    AUTO_WHY_MARKER       /* E2: the boot marker is there: the last start did not finish; A = try again */
} AutoWhy;

typedef struct {
    int inert;           /* auto_selfcheck gave something other than AUTO_SELF_OK */
    IniOutcome ini;      /* ini_load's outcome */
    int enabled;         /* McpIni.enabled (only read when ini is WHOLE or MISSING) */
    int marker_present;
    int ly_seen;
} AutoIn;

/* Order: inert, damaged ini, enabled = 0, L+Y, marker. L+Y comes before the marker: the user's press of this boot wins and
 * the marker stays for the next boot. Anything but AUTO_WHY_RUN skips both the autostart and the start-up recovery. */
AutoWhy auto_decide(const AutoIn *in);

/* ---- what the ini sets for the link (PLAN 8.2, 2.4) ---- */
typedef struct {
    uint16_t port;
    uint8_t perm_bits;       /* STATUS byte 108: bit 0 allow_write, bit 1 allow_install */
    uint8_t delete_setting;  /* STATUS byte 109: 0 off, 1 own, 2 any (note: not IniDelete's order) */
    uint8_t launch_setting;  /* LF-1: allow_launch in the same order: 0 off, 1 own, 2 any */
    uint32_t floor_bytes;    /* sys_floor_kb in bytes, never under floor_min (the 8 MB build constant: a value under it is ignored) */
    uint32_t held_cap_bytes; /* held_cap_kb in bytes; 0 = no cap beyond the floor */
} AutoCfg;
/* Always fills *out. A NULL cfg gives the deny-all values; a NULL out does nothing. */
void auto_cfg(const McpIni *cfg, uint32_t floor_min_bytes, AutoCfg *out);

/* ---- the marker's rule (PLAN 3.3 E2) ---- */
/* The marker is deleted AUTO_MARKER_HOLD_MS after the later of its own create call returning (created_ms) and the link being
 * up (up_ms, 0 = not up yet), so a slow SD cannot shorten the 10 s. Wrap-safe. */
int auto_marker_due(uint32_t created_ms, uint32_t up_ms, uint32_t now_ms);

typedef enum { AUTO_MARK_KEEP = 0, AUTO_MARK_DELETE_UP, AUTO_MARK_DELETE_CAP } AutoMarkAct;
/* up_ms != 0 and auto_marker_due: DELETE_UP. up_ms == 0 and AUTO_MARKER_CAP_MS since created_ms: DELETE_CAP. Else KEEP. Wrap-safe. */
AutoMarkAct auto_marker_act(uint32_t created_ms, uint32_t up_ms, uint32_t now_ms);

/* ---- boot.log ---- */
/* "b=<boot> t=<ms> <name> <value>\n" with value in decimal (hex = 0) or "0x<hex>" (hex = 1). name: 1 to 40 characters of
 * 0x21..0x7E or space. Returns the length written (no NUL), or 0 when the arguments are bad or cap is too small (cap >= 96
 * is enough). */
size_t bootlog_step(char *out, size_t cap, uint32_t boot, uint32_t t_ms, const char *name, uint32_t value, int hex);

#endif

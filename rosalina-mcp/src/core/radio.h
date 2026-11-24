/* SPDX-License-Identifier: GPL-3.0-or-later
 * Wireless off on request (WIRELESS-OFF.md section 26): the build switches and the constants the core, the page and the
 * tests share. MCP_RADIO is defined only when the build names it (-DMCP_RADIO, as for every other MCP_* switch): every console
 * set leaves it out (WO-2 turns it on), the host build defines it. Everything radio-related in the core sits under
 * `#ifdef MCP_RADIO`, so a build without it has no radio code change. (A few inert fields of page.h are not guarded; they
 * do not move any size.)
 */
#ifndef MCP_RADIO_H
#define MCP_RADIO_H

#include <stdint.h>

/* MCP_RADIO_UNDER_LOCK, when defined: something else (a tool that holds the network on purpose) is allowed to hold input or the debugger or minisoc during an off:
 * accept checks 5 and the "network still held" check of the post are then skipped. Undefined = they refuse (the shipped value). */

#define RADIO_SECONDS_MIN 10u
#define RADIO_SECONDS_MAX 1209600u /* 14 days */
/* BUSY details of RADIO_OFF (PROTOCOL.md 4) and the IO details of its `done` line */
#define RADIO_BUSY_JOB 0x1D01u
#define RADIO_BUSY_OFF 0x1D02u
#define RADIO_BUSY_HAND 0x1D03u
#define RADIO_BUSY_FORCED 0x1D05u
#define RADIO_IO_HELD 0x1D04u     /* a service the link armed is still on, or minisoc is still held */
#define RADIO_IO_PARK 0x1D06u     /* the network did not park within 3 s */
#define RADIO_IO_NOT_SEEN 0x1D07u /* the off was not confirmed */

/* The radio note /3ds-mcp/link/radio-note: u32 magic, u32 boot count, u32 seconds, u32 0 (all little-endian). */
#define RADIO_NOTE_PATH "/3ds-mcp/link/radio-note"
#define RADIO_NOTE_LEN 16u
#define RADIO_NOTE_MAGIC 0x464F4452u /* "RDOF" */

/* The phases the plat reports (PlatRadioState.phase). IDLE is the only one that lets a new off in. */
enum {
    RADIO_PH_IDLE = 0,
    RADIO_PH_OFF_PENDING,
    RADIO_PH_OFF,
    RADIO_PH_ON_CONFIRM,
    RADIO_PH_ON_RETRY,
    RADIO_PH_ASSOC,
    RADIO_PH_SETTLE,
    RADIO_PH_BOOT_ON,
    RADIO_PH_SELFTEST4 /* the debug SELFTEST 4 holds the radio: counts as an off in force */
};

/* STATUS byte 130 */
enum {
    RADIO_END_NONE = 0,
    RADIO_END_TIMER = 1,
    RADIO_END_HAND = 2,
    RADIO_END_PAGE = 3,
    RADIO_END_NOT_CONFIRMED = 4,
    RADIO_END_REBOOT = 5,
    RADIO_END_HANDOFF = 6, /* reserved for WO-4 */
    RADIO_END_HELD = 7,
    RADIO_END_PARK = 8,
    RADIO_END_NOTE = 9
};

/* L4 (plan review B2): the core's wait for the plat's verdict is bounded. The backstop is the op's own seconds plus the plat's longest
 * legal path after them: the 3 s park, the 5 s confirm window, a 15 s tick gap and a 5 s margin. Past it the `done` line carries
 * RADIO_RESULT_UNKNOWN (not an MCP_E_ code: the verdict never came; the tool answers UNKNOWN, which latches), unless the plat never
 * ran the off at all (phase IDLE): then MCP_E_IO. */
#define RADIO_BACKSTOP_EXTRA_MS (3000u + 5000u + 15000u + 5000u)
#define RADIO_RESULT_UNKNOWN 0xFEu

/* PlatRadioState.done */
enum { RADIO_DONE_PENDING = 0, RADIO_DONE_OK = 1, RADIO_DONE_FAILED = 2 };

#endif

/* SPDX-License-Identifier: GPL-3.0-or-later
 * LF-1: launching an SD application, and (since LF-CLOSE) refusing to close one, without MCP_APP_CLOSE (LAUNCH-FIX-PLAN rev 2, 4.1 and 4.2; PROTOCOL.md 4, 5, 7, 10, 11). Pure C over
 * plat.h (the plat_app_* calls). Both frames are control-role S commands: every payload starts with the 16 byte op id.
 *
 *   APP_LAUNCH 0x44  op_id(16), u64 title id @16, u8 media @24 (1 = SD), u8 mode @25 (0 NS launch, 1 wait for another's launch),
 *                    u8 flags @26 (bit 0 catch), u8 pad @27, u32 ns launch flags @28, u16 wait_ms @32 (1000..30000), u16 pad @34
 *                    -> OK u8 caught, u32 pid, u32 PM launch flags, u32 NS result, u16 waited_ms (15 bytes).
 *                    mode 2 (front; flags and ns flags 0; capability bit 18): the title is checked as installed, HOME's note
 *                    is stored and read back, OK (15 zero bytes), then the console restarts and HOME opens the title in front.
 *   APP_CLOSE  0x45  op_id(16), u64 title id @16 -> without MCP_APP_CLOSE: always ERR POLICY detail 0x4504 (the app is closed from HOME); the old OK reply (10 bytes) is then never sent. With it: begin, terminate, done.
 *
 * Journal: both are `defer` entries (CmdPend.defer): cmd.c writes no line for them, this file writes them (target = the 16 hex
 * digits of the title id): APP_LAUNCH begin, arm (catch only), launch (mode 0 only), done. APP_CLOSE writes no journal line without MCP_APP_CLOSE (refused before begin); with it: begin, terminate, done.
 * Every refusal of PROTOCOL 4.2 comes BEFORE `begin`: it leaves the journal exactly as it was. A refusal after `begin` (arm, NS,
 * wait) ends with a `done` line that carries the error code.
 *
 * Threads: cmd_app_dispatch and cmd_app_session_gone run on mcp_net; cmd_exec_app, cmd_app_tick and cmd_app_req_free on mcp_work.
 * The wait of APP_LAUNCH runs on the worker and never holds plat_lock.
 */
#ifndef MCP_CMD_APP_H
#define MCP_CMD_APP_H

#include <stdint.h>

#include "cmd.h"

#define APP_WAIT_MIN_MS 1000u
#define APP_WAIT_MAX_MS 30000u
#define APP_DEADLINE_MS 15000u /* a caught context no client took is released after this (LAUNCH-FIX-PLAN 4.3 step 7) */
#define APP_TEST_ID 0x000400000F3DE700ull /* the built-in test app: `own` counts it as ours without an install */
#define APP_BUSY_ARMED 0x4401u
#define APP_BUSY_NOCTX 0x4402u
#define APP_BUSY_PORT 0x4403u
#define APP_BUSY_JOB 0x4404u
#define APP_BUSY_DISARM 0x4405u /* LF-6b: the disarm task did not end in 2 s; the arm may still stand (the real code is in the journal) */
#define APP_NOT_FOUND 0x4501u
#define APP_IO_GONE 0x4502u /* reserved since LF-7a: never sent, never reused */
#define APP_IO_ORDERED 0x4503u /* sent only with MCP_APP_CLOSE (LF-7a: the APT close order was accepted and the app was not gone in 5 s); otherwise reserved, never sent, never reused */
#define APP_REFUSE_HOME 0x4504u /* closes are refused: close the app from HOME (LAUNCH-FIX-PLAN 4.4); without MCP_APP_CLOSE every APP_CLOSE gets it */
#define APP_IO_NOTE 0x4505u      /* mode 2: HOME's note was not stored or did not read back the same; it was zeroed, nothing restarts */
#define APP_IO_NOTE_LEFT 0x4506u /* mode 2: as 0x4505, and zeroing it failed too: a later restart may open the title */
#define APP_MODE_LAUNCH 0u
#define APP_MODE_WAIT 1u
#define APP_MODE_FRONT 2u /* HOME's note, then one restart: capability bit 18 */
#define APP_LAUNCH_LEN 36u
#define APP_CLOSE_LEN 24u
#define APP_LAUNCH_REPLY 15u
#define APP_CLOSE_REPLY 10u /* sent only with MCP_APP_CLOSE; otherwise reserved, never sent, never reused */

#ifdef MCP_LAUNCH

int cmd_app_is_type(uint8_t type);
const char *cmd_app_name(uint8_t type);
int cmd_app_dispatch(Session *s, const ProtoHeader *h, const uint8_t *pl);
int cmd_exec_app(CmdCtx *c, CmdPend *p);
void cmd_app_req_free(CmdCtx *c, const CmdPend *p);
void cmd_post_app(CmdCtx *c, CmdPend *p);        /* mode 2: restart after the OK */
void cmd_app_undelivered(CmdCtx *c, const CmdPend *p); /* mode 2: the OK was never delivered */
void cmd_app_session_gone(CmdCtx *c, uint32_t serial);
void cmd_app_tick(CmdCtx *c);
/* Sets or clears capability bit 15 from plat_app_available(); the glue calls it at link start, the fake with --app. */
void cmd_app_init(CmdCtx *c);

#else /* no MCP_LAUNCH: the two frames are unknown types (UNSUPPORTED), nothing else of this file exists */

static inline int cmd_app_is_type(uint8_t type) { (void)type; return 0; }
static inline const char *cmd_app_name(uint8_t type) { (void)type; return "?"; }
static inline int cmd_app_dispatch(Session *s, const ProtoHeader *h, const uint8_t *pl) { (void)s; (void)h; (void)pl; return 1; }
static inline int cmd_exec_app(CmdCtx *c, CmdPend *p) { (void)c; (void)p; return 0; }
static inline void cmd_app_req_free(CmdCtx *c, const CmdPend *p) { (void)c; (void)p; }
static inline void cmd_post_app(CmdCtx *c, CmdPend *p) { (void)c; (void)p; }
static inline void cmd_app_undelivered(CmdCtx *c, const CmdPend *p) { (void)c; (void)p; }
static inline void cmd_app_session_gone(CmdCtx *c, uint32_t serial) { (void)c; (void)serial; }
static inline void cmd_app_tick(CmdCtx *c) { (void)c; }
static inline void cmd_app_init(CmdCtx *c) { (void)c; }

#endif /* MCP_LAUNCH */

#endif

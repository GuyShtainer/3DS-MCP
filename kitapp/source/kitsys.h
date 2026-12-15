/* SPDX-License-Identifier: GPL-3.0-or-later
 * The console services the kit app reaches (K10-2b), each a thin hand-written IPC call (KIT-PLAN IP-e 4, K10-0 review S4, S5):
 *   cfg:u  the console tag, by srvGetServiceHandle (never cfguInit: it tries cfg:i and cfg:s first and links their names)
 *   am:u   GetTitleExtDataId and GetTitleInfo, by srvGetServiceHandle (never the libctru AM init call: it tries the two wider AM services first)
 *   the process svcs (GetProcessList, OpenProcess, GetProcessInfo, CloseHandle) for the "not running" check
 *   svcGetSystemInfo for Luma's game-patching config bit
 *   plg:ldr commands 2 and 4 (persistent=0) and hb:ldr commands 2 and 3: global ports, reached by svcConnectToPort
 * Every function returns 0 or the console's result code (non-zero is a failure). Nothing here decides a rule.
 */
#ifndef KITSYS_H
#define KITSYS_H

#include <stddef.h>
#include <stdint.h>

#define KITSYS_MAX_PROCS 96u

/* The console tag: 16 lower-case hex digits and a NUL (cfg:u command 0x3 with the kit's fixed salt). */
uint32_t kitsys_console_tag(char out[17]);

/* AM_GetTitleExtDataId on the SD media: 16 hex digits into out, "" for an id of 0. */
uint32_t kitsys_am_extdata_id(uint64_t title, char out[17]);

/* AM_GetTitleInfo of one SD title: its installed version and size. */
uint32_t kitsys_am_title_info(uint64_t title, uint16_t *version, uint64_t *size);

/* The title ids of every process the kernel lists that Luma lets us read; *n of at most cap. A failure of the list call itself is
 * an error (the check cannot be made); a process that cannot be opened or read is left out. */
uint32_t kitsys_running(uint64_t *ids, unsigned cap, unsigned *n);

/* 1 when Luma's game patching is on (kext present and config bit 2 set), else 0 (also on any failure: fail closed). */
int kitsys_game_patching(void);

/* plg:ldr command 2: *on is 1 when the plugin loader is enabled. */
uint32_t kitsys_plg_enabled(int *on);

/* plg:ldr command 4 with persistent=0, strategy 0: the next load of the title whose low id is given uses this plugin file. */
uint32_t kitsys_plg_next(uint32_t low_title, const char *path);

/* hb:ldr commands 2 and 3: the homebrew loader's next target (an absolute card path) and argv (space separated, may be ""). */
uint32_t kitsys_hb_target(const char *path, const char *argv);

#endif

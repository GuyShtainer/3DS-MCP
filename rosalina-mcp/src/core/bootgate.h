/* SPDX-License-Identifier: GPL-3.0-or-later
 * The frozen start gate (AUTO-UPDATE-PLAN 4.2, AU3a): the 5 s start delay with the L+Y read and the self-check, moved word for
 * word out of autostart.h so that a frozen file need not include ini.h (cold, changes often). FROZEN CODE: no ini.h, no
 * libctru, no clock, no file; <stdint.h> only. The bodies are in bootgate.c, built only with MCP_AUTO_UPDATE; without it
 * autostart.c still holds them (the release stays byte for byte the same).
 */
#ifndef MCP_BOOTGATE_H
#define MCP_BOOTGATE_H

#include <stdint.h>

#define AUTO_KEY_L 0x200u /* HID_PAD bits (Luma's menu.h: REG32(0x10146000) ^ 0xFFF): L is bit 9, Y is bit 11 */
#define AUTO_KEY_Y 0x800u
#define AUTO_DELAY_MS 5000u        /* PLAN 4.1 step 2 */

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

#endif

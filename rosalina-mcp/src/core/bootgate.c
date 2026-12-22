/* SPDX-License-Identifier: GPL-3.0-or-later
 * The frozen start gate, see bootgate.h. Whole inside MCP_AUTO_UPDATE: without it autostart.c holds these bodies.
 */
#include "bootgate.h" /* declarations only: keeps the file a non-empty translation unit without MCP_AUTO_UPDATE, as trial.c does */

#ifdef MCP_AUTO_UPDATE

#include <stddef.h> /* NULL */

void autodelay_init(AutoDelay *d, uint32_t now_ms)
{
    if (d == NULL) {
        return;
    }
    d->start_ms = now_ms;
    d->ly_seen = 0;
    d->samples = 0;
}

int autodelay_step(AutoDelay *d, uint32_t now_ms, uint32_t keys)
{
    if (d == NULL) {
        return 1;
    }
    if ((keys & (AUTO_KEY_L | AUTO_KEY_Y)) == (AUTO_KEY_L | AUTO_KEY_Y)) {
        d->ly_seen = 1; /* sticky: a press at any moment of the delay counts */
    }
    if (d->samples < 0x7FFFFFFF) {
        d->samples++;
    }
    return (uint32_t)(now_ms - d->start_ms) >= AUTO_DELAY_MS;
}

#ifdef MCP_OLD3DS_OK
const char mcp_tag_old3ds_ok[] = "O3"; /* read by auto_selfcheck: in the ELF exactly when MCP_OLD3DS_OK is (MULTI-CONSOLE 5.1) */
#endif

AutoSelf auto_selfcheck(uint32_t version, uint32_t commit, int64_t family, uint32_t base_version, uint32_t base_commit)
{
#ifdef MCP_OLD3DS_OK
    (void)family; /* the Old consoles set takes every family on to the version tests */
    (void)*(const volatile char *)mcp_tag_old3ds_ok; /* the tag is in the ELF exactly when the switch is */
#else
    if (family == 0) {
        return AUTO_SELF_OLD3DS;
    }
#endif
    if (version != base_version || commit != base_commit) {
        return AUTO_SELF_VERSION;
    }
    return AUTO_SELF_OK;
}

#endif /* MCP_AUTO_UPDATE */

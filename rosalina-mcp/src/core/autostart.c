/* SPDX-License-Identifier: GPL-3.0-or-later
 * The start-up decisions, see autostart.h.
 */
#include "small.h"
#include "autostart.h"

#include <string.h>

#ifndef MCP_AUTO_UPDATE /* with it, bootgate.c holds these bodies (AU3a) */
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

AutoWhy auto_decide(const AutoIn *in)
{
    if (in == NULL) {
        return AUTO_WHY_INERT; /* no input: do nothing */
    }
    if (in->inert) {
        return AUTO_WHY_INERT;
    }
    if (in->ini == INI_DAMAGED) {
        return AUTO_WHY_INI_DAMAGED;
    }
    if (!in->enabled) {
        return AUTO_WHY_OFF;
    }
    if (in->ly_seen) {
        return AUTO_WHY_LY;
    }
    if (in->marker_present) {
        return AUTO_WHY_MARKER;
    }
    return AUTO_WHY_RUN;
}

void auto_cfg(const McpIni *cfg, uint32_t floor_min_bytes, AutoCfg *out)
{
    McpIni deny;
    uint64_t floor;
    if (out == NULL) {
        return;
    }
    if (cfg == NULL) {
        ini_deny_all(&deny);
        cfg = &deny;
    }
    out->port = cfg->port;
    out->perm_bits = (uint8_t)((cfg->allow_write ? 1u : 0u) | (cfg->allow_install ? 2u : 0u));
    out->delete_setting = cfg->allow_delete == INI_DELETE_ANY ? 2u : (cfg->allow_delete == INI_DELETE_OWN ? 1u : 0u);
    out->launch_setting = cfg->allow_launch == INI_DELETE_ANY ? 2u : (cfg->allow_launch == INI_DELETE_OWN ? 1u : 0u);
    floor = (uint64_t)cfg->sys_floor_kb * 1024u;
    out->floor_bytes = floor < floor_min_bytes ? floor_min_bytes : (uint32_t)floor;
    out->held_cap_bytes = cfg->held_cap_kb * 1024u; /* held_cap_kb <= 65536 by the parser: no overflow */
}

int auto_marker_due(uint32_t created_ms, uint32_t up_ms, uint32_t now_ms)
{
    uint32_t base;
    if (up_ms == 0u) {
        return 0;
    }
    base = ((int32_t)(up_ms - created_ms) > 0) ? up_ms : created_ms;
    return (uint32_t)(now_ms - base) >= AUTO_MARKER_HOLD_MS;
}

AutoMarkAct auto_marker_act(uint32_t created_ms, uint32_t up_ms, uint32_t now_ms)
{
    if (up_ms != 0u) {
        return auto_marker_due(created_ms, up_ms, now_ms) ? AUTO_MARK_DELETE_UP : AUTO_MARK_KEEP;
    }
    return (uint32_t)(now_ms - created_ms) >= AUTO_MARKER_CAP_MS ? AUTO_MARK_DELETE_CAP : AUTO_MARK_KEEP;
}

static size_t put_num(char *out, size_t at, size_t cap, uint32_t v, int hex)
{
    char tmp[11];
    size_t n = 0;
    uint32_t base = hex ? 16u : 10u;
    if (hex) {
        if (at + 2u > cap) {
            return 0;
        }
        out[at++] = '0';
        out[at++] = 'x';
    }
    do { /* bounded: 10 digits at most */
        uint32_t d = v % base;
        tmp[n++] = (char)(d < 10u ? '0' + d : 'a' + (d - 10u));
        v /= base;
    } while (v != 0u);
    if (at + n > cap) {
        return 0;
    }
    while (n > 0u) {
        out[at++] = tmp[--n];
    }
    return at;
}

size_t bootlog_step(char *out, size_t cap, uint32_t boot, uint32_t t_ms, const char *name, uint32_t value, int hex)
{
    size_t at = 0;
    size_t nn;
    if (out == NULL || name == NULL) {
        return 0;
    }
    nn = strlen(name);
    if (nn == 0u || nn > 40u || cap < 96u) {
        return 0;
    }
    for (size_t i = 0; i < nn; i++) {
        if ((uint8_t)name[i] < 0x20u || (uint8_t)name[i] > 0x7Eu) {
            return 0;
        }
    }
    out[at++] = 'b';
    out[at++] = '=';
    at = put_num(out, at, cap, boot, 0);
    if (at == 0u || at + 3u > cap) {
        return 0;
    }
    out[at++] = ' ';
    out[at++] = 't';
    out[at++] = '=';
    at = put_num(out, at, cap, t_ms, 0);
    if (at == 0u) {
        return 0;
    }
    out[at++] = ' ';
    memcpy(out + at, name, nn);
    at += nn;
    out[at++] = ' ';
    at = put_num(out, at, cap, value, hex ? 1 : 0);
    if (at == 0u || at + 1u > cap) {
        return 0;
    }
    out[at++] = '\n';
    return at;
}

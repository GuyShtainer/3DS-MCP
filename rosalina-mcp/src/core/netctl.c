/* SPDX-License-Identifier: GPL-3.0-or-later
 * See netctl.h.
 */
#include "small.h"
#include "netctl.h"

#include <stddef.h>

#define KNOWN (NCR_RELEASE | NCR_SLEEP | NCR_STOP | NCR_RADIO)

static int due(uint32_t now_ms, uint32_t at_ms)
{
    return (int32_t)(now_ms - at_ms) >= 0;
}

void netctl_init(NetCtl *n)
{
    if (n == NULL) {
        return;
    }
    n->reasons = 0u;
    n->release_until_ms = 0u;
    n->release_min = 0u;
}

uint32_t netctl_suspend(NetCtl *n, uint32_t reason, uint32_t now_ms, uint32_t minutes)
{
    if (n == NULL) {
        return 0u;
    }
    if ((reason & ~KNOWN) != 0u || reason == 0u) {
        return n->reasons;
    }
    if ((reason & NCR_RELEASE) != 0u) {
        if (minutes < NETCTL_RELEASE_MIN_MIN) {
            minutes = NETCTL_RELEASE_MIN_MIN;
        }
        if (minutes > NETCTL_RELEASE_MAX_MIN) {
            minutes = NETCTL_RELEASE_MAX_MIN;
        }
        n->release_min = minutes;
        n->release_until_ms = now_ms + minutes * 60000u;
    }
    n->reasons |= reason;
    return n->reasons;
}

uint32_t netctl_resume(NetCtl *n, uint32_t reason)
{
    if (n == NULL) {
        return 0u;
    }
    n->reasons &= ~(reason & KNOWN);
    if ((n->reasons & NCR_RELEASE) == 0u) {
        n->release_min = 0u;
    }
    return n->reasons;
}

uint32_t netctl_active(NetCtl *n, uint32_t now_ms)
{
    if (n == NULL) {
        return 0u;
    }
    if ((n->reasons & NCR_RELEASE) != 0u && due(now_ms, n->release_until_ms)) {
        (void)netctl_resume(n, NCR_RELEASE);
    }
    return n->reasons;
}

uint32_t netctl_release_left_min(const NetCtl *n, uint32_t now_ms)
{
    uint32_t left;
    if (n == NULL || (n->reasons & NCR_RELEASE) == 0u || due(now_ms, n->release_until_ms)) {
        return 0u;
    }
    left = n->release_until_ms - now_ms;
    return (left + 59999u) / 60000u;
}

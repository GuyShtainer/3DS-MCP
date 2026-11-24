/* SPDX-License-Identifier: GPL-3.0-or-later
 * Why the link's network is down on purpose (PLAN 4.4, 4.5, 4.7, 4.8) as a pure object: a set of reasons, each of which
 * keeps mcp_net parked, and the release timer. No clock, lock or OS call here; the glue (src/glue/mcp_net.c) holds the lock
 * and feeds the time in. Pure C, no heap.
 *
 *   NCR_RELEASE  NET_RELEASE <minutes>: down until the deadline, then up again by itself (PLAN 4.7)
 *   NCR_SLEEP    the sleep handshake tore the link down (PLAN 4.5 step 3); the glue clears it at step 4a / 5
 *   NCR_STOP     the stop path of a REBOOT (PLAN 4.8); cleared when the reset call fails
 *   NCR_RADIO    RADIO_OFF: parked from the post until the radio is on again and associated (WIRELESS-OFF.md 26.2.1)
 */
#ifndef MCP_NETCTL_H
#define MCP_NETCTL_H

#include <stdint.h>

#define NCR_RELEASE 1u
#define NCR_SLEEP 2u
#define NCR_STOP 4u
#define NCR_RADIO 8u /* WO-1: the radio is off (or coming back on) on request; mcp_net has nothing to listen on */
#define NETCTL_RELEASE_MIN_MIN 1u
#define NETCTL_RELEASE_MAX_MIN 60u /* the same cap as NET_RELEASE_MAX_MIN of session.h */

typedef struct {
    uint32_t reasons;          /* NCR_* bits */
    uint32_t release_until_ms; /* NCR_RELEASE: the deadline (wrap-safe) */
    uint32_t release_min;      /* the minutes it was asked for (the page's "released for N min") */
} NetCtl;

void netctl_init(NetCtl *n);
/* Adds a reason. For NCR_RELEASE, minutes is clamped to 1..60 and sets the deadline (a second call replaces it). For the
 * others minutes is ignored. An unknown reason bit does nothing. Returns the reasons now set. */
uint32_t netctl_suspend(NetCtl *n, uint32_t reason, uint32_t now_ms, uint32_t minutes);
/* Removes a reason (NCR_RELEASE: ends the release early). Returns the reasons left. */
uint32_t netctl_resume(NetCtl *n, uint32_t reason);
/* The reasons still true at now_ms: an NCR_RELEASE whose deadline has passed is cleared first. */
uint32_t netctl_active(NetCtl *n, uint32_t now_ms);
/* Minutes left of a release, rounded up (0 when none is on or it is due). */
uint32_t netctl_release_left_min(const NetCtl *n, uint32_t now_ms);

#endif

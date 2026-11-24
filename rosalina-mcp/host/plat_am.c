/* SPDX-License-Identifier: GPL-3.0-or-later
 * Host fake of plat.h's title part (M7-1). See plat_am.h. */
#include "plat_am.h"

#include <stdlib.h>
#include <string.h>

AmFake am;
static uint8_t *cur_arena;

void am_reset(void)
{
    free(cur_arena);
    cur_arena = NULL;
    memset(&am, 0, sizeof am);
    am.keep_ticket = 1;
    am.keep_after = 16384u;
    am.write_fail_at = -1;
    am.cut_after = -1;
    am.install_version = 1u;
}

/* The power cut of --am-cut-after: after cut_after mutating calls everything fails until am_power_cut (the next boot). */
static int cut_now(void)
{
    if (!am.cut && am.cut_after >= 0 && am.mutations >= (unsigned long)am.cut_after) {
        am.cut = 1;
    }
    return am.cut;
}

static int title_idx(uint64_t id)
{
    int i;
    for (i = 0; i < AMF_TITLES; i++) {
        if (am.title[i].used && am.title[i].id == id) {
            return i;
        }
    }
    return -1;
}

static int ticket_idx(uint64_t id)
{
    int i;
    for (i = 0; i < am.n_tickets; i++) {
        if (am.ticket[i] == id) {
            return i;
        }
    }
    return -1;
}

static int pending_idx(uint64_t id)
{
    int i;
    for (i = 0; i < am.n_pending; i++) {
        if (am.pending[i] == id) {
            return i;
        }
    }
    return -1;
}

void am_add_title(uint64_t id, uint16_t version, uint64_t size)
{
    int i;
    for (i = 0; i < AMF_TITLES; i++) {
        if (!am.title[i].used) {
            am.title[i].used = 1;
            am.title[i].id = id;
            am.title[i].version = version;
            am.title[i].size = size;
            memcpy(am.title[i].product, "CTR-P-TEST", 10);
            return;
        }
    }
}

void am_add_ticket(uint64_t id)
{
    if (ticket_idx(id) < 0 && am.n_tickets < AMF_TICKETS) {
        am.ticket[am.n_tickets++] = id;
    }
}

int am_has_title(uint64_t id) { return title_idx(id) >= 0; }
int am_has_ticket(uint64_t id) { return ticket_idx(id) >= 0; }
int am_has_pending(uint64_t id) { return pending_idx(id) >= 0; }

void am_power_cut(void)
{
    am.cut = 0;
    am.cut_after = -1;
    am.inst_open = 0;
    am.is_open = 0;
    if (cur_arena != NULL) { /* the RAM went with the power: the test must not leak it */
        free(cur_arena);
        cur_arena = NULL;
        am.arena_live = 0;
    }
}

uint64_t am_fingerprint(void)
{
    uint64_t h = 1469598103934665603ull;
    int i;
    for (i = 0; i < AMF_TITLES; i++) {
        if (am.title[i].used) {
            h = (h ^ am.title[i].id) * 1099511628211ull;
            h = (h ^ am.title[i].version) * 1099511628211ull;
            h = (h ^ am.title[i].size) * 1099511628211ull;
        }
    }
    for (i = 0; i < am.n_tickets; i++) {
        h = (h ^ am.ticket[i]) * 1099511628211ull;
    }
    for (i = 0; i < am.n_pending; i++) {
        h = (h ^ am.pending[i] ^ 0x55u) * 1099511628211ull;
    }
    return h;
}

/* ---- plat.h ---------------------------------------------------------------------------------------------------- */

int plat_am_open(void)
{
    if (cut_now()) {
        return AMF_GENERIC_FAIL;
    }
    if (am.open_busy) {
        return PLAT_E_BUSY;
    }
    if (am.is_open) {
        return PLAT_E_BUSY; /* one AM session at a time */
    }
    am.is_open = 1;
    am.opens++;
    return PLAT_OK;
}

void plat_am_close(void)
{
    if (am.is_open) {
        am.closes++;
    }
    am.is_open = 0;
}

int plat_am_is_invalid_state(int32_t code)
{
    return code < 0 && ((((uint32_t)code) >> 21) & 0x3Fu) == 5u;
}

int plat_am_db_available(int *avail)
{
    *avail = am.db_missing ? 0 : 1;
    return am.db_invalid ? AMF_INVALID_STATE : PLAT_OK;
}

int plat_am_title_list(uint32_t start, uint32_t max, PlatTitle *out, uint32_t *got, int *more)
{
    uint32_t seen = 0u, n = 0u;
    int i;
    *got = 0u;
    *more = 0;
    for (i = 0; i < AMF_TITLES; i++) {
        if (!am.title[i].used) {
            continue;
        }
        if (am.scan_cap != 0u && seen >= am.scan_cap) {
            break; /* past the glue's scan: left out, and more stays 0 (N-G) */
        }
        if (seen++ < start) {
            continue;
        }
        if (n == max) {
            *more = 1;
            break;
        }
        out[n].id = am.title[i].id;
        out[n].size = am.title[i].size;
        out[n].version = am.title[i].version;
        memcpy(out[n].product, am.title[i].product, sizeof out[n].product);
        if (am.list_zero_id != 0u && am.title[i].id == am.list_zero_id) {
            out[n].size = 0u;
            out[n].version = 0u;
            memset(out[n].product, 0, sizeof out[n].product);
        }
        n++;
    }
    *got = n;
    return PLAT_OK;
}

int plat_am_title_info(uint64_t tid, uint16_t *version, uint64_t *size)
{
    int i;
    if (am.title_info_fails) {
        return AMF_GENERIC_FAIL;
    }
    if (am.title_info_invalid) {
        return AMF_INVALID_STATE;
    }
    if (am.scan_cap != 0u) {
        uint32_t total = 0u;
        int k;
        for (k = 0; k < AMF_TITLES; k++) {
            total += am.title[k].used ? 1u : 0u;
        }
        if (total > am.scan_cap) {
            return PLAT_E_NOSPC; /* mcp_am.c: a card with more titles than the scan holds is unknown, so refused (N-A) */
        }
    }
    i = title_idx(tid);
    if (i < 0) {
        return 1;
    }
    *version = am.title[i].version;
    *size = am.title[i].size;
    return 0;
}

int plat_am_ticket_list(uint32_t skip, uint64_t *ids, uint32_t cap, uint32_t *got)
{
    uint32_t n = 0u;
    *got = 0u;
    if (am.ticket_list_fails) {
        return AMF_GENERIC_FAIL;
    }
    while (skip + n < (uint32_t)am.n_tickets && n < cap) {
        ids[n] = am.ticket[skip + n];
        n++;
    }
    *got = n;
    return PLAT_OK;
}

int plat_am_pending_list(uint64_t *ids, uint32_t cap, uint32_t *got)
{
    int i;
    *got = 0u;
    for (i = 0; i < am.n_pending && (uint32_t)i < cap; i++) {
        ids[i] = am.pending[i];
        (*got)++;
    }
    return PLAT_OK;
}

int plat_am_start(void)
{
    if (cut_now()) {
        return AMF_GENERIC_FAIL;
    }
    if (!am.is_open || am.inst_open) {
        return AMF_GENERIC_FAIL;
    }
    if (am.start_invalid_state) {
        return AMF_INVALID_STATE;
    }
    am.mutations++;
    am.inst_open = 1;
    am.inst_written = 0u;
    am.last_written_hash = 0u;
    am.inst_ticket_added = 0;
    if (pending_idx(am.install_tid) < 0 && am.n_pending < AMF_PENDING) {
        am.pending[am.n_pending++] = am.install_tid;
    }
    return PLAT_OK;
}

int plat_am_write(const void *buf, size_t len, size_t *written)
{
    if (cut_now()) {
        return AMF_GENERIC_FAIL;
    }
    const uint8_t *b = (const uint8_t *)buf;
    size_t n = len, k;
    *written = 0u;
    if (!am.inst_open) {
        return AMF_GENERIC_FAIL;
    }
    if (am.write_partial != 0 && n > (size_t)am.write_partial) {
        n = (size_t)am.write_partial;
    }
    if (am.write_fail_at >= 0 && am.inst_written + n > (uint64_t)am.write_fail_at) {
        return AMF_GENERIC_FAIL;
    }
    am.mutations++;
    for (k = 0; k < n; k++) {
        am.last_written_hash = am.last_written_hash * 131u + b[k];
    }
    am.inst_written += n;
    if (!am.inst_ticket_added && am.inst_written >= am.keep_after) {
        am.inst_ticket_added = (ticket_idx(am.install_tid) < 0);
        am_add_ticket(am.install_tid);
    }
    *written = n;
    return PLAT_OK;
}

int plat_am_finish(void)
{
    int i;
    if (cut_now()) {
        return AMF_GENERIC_FAIL;
    }
    if (!am.inst_open) {
        return AMF_GENERIC_FAIL;
    }
    am.mutations++;
    am.finishes++;
    am.inst_open = 0;
    if (am.finish_fails) {
        return AMF_GENERIC_FAIL;
    }
    i = pending_idx(am.install_tid);
    if (i >= 0) {
        am.pending[i] = am.pending[--am.n_pending];
    }
    i = title_idx(am.install_tid);
    if (i >= 0) {
        am.title[i].used = 0;
    }
    am_add_title(am.install_tid, am.install_version, am.inst_written);
    am_add_ticket(am.install_tid);
    return PLAT_OK;
}

int plat_am_cancel(void)
{
    int i;
    if (cut_now()) {
        return AMF_GENERIC_FAIL;
    }
    if (!am.inst_open) {
        return AMF_GENERIC_FAIL;
    }
    am.mutations++;
    am.inst_open = 0;
    if (am.refuse_cancel) {
        return AMF_INVALID_STATE; /* pending and ticket stay */
    }
    i = pending_idx(am.install_tid);
    if (i >= 0) {
        am.pending[i] = am.pending[--am.n_pending];
    }
    if (!am.keep_ticket && am.inst_ticket_added) {
        i = ticket_idx(am.install_tid);
        if (i >= 0) {
            am.ticket[i] = am.ticket[--am.n_tickets];
        }
    }
    return PLAT_OK;
}

int plat_am_delete_title(uint64_t tid)
{
    int i;
    if (cut_now()) {
        return AMF_GENERIC_FAIL;
    }
    i = title_idx(tid);
    if (am.delete_title_fails) {
        return AMF_GENERIC_FAIL;
    }
    if (am.delete_title_invalid) {
        return AMF_INVALID_STATE;
    }
    if (i < 0) {
        return AMF_NOT_FOUND;
    }
    am.mutations++;
    am.title[i].used = 0;
    return PLAT_OK;
}

int plat_am_delete_ticket(uint64_t tid)
{
    int i;
    if (cut_now()) {
        return AMF_GENERIC_FAIL;
    }
    i = ticket_idx(tid);
    if (am.delete_ticket_fails) {
        return AMF_GENERIC_FAIL;
    }
    if (i < 0) {
        return AMF_NOT_FOUND;
    }
    am.mutations++;
    am.ticket[i] = am.ticket[--am.n_tickets];
    return PLAT_OK;
}

int plat_am_delete_pending(uint64_t tid)
{
    int i;
    if (cut_now()) {
        return AMF_GENERIC_FAIL;
    }
    i = pending_idx(tid);
    if (am.delete_pending_fails) {
        return AMF_GENERIC_FAIL;
    }
    if (i < 0) {
        return AMF_NOT_FOUND;
    }
    am.mutations++;
    am.pending[i] = am.pending[--am.n_pending];
    return PLAT_OK;
}

uint8_t *plat_job_arena_take(size_t *cap)
{
    uint8_t *p;
    if (am.bulk_watch != NULL && *am.bulk_watch != 1) {
        am.bulk_bad++;
    }
    if (am.arena_fail) {
        return NULL;
    }
    size_t n = am.job_cap != 0u ? am.job_cap : 512u * 1024u;
    p = (uint8_t *)malloc(n);
    if (p != NULL) {
        *cap = n;
        am.arena_live++;
        cur_arena = p;
    }
    return p;
}

void plat_job_arena_give(uint8_t *p)
{
    if (p != NULL) {
        free(p);
        am.arena_live--;
        if (p == cur_arena) {
            cur_arena = NULL;
        }
    }
}

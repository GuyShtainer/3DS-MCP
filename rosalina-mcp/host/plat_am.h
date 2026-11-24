/* SPDX-License-Identifier: GPL-3.0-or-later
 * Host side of plat.h's title part (M7-1): a fake AM, in memory. It follows what H1a-11 measured on the console:
 *  - a cancel that AM accepts after 16 KB or more of a CIA were written leaves the CIA's ticket behind (keep_ticket = 1, the
 *    default); keep_ticket = 0 is the old "no ticket left" case;
 *  - an install in progress is a pending title; an accepted cancel removes the pending title;
 *  - a start while another application holds AM ("another app") is refused with an InvalidState code.
 * Switches are plain fields of `am` (reset by am_reset). Every call that changes AM counts in `am.mutations`.
 */
#ifndef MCP_HOST_PLAT_AM_H
#define MCP_HOST_PLAT_AM_H

#include <stddef.h>
#include <stdint.h>

#include "../src/core/plat.h"

#define AMF_TITLES 600
#define AMF_TICKETS 400
#define AMF_PENDING 16
#define AMF_INVALID_STATE ((int32_t)0xD8A08004u) /* result summary 5 */
#define AMF_NOT_FOUND ((int32_t)0xD8A08005u)     /* a made-up "not found" for delete calls (its summary is 5 too, like InvalidState) */
#define AMF_GENERIC_FAIL ((int32_t)0xC8804478u)  /* some other AM failure */

typedef struct {
    int used;
    uint64_t id;
    uint16_t version;
    uint64_t size;
    char product[16];
} AmTitle;

typedef struct {
    AmTitle title[AMF_TITLES];
    uint64_t ticket[AMF_TICKETS];
    int n_tickets;
    uint64_t pending[AMF_PENDING];
    int n_pending;
    /* switches */
    int open_busy;            /* plat_am_open returns PLAT_E_BUSY */
    int db_missing;           /* plat_am_db_available says no */
    int start_invalid_state;  /* plat_am_start answers InvalidState (another app holds AM) */
    int refuse_cancel;        /* plat_am_cancel answers InvalidState (and leaves pending and ticket) */
    int db_invalid;           /* plat_am_db_available answers InvalidState */
    int title_info_invalid;   /* plat_am_title_info answers InvalidState (not the not-found answer: that is membership) */
    int delete_title_invalid; /* plat_am_delete_title answers InvalidState (another app holds AM) */
    int delete_ticket_fails;
    int delete_title_fails;
    int delete_pending_fails;
    int finish_fails;
    int keep_ticket;          /* 1 (default): the ticket stays after an accepted cancel once keep_after bytes were written */
    uint64_t keep_after;      /* 16384 */
    int64_t write_fail_at;    /* a write that would pass this many bytes fails; -1 = never */
    int title_info_fails;
    uint64_t list_zero_id;    /* plat_am_title_list returns this id with zeroed info, as the console does when its info cannot be read (S-C) */
    int ticket_list_fails;
    int arena_fail;           /* plat_job_arena_take returns NULL */
    int write_partial;        /* plat_am_write reports at most this many bytes per call (0 = all) */
    uint32_t scan_cap;        /* the glue's AM_SCAN_MAX (512 on the console; 0 = off): plat_am_title_list leaves out titles past it with more = 0
                               * (N-G), plat_am_title_info answers PLAT_E_NOSPC while the card holds more (N-A) */
    long cut_after;           /* a power cut: once this many mutating calls ran, every AM call fails (sticky, until am_power_cut); < 0 = off */
    int cut;                  /* the cut has happened */
    /* the install in progress */
    int is_open;              /* plat_am_open done */
    int inst_open;
    uint64_t install_tid;     /* what the CIA being written is for (the test sets it) */
    uint16_t install_version; /* 1 */
    uint64_t inst_written;
    int inst_ticket_added;
    /* counters */
    unsigned long mutations;  /* start / write / finish / cancel / delete* */
    unsigned long finishes;   /* plat_am_finish calls (the fake console's "lose the INSTALL_END reply" switch watches it) */
    unsigned long opens;
    unsigned long closes;
    int arena_live;
    size_t job_cap;           /* 0 = 512 KiB: the size the take hands out (fakeconsole --fs-arena) */
    const int *bulk_watch;    /* S1: when set, plat_job_arena_take counts a take made while *bulk_watch != 1 (plat.h: the flag comes first) */
    int bulk_bad;
    uint64_t last_written_hash; /* a cheap sum of all bytes written, for "AM got the file" checks */
} AmFake;

extern AmFake am;

void am_reset(void);
void am_add_title(uint64_t id, uint16_t version, uint64_t size);
void am_add_ticket(uint64_t id);
int am_has_title(uint64_t id);
int am_has_ticket(uint64_t id);
int am_has_pending(uint64_t id);
/* a power cut: the open install handle just vanishes (pending and any ticket stay) */
void am_power_cut(void);
/* byte-equality helper for "nothing changed" checks: a fingerprint of titles, tickets and pending */
uint64_t am_fingerprint(void);

#endif

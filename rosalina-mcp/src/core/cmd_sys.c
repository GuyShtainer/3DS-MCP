/* SPDX-License-Identifier: GPL-3.0-or-later
 * PING and STATUS (PROTOCOL.md sections 4 and 8). STATUS is answered from memory and never waits for the SD.
 * M1b-2: OP_QUERY (from the op ring and the pending list, in memory), REBOOT, SELF_REMOVE and the SELFTEST fake jobs.
 */
#include "small.h"
#include <string.h>

#include "cmd.h"
#include "cmd_fs.h"
#include "cmd_stream.h"
#include "plat.h"
#include "sha256.h"
#include "shot_timing.h"

static uint32_t sat32(uint64_t v)
{
    return (v > 0xFFFFFFFFu) ? 0xFFFFFFFFu : (uint32_t)v;
}

int cmd_ping(Session *s, const ProtoHeader *h, const uint8_t *payload)
{
    (void)payload;
    if (s == NULL || h == NULL) {
        return 1;
    }
    if (h->len != 0u) {
        (void)session_err(s, MCP_E_BAD_FRAME, h->type);
        return 1;
    }
    return (session_ok(s, NULL, 0) != 0) ? 1 : 0;
}

/* ms left of a LinkState timer: 0 when off or past. Every setter caps its value, so a time left above the ceiling can only
 * be a stale deadline that wrapped (24.8 days past): it reads 0, never the ceiling (PROTOCOL.md 8.1 "Values"). */
static uint32_t timer_left(int on, uint32_t until_ms, uint32_t now, uint32_t max_ms)
{
    int32_t left;
    if (!on) {
        return 0u;
    }
    left = (int32_t)(until_ms - now);
    if (left <= 0 || (uint32_t)left > max_ms) {
        return 0u;
    }
    return (uint32_t)left;
}

#ifdef MCP_RADIO
/* Bytes 130..135 (WO-1): meaningful only when the radio_off bit is set and the service is usable, else all 0xFF. t points at 130. */
static void status_radio(const CmdCtx *c, uint8_t *t)
{
    PlatRadioState st;
    memset(&st, 0, sizeof st);
    if ((c->caps_extra & CMD_CAP_RADIO) == 0u || plat_radio_state(&st) != PLAT_OK || st.usable == 0u) {
        return; /* the caller filled 0xFF */
    }
    t[0] = (c->radio.note_failed != 0u) ? (uint8_t)RADIO_END_NOTE : st.end;
    t[1] = (uint8_t)(st.count & 0xFFu);
    wr_u32(t + 2, st.off_ms);
}
#endif

#ifdef MCP_AUTO_UPDATE
/* Bytes 136..153 (AU2a): the trial's 18 (trial_status_fill), or all 0xFF with no handle (the caller filled 0xFF). While trial_apply (or the page's keep or go-back) runs it holds the
 * trial lock over whole-file hashes and trial_status_fill would wait on it, so STATUS never calls it then: state 7 (APPLYING), seconds 0xFFFF, the auto flag, byte 153 0xFF, the rest 0. */
static void status_trial(const CmdCtx *c, uint8_t *t)
{
    if (c->trial == NULL) {
        return;
    }
    if (cmd_fs_update_applying(c)) {
        memset(t, 0, TRIAL_STATUS_LEN);
        t[0] = (uint8_t)TRIAL_APPLYING;
        t[4] = 0xFFu;
        t[5] = 0xFFu;
        t[16] = (uint8_t)(c->trial_auto ? 1u : 0u);
        t[17] = 0xFFu;
        return;
    }
    trial_status_fill(c->trial, plat_now_ms(), c->trial_auto, c->trial_marker, c->trial_bad, t);
}
#endif

/* Bytes 94..119 (cmd.h table): the fields no slice fills yet at "not read", the ini's two bytes, 110 and 111 (M5-1), the encoder core. */
static void status_tail(const CmdCtx *c, uint8_t *t)
{
    int core = c->enc_core;
    uint8_t arm[2] = { 0xFFu, 0xFFu };
    memset(t, 0xFF, CMD_STATUS_LEN - 94u); /* 94 title, 102 MHz, 104 headroom, 110..113, 118: all "not read" */
    if (plat_arm_state(arm) == PLAT_OK) { /* M5-1: who runs input and the debugger; a build without arming leaves 0xFF */
        t[110 - 94] = arm[0];
        t[111 - 94] = arm[1];
    }
    t[108 - 94] = c->perm_bits;
    t[109 - 94] = c->delete_setting;
    memset(t + (114 - 94), 0, 4u); /* the staged SHA-256: all zero unless 113 is 1 */
    if (c->fs != NULL) { /* M6d: 0 none, 1 a verified staged update waits, with the first 4 bytes of its SHA-256 (no file layer: 0xFF) */
        uint32_t build;
        t[113 - 94] = (uint8_t)cmd_update_info(c, &build, t + (114 - 94));
    }
    t[119 - 94] = (core == 1 || core == 3) ? (uint8_t)core : 0xFFu;
#ifdef MCP_RADIO
    status_radio(c, t + (130 - 94)); /* 120..129 stay 0xFF: the sensors plan's bytes, sent as filler until that plan builds */
#endif
#ifdef MCP_AUTO_UPDATE
    status_trial(c, t + (136 - 94)); /* 136..153: the update trial (AU2a); 120..135 are 0xFF filler in a build with no radio */
#endif
}

/* No job, no transfer and nothing the worker holds or is about to take. Only mcp_net hands the worker work, so none of those
 * can begin while mcp_net reads. It narrows the window of INSTALL-CRASH-359 and does not close it: the read is made after
 * the unlock, and other threads and processes can still allocate during it (STREAMFIX F4). Call under plat_lock. */
static int mem_quiet(const CmdCtx *c)
{
    unsigned i;
    if (c->job.active || c->link.bulk_running) {
        return 0;
    }
    for (i = 0; i < CMD_PEND_MAX; i++) {
        uint8_t st = c->pend[i].state;
        if (st == PEND_QUEUED || st == PEND_TAKEN || st == PEND_RUNNING || st == PEND_POST) {
            return 0;
        }
    }
    return 1;
}

/* Renews stored region i when it is due and the worker is quiet (mem_quiet). The first read also waits mem_hold_ms from
 * the start, while HOME may still be opening an application (OPEN-APP L5). A new SYSTEM value is acted on here, whoever
 * asked for it: the low-memory line and a running stream's stop. mcp_net only; the page reads the value under plat_lock. */
static void mem_renew(CmdCtx *c, unsigned i, uint32_t now)
{
    uint64_t f = 0;
    int quiet;
    if ((c->mem_have & (1u << i)) != 0u ? (uint32_t)(now - c->mem_ms[i]) < CMD_MEM_RENEW_MS
                                        : (uint32_t)(now - c->link_start_ms) < c->mem_hold_ms) {
        return;
    }
    plat_lock();
    quiet = mem_quiet(c);
    plat_unlock();
    if (!quiet || plat_region_free(i, &f) != PLAT_OK) {
        return; /* the stored value stays, and the next call tries again */
    }
    plat_lock();
    c->mem_free[i] = f;
    c->mem_ms[i] = now;
    c->mem_have |= (uint8_t)(1u << i);
    plat_unlock();
    if (i == PLAT_REGION_SYSTEM) {
        c->low_memory = (f < c->sys_floor) ? 1u : 0u;
        if (c->stream != NULL) {
            stream_mem_poll(c, f);
        }
    }
}

uint64_t cmd_mem_shown(const CmdCtx *c, unsigned region)
{
    uint64_t v;
    plat_lock();
    v = (c->mem_have & (1u << region)) != 0u ? c->mem_free[region] : ~(uint64_t)0;
    plat_unlock();
    return v;
}

void cmd_mem_tick(CmdCtx *c, uint32_t now_ms)
{
    unsigned i;
    if (c == NULL) {
        return;
    }
    if (c->mem_have == 0u) { /* the first round after the hold: all three, so STATUS soon has each value */
        for (i = 0; i < 3u; i++) {
            mem_renew(c, i, now_ms);
        }
        return;
    }
    mem_renew(c, PLAT_REGION_SYSTEM, now_ms);
}

int cmd_battery_due(const CmdCtx *c)
{
    if (c == NULL || plat_menu_is_open()) {
        return 0;
    }
    return c->bat_read == 0u || (uint32_t)(plat_now_ms() - c->bat_ms) >= CMD_BATTERY_EVERY_MS;
}

void cmd_battery_store(CmdCtx *c, int ok, uint8_t level, uint8_t charging)
{
    static const uint8_t at_least[6] = { 0u, 1u, 6u, 11u, 31u, 61u }; /* MODULE-NEXT-PLAN 7: ptm:u's levels as percent */
    uint32_t now = plat_now_ms();
    if (c == NULL) {
        return;
    }
    plat_lock();
    c->bat[0] = (ok && level < sizeof at_least) ? at_least[level] : 0xFFu;
    c->bat[1] = ok ? (uint8_t)(charging != 0u) : 0xFFu;
    c->bat_ms = now;
    c->bat_read = 1u;
    plat_unlock();
}

int cmd_status(Session *s, const ProtoHeader *h, const uint8_t *payload)
{
    uint8_t out[CMD_STATUS_LEN];
    const CmdCtx *c;
    CmdJob job;
    uint64_t sd_free;
    uint8_t bat[2] = { 0xFFu, 0xFFu };
#ifdef MCP_LAUNCH
    uint64_t run_title;
#endif
    uint32_t now;
    uint32_t jline;
    uint32_t tm[3] = { 0, 0, 0 };
    uint64_t fr[3] = { 0, 0, 0 };
    size_t olen;
    unsigned i;
    (void)payload;
    if (s == NULL || h == NULL || s->cmd == NULL) {
        return 1;
    }
    if (h->len != 0u) {
        (void)session_err(s, MCP_E_BAD_FRAME, h->type);
        return 1;
    }
    if (s->role != MCP_ROLE_CONTROL) {
        return (session_err(s, MCP_E_UNSUPPORTED, h->type) != 0) ? 1 : 0;
    }
    c = s->cmd;
    now = plat_now_ms();
    for (i = 0; i < 3u; i++) {
        mem_renew(s->cmd, i, now);
        fr[i] = cmd_mem_shown(s->cmd, i); /* not read yet: all ones, which sat32 sends as 0xFFFFFFFF (STREAMFIX F5) */
    }
    plat_lock(); /* B1: the job is the worker's; copy it out, format after the unlock */
    now = plat_now_ms(); /* F2: taken under the lock, so a battery reading stored meanwhile is never newer than it */
    job = c->job;
    sd_free = c->sd_free;
    if (c->bat_read != 0u && (uint32_t)(now - c->bat_ms) <= CMD_BATTERY_OLD_MS) {
        bat[0] = c->bat[0];
        bat[1] = c->bat[1];
    }
#ifdef MCP_LAUNCH
    run_title = c->running_title;
#endif
    jline = (c->journal != NULL) ? journal_current_line(c->journal) : c->journal_line; /* the worker advances next_line under the lock */
    tm[0] = timer_left(c->link.quiet_on, c->link.quiet_until_ms, now, CMD_STATUS_QUIET_MAX_MS);
    tm[1] = timer_left(c->link.keep_on, c->link.keep_until_ms, now, CMD_STATUS_KEEP_MAX_MS);
    tm[2] = timer_left(c->link.release_on, c->link.release_until_ms, now, CMD_STATUS_RELEASE_MAX_MS);
    plat_unlock();
    memset(out, 0, sizeof out);
    wr_u16(out + 0, (uint16_t)MCP_BUILD_NUMBER);
    out[2] = (uint8_t)MCP_LUMA_MAJOR;
    out[3] = (uint8_t)MCP_LUMA_MINOR;
    out[4] = (uint8_t)MCP_LUMA_COMMIT0;
    out[5] = (uint8_t)MCP_LUMA_COMMIT1;
    out[6] = (uint8_t)MCP_LUMA_COMMIT2;
    out[7] = (uint8_t)MCP_LUMA_COMMIT3;
    wr_u32(out + 8, (uint32_t)(plat_now_ms() - c->link_start_ms) / 1000u);
    wr_u32(out + 12, plat_clock_secs2000());
    wr_u64(out + 16, plat_ticks());
    wr_u16(out + 24, (uint16_t)(c->state_flags | MCP_SF_PAIRED | (c->link.code_active ? MCP_SF_CODE_SHOWN : 0u)));
    /* an authenticated session means a key exists */
    wr_u32(out + 26, (c->journal != NULL) ? c->journal->boot : c->boot_count);
    wr_u32(out + 30, jline);
    wr_u32(out + 34, sat32(fr[PLAT_REGION_SYSTEM]));
    wr_u32(out + 38, sat32(fr[PLAT_REGION_BASE]));
    wr_u32(out + 42, sat32(fr[PLAT_REGION_APPLICATION]));
    wr_u32(out + 46, c->sys_floor);
    if (job.active) { /* the job the worker is in: kind, bytes done, bytes total, seconds in the current call */
        out[50] = job.kind;
        wr_u64(out + 51, job.done);
        wr_u64(out + 59, job.total);
        wr_u16(out + 67, (uint16_t)((plat_now_ms() - job.call_start_ms) / 1000u));
    }
    out[69] = plat_random_source();
    wr_u16(out + 70, c->last_error);
    out[72] = bat[0];
    out[73] = bat[1];
    wr_u64(out + 74, sd_free);
    wr_u32(out + 82, tm[0]);
    wr_u32(out + 86, tm[1]);
    wr_u32(out + 90, tm[2]);
    status_tail(c, out + 94);
#ifdef MCP_LAUNCH
    wr_u64(out + 94, run_title); /* LF-2B F1: a launch build only; the release build keeps 0xFF here */
#endif
    olen = sizeof out;
#ifdef MCP_HOST_TEST
    if (c->test_status_len >= 72u && c->test_status_len < olen) {
        olen = c->test_status_len; /* a short STATUS (the fake's --status-len): bytes from olen on are "not carried" */
    }
#endif
    return (session_ok(s, out, olen) != 0) ? 1 : 0;
}

/* ---- OP_QUERY ----------------------------------------------------------------------------------------------------- */

#define OPQ_PENDING 6u

/* payload: op_id(16). Reply: u8 state, and for state 3 (done with error) the u16 code. Control role. Never touches the SD. */
int cmd_op_query(Session *s, const ProtoHeader *h, const uint8_t *payload)
{
    CmdCtx *c;
    uint8_t out[3];
    uint8_t result = 0;
    unsigned st;
    unsigned i;
    if (s == NULL || h == NULL || s->cmd == NULL || payload == NULL) {
        return 1;
    }
    if (s->role != MCP_ROLE_CONTROL) {
        return (session_err(s, MCP_E_UNSUPPORTED, h->type) != 0) ? 1 : 0;
    }
    if (h->len != 16u) {
        (void)session_err(s, MCP_E_BAD_FRAME, h->type);
        return 1;
    }
    c = s->cmd;
    st = JOP_UNKNOWN;
    plat_lock(); /* B1: the pending list and the ring are the worker's too */
    for (i = 0; i < CMD_PEND_MAX; i++) {
        if ((c->pend[i].state == PEND_QUEUED || c->pend[i].state == PEND_TAKEN) &&
            memcmp(c->pend[i].op_id + 8, payload + 8, 8u) == 0) {
            st = OPQ_PENDING; /* accepted, its `begin` line is not on the card yet (TAKEN: being written) */
        }
    }
    if (st != OPQ_PENDING && c->journal != NULL) {
        st = journal_query(c->journal, payload, &result);
    }
    plat_unlock();
    out[0] = (uint8_t)st;
    if (st == JOP_DONE_ERR) {
        wr_u16(out + 1, result);
        return (session_ok(s, out, 3u) != 0) ? 1 : 0;
    }
    return (session_ok(s, out, 1u) != 0) ? 1 : 0;
}

/* ---- REBOOT (PLAN 4.8) ---------------------------------------------------------------------------------------------- */

static int bulk_is_running(const CmdCtx *c)
{
    int r;
    plat_lock(); /* N11 / B1: the bulk layer sets it on the worker */
    r = c->link.bulk_running;
    plat_unlock();
    return r;
}

#define CLOCK_MAX_MS 3155760000000ull /* 100 years after 2000: anything later is a broken Mac clock */
#define CLOCK_SETTLE_MS 200u         /* before the read back */

/* payload: op_id(16), u64 local time in ms since 2000. */
int cmd_clock_set(Session *s, const ProtoHeader *h, const uint8_t *payload)
{
    CmdCtx *c;
    uint64_t ms;
    unsigned i;
    int pending = 0;
    if (s == NULL || h == NULL || s->cmd == NULL || payload == NULL) {
        return 1;
    }
    c = s->cmd;
    if (s->role != MCP_ROLE_CONTROL) {
        return (session_err(s, MCP_E_UNSUPPORTED, h->type) != 0) ? 1 : 0;
    }
    if (h->len != 24u) {
        (void)session_err(s, MCP_E_BAD_FRAME, h->type);
        return 1;
    }
    ms = rd_u64(payload + 16);
    if (ms >= CLOCK_MAX_MS) {
        return (session_err(s, MCP_E_TOO_BIG, 0u) != 0) ? 1 : 0;
    }
    plat_lock();
    for (i = 0; i < CMD_PEND_MAX; i++) { /* a second one would overwrite the time the first still waits with */
        pending |= (c->pend[i].state != PEND_FREE && c->pend[i].type == CMD_T_CLOCK_SET);
    }
    plat_unlock();
    if (pending || bulk_is_running(c)) {
        return (session_err(s, MCP_E_BUSY, 0u) != 0) ? 1 : 0;
    }
    c->clock_ms = ms; /* before the entry is queued: the worker may take it at once */
    c->clock_at_ms = plat_now_ms();
    return cmd_s_accept(s, h, payload, JOB_OTHER, 0u, 0u);
}

/* BUSY during a bulk job, RUNNING_TITLE while any application runs or is suspended (games read the clock and may punish
 * or break on a jump). 1: the ERR is queued and nothing may be changed. */
static int clock_refused(const CmdCtx *c, CmdPend *p)
{
    uint64_t tid = 0;
    int rc;
    if (bulk_is_running(c)) { /* the accept asked too; one may have started since */
        cmd_pend_err(p, MCP_E_BUSY, 0u);
        return 1;
    }
    rc = plat_running_title(&tid);
    if (rc != PLAT_OK) {
        cmd_pend_err(p, MCP_E_IO, (uint32_t)rc); /* never guess what runs */
        return 1;
    }
    if (tid != 0u) {
        cmd_pend_err(p, MCP_E_RUNNING_TITLE, 0u);
        return 1;
    }
    return 0;
}

static void run_clock_set(CmdCtx *c, CmdPend *p)
{
    uint8_t out[24];
    uint64_t old_ms = 0;
    uint64_t new_ms = 0;
    uint64_t rtc_ms = 0;
    if (c->fs == NULL || !c->fs->allow_write) {
        cmd_pend_err(p, MCP_E_PERM_OFF, 0u);
        return;
    }
    if (clock_refused(c, p)) {
        return;
    }
    if (plat_clock_get(&old_ms, &rtc_ms) != PLAT_OK) {
        cmd_pend_err(p, MCP_E_IO, 1u); /* nothing changed */
        return;
    }
    if (clock_refused(c, p)) { /* asked again next to the write: this narrows the gap, it cannot close it */
        return;
    }
    if (plat_clock_set(c->clock_ms + (uint32_t)(plat_now_ms() - c->clock_at_ms)) != PLAT_OK) {
        cmd_pend_err(p, MCP_E_IO, 2u);
        return;
    }
    plat_sleep_ms(CLOCK_SETTLE_MS);
    if (plat_clock_get(&new_ms, &rtc_ms) != PLAT_OK) {
        cmd_pend_err(p, MCP_E_IO, 3u); /* set, but not proven */
        return;
    }
    wr_u64(out, old_ms);
    wr_u64(out + 8, new_ms);
    wr_u64(out + 16, rtc_ms);
    cmd_pend_ok(p, out, sizeof out);
}

/* The refusals that change nothing: BUSY during a bulk job (always), RUNNING_TITLE while an application runs unless force.
 * The accept (mcp_net) checks only the bulk job, which is memory (S2: no PM/FS lookup on mcp_net); the worker runs this
 * whole check when it takes the command. 0, or the ERR code (detail in *detail). */
static unsigned reboot_refusal(const CmdCtx *c, unsigned flags, uint32_t *detail)
{
    uint64_t tid = 0;
    int rc;
    *detail = 0u;
    if (bulk_is_running(c)) {
        return MCP_E_BUSY;
    }
    rc = plat_running_title(&tid);
    if (rc != PLAT_OK) {
        *detail = (uint32_t)rc;
        return MCP_E_IO; /* never guess what runs */
    }
    if (tid != 0u && (flags & REBOOT_FORCE) == 0u) {
        *detail = 0u; /* S8: the code alone says an application runs; its title id is not in this reply (STATUS byte 94 carries it in launch builds, LF-2B) */
        return MCP_E_RUNNING_TITLE;
    }
    return 0u;
}

/* payload: op_id(16), u8 flags (0 restart, REBOOT_FORCE restart, REBOOT_OFF switch off). */
int cmd_reboot(Session *s, const ProtoHeader *h, const uint8_t *payload)
{
    if (s == NULL || h == NULL || s->cmd == NULL || payload == NULL) {
        return 1;
    }
    if (s->role != MCP_ROLE_CONTROL) {
        return (session_err(s, MCP_E_UNSUPPORTED, h->type) != 0) ? 1 : 0;
    }
    if (h->len != 17u || payload[16] > REBOOT_OFF) {
        (void)session_err(s, MCP_E_BAD_FRAME, h->type);
        return 1;
    }
    if (bulk_is_running(s->cmd)) { /* memory only; the title check is the worker's (S2) */
        return (session_err(s, MCP_E_BUSY, 0u) != 0) ? 1 : 0;
    }
    return cmd_s_accept(s, h, payload, JOB_OTHER, payload[16], 0u);
}

/* ---- SELF_REMOVE (PLAN 6.4) ---------------------------------------------------------------------------------------- */

/* payload: op_id(16). Bulk role. */
int cmd_self_remove(Session *s, const ProtoHeader *h, const uint8_t *payload)
{
    if (s == NULL || h == NULL || s->cmd == NULL || payload == NULL) {
        return 1;
    }
    if (s->role != MCP_ROLE_BULK) {
        return (session_err(s, MCP_E_UNSUPPORTED, h->type) != 0) ? 1 : 0;
    }
    if (h->len != 16u) {
        (void)session_err(s, MCP_E_BAD_FRAME, h->type);
        return 1;
    }
    return cmd_s_accept(s, h, payload, JOB_OTHER, 0u, 0u);
}

/* Delete an old rosalina.cxi.off, rename the module to it. The module file is either whole under its own name or whole
 * under the .off name at every point; a failure before the rename leaves it where it was. Returns 0 (finished). */
static void run_self_remove(CmdCtx *c, CmdPend *p)
{
    PlatStat st;
    int rc;
    int deleted_old = 0;
    rc = plat_fs_stat(SELF_REMOVE_CXI, &st);
    if (rc != PLAT_OK) {
        cmd_pend_err(p, (rc == PLAT_E_NOENT) ? MCP_E_NOT_FOUND : MCP_E_IO, (uint32_t)rc);
        return;
    }
    rc = plat_fs_stat(SELF_REMOVE_OFF, &st);
    if (rc == PLAT_OK) {
        if (cmd_journal_step(c, p, JSTEP_DELETE_OLD) != JOURNAL_OK) {
            cmd_pend_err(p, MCP_E_JOURNAL, 0u);
            return;
        }
        rc = plat_fs_delete(SELF_REMOVE_OFF);
        deleted_old = (rc == PLAT_OK);
    }
    if (rc != PLAT_OK && rc != PLAT_E_NOENT) {
        cmd_pend_err(p, MCP_E_IO, (uint32_t)rc);
        return;
    }
    rc = cmd_journal_step(c, p, JSTEP_SWAP);
    if (rc != JOURNAL_OK) {
        /* S10: the old .off may be gone already (deleted above): the reply must not say "nothing changed" */
        cmd_pend_err(p, deleted_old ? MCP_E_IO : MCP_E_JOURNAL, (uint32_t)(-rc));
        return;
    }
    rc = plat_fs_rename(SELF_REMOVE_CXI, SELF_REMOVE_OFF);
    if (rc != PLAT_OK) {
        cmd_pend_err(p, MCP_E_IO, (uint32_t)rc);
        return;
    }
    cmd_pend_ok(p, NULL, 0u);
}

/* ---- SELFTEST: the fake long jobs --------------------------------------------------------------------------------- */

#ifdef MCP_SELFTEST_TIMING
/* S1-1, the 5-byte form: u8 selector (6..9), u32 argument. 6 reads the timing record; 7 sets the lever mask; 8 starts the send
 * test of that many bytes (bulk role only); 9 starts a burst (argument packing in cmd.h). Never queued: they answer here. */
static int selftest_timing(Session *s)
{
    static uint8_t ser[ST_SER_MAX];
    uint8_t len[4];
    size_t n;
    plat_lock();
    n = st_serialize(ser, sizeof ser);
    plat_unlock();
    if (n == 0u) {
        return (session_err(s, MCP_E_IO, 0) != 0) ? 1 : 0;
    }
    wr_u32(len, (uint32_t)n);
    if (session_ok(s, len, sizeof len) != 0) {
        return 1;
    }
    if (session_send(s, PT_DATA, 0, ser, n) != 0) { /* ST_SER_MAX is under one DATA frame */
        return 1;
    }
    {
        Sha256Ctx sha; /* END as everywhere else: u64 count, the SHA-256 of the DATA, flag bit 0 */
        uint8_t end[8u + SHA256_DIGEST_LEN];
        sha256_init(&sha);
        (void)sha256_update(&sha, ser, n);
        wr_u64(end, (uint64_t)n);
        (void)sha256_final(&sha, end + 8);
        return (session_send(s, PT_END, 1u, end, sizeof end) != 0) ? 1 : 0;
    }
}

static int selftest_levers(Session *s, uint32_t arg)
{
    uint8_t one;
    unsigned k;
    if (arg > LEVER_MASK) {
        return (session_err(s, MCP_E_TOO_BIG, arg) != 0) ? 1 : 0;
    }
    shot_levers_set((uint8_t)arg);
    for (k = 0; k < LINK_MAX_CONNS; k++) {
        Session *v = s->cmd->link.sess[k];
        if (v != NULL) {
            session_apply_sockopts(v);
        }
    }
    one = (uint8_t)arg;
    return (session_ok(s, &one, 1u) != 0) ? 1 : 0;
}

static int selftest_bulk(Session *s, unsigned sel, uint32_t arg)
{
    CmdCtx *c = s->cmd;
    int rc;
    if (s->role != MCP_ROLE_BULK) {
        return (session_err(s, MCP_E_UNSUPPORTED, sel) != 0) ? 1 : 0;
    }
    if (sel == SELFTEST_SENDTEST) {
        uint8_t cnt[8];
        rc = bsend_begin_test(c, s, arg);
        if (rc != 0) {
            return (session_err(s, (unsigned)rc, arg) != 0) ? 1 : 0;
        }
        wr_u64(cnt, arg);
        return (session_ok(s, cnt, sizeof cnt) != 0) ? 1 : 0;
    }
    /* burst: bits 0..1 screen, bit 2 half size, bits 8..23 frames, every other bit 0 */
    if ((arg & ~0x00FFFF07u) != 0u || (arg & 3u) > 2u || ((arg >> 8) & 0xFFFFu) == 0u) {
        return (session_err(s, MCP_E_BAD_FRAME, arg) != 0) ? 1 : 0;
    }
    rc = bsend_begin_burst(c, s, arg & 3u, (arg & 4u) != 0u, (arg >> 8) & 0xFFFFu);
    return (rc != 0 && session_err(s, (unsigned)rc, arg) != 0) ? 1 : 0; /* the OK follows the last capture */
}
#endif /* MCP_SELFTEST_TIMING */

#ifdef MCP_SELFTEST
const char mcp_tag_selftest[] = "T5a"; /* read by cmd_selftest: in the ELF exactly when T5a is linked */
#endif

/* 21-byte payload: op_id(16), u8 selector, u32 argument (seconds): the fake long jobs (0x10, 0x11). 5-byte payload: see above
 * (6..9). Told apart by length (PROTOCOL.md section 3). Without MCP_SELFTEST (a release build) everything is UNSUPPORTED;
 * 6..9 need MCP_SELFTEST_TIMING (T5b), and 1..5 reach the glue only where MCP_SELFTEST_RADIO or MCP_SELFTEST_BOOT builds it. */
int cmd_selftest(Session *s, const ProtoHeader *h, const uint8_t *payload)
{
#ifdef MCP_SELFTEST
    uint32_t secs;
    (void)*(const volatile char *)mcp_tag_selftest;
    uint8_t sel;
    if (s == NULL || h == NULL || s->cmd == NULL || payload == NULL) {
        return 1;
    }
    if (s->role != MCP_ROLE_CONTROL && s->role != MCP_ROLE_BULK) {
        return (session_err(s, MCP_E_UNSUPPORTED, h->type) != 0) ? 1 : 0;
    }
    if (h->len == 5u) {
        sel = payload[0];
        secs = rd_u32(payload + 1);
        if (sel == SELFTEST_FAKE_HASH || sel == SELFTEST_FAKE_STALL) {
            (void)session_err(s, MCP_E_BAD_FRAME, sel); /* a job selector in the short form */
            return 1;
        }
#ifdef MCP_SELFTEST_TIMING
        if (sel == SELFTEST_TIMING) {
            return selftest_timing(s);
        }
        if (sel == SELFTEST_LEVERS) {
            return selftest_levers(s, secs);
        }
        if (sel == SELFTEST_SENDTEST || sel == SELFTEST_BURST) {
            return selftest_bulk(s, sel, secs);
        }
#endif
#ifdef MCP_RADIO
        if (sel == 4u) { /* a radio off in force owns the radio: SELFTEST 4 waits (PROTOCOL.md SELFTEST) */
            PlatRadioState rst;
            memset(&rst, 0, sizeof rst);
            if (plat_radio_state(&rst) == PLAT_OK && rst.phase != RADIO_PH_IDLE) {
                return (session_err(s, MCP_E_BUSY, RADIO_BUSY_OFF) != 0) ? 1 : 0;
            }
        }
#endif
        if (sel >= 1u && sel <= 5u && s->cmd->selftest_glue != NULL) {
            int g = s->cmd->selftest_glue(sel, secs);
            if (g == 0) {
                return (session_ok(s, NULL, 0u) != 0) ? 1 : 0;
            }
            return (session_err(s, g == PLAT_E_INVAL ? MCP_E_TOO_BIG : g == PLAT_E_NOSYS ? MCP_E_UNSUPPORTED : MCP_E_IO, sel) != 0)
                       ? 1 : 0;
        }
        return (session_err(s, MCP_E_UNSUPPORTED, sel) != 0) ? 1 : 0;
    }
    if (h->len != 21u) {
        (void)session_err(s, MCP_E_BAD_FRAME, h->type);
        return 1;
    }
    sel = payload[16];
    secs = (s->cmd->test_job_secs != 0u) ? s->cmd->test_job_secs : rd_u32(payload + 17);
    if (sel >= SELFTEST_TIMING && sel <= SELFTEST_BURST) {
        (void)session_err(s, MCP_E_BAD_FRAME, sel); /* a short-form selector in the long form */
        return 1;
    }
    if (sel != SELFTEST_FAKE_HASH && sel != SELFTEST_FAKE_STALL) {
        return (session_err(s, MCP_E_UNSUPPORTED, sel) != 0) ? 1 : 0;
    }
    if (secs == 0u || secs > SELFTEST_MAX_S) {
        return (session_err(s, MCP_E_TOO_BIG, secs) != 0) ? 1 : 0;
    }
    return cmd_s_accept(s, h, payload, (sel == SELFTEST_FAKE_HASH) ? JOB_HASH : JOB_OTHER, sel, secs);
#else
    (void)payload;
    return (s != NULL && h != NULL && session_err(s, MCP_E_UNSUPPORTED, h->type) == 0) ? 0 : 1;
#endif
}

static void start_fake_job(CmdCtx *c, CmdPend *p)
{
    uint32_t now = plat_now_ms();
    plat_lock(); /* B1: STATUS, PROGRESS and the hold mask read these */
    memset(&c->job, 0, sizeof c->job);
    c->job.active = 1;
    c->job.kind = p->kind;
    c->job.slot = (uint8_t)(p - c->pend);
    c->job.start_ms = now;
    c->job.call_start_ms = now;
    c->job.end_ms = now + p->arg32 * 1000u;
    c->job.total = p->arg32;
    c->link.bulk_running = 1; /* the fake stands for a bulk job: a sleep hold reason, REBOOT says BUSY */
    plat_unlock();
}

void cmd_job_tick(CmdCtx *c, CmdPend *p, int *finished)
{
    uint32_t now = plat_now_ms();
    uint32_t el = now - c->job.start_ms;
    *finished = 0;
    if (cmd_fs_is_type(p->type)) {
        cmd_fs_job_tick(c, p, finished); /* M6a: FS_HASH and the resume hash of a write */
        return;
    }
    if ((int32_t)(now - c->job.end_ms) >= 0) {
        plat_lock();
        c->job.active = 0;
        c->link.bulk_running = 0;
        plat_unlock();
        cmd_pend_ok(p, NULL, 0u);
        *finished = 1;
        return;
    }
    plat_lock();
    c->job.done = el / 1000u;
    c->job.call_start_ms = (p->arg8 == SELFTEST_FAKE_HASH) ? (now - el % 1000u) : c->job.start_ms;
    plat_unlock();
}

/* ---- the worker's entry points ---------------------------------------------------------------------------------- */

int cmd_exec_sys(CmdCtx *c, CmdPend *p)
{
    uint32_t detail;
    unsigned code;
    switch (p->type) {
    case CMD_T_REBOOT:
        code = reboot_refusal(c, p->arg8, &detail); /* a job may have begun since the command was accepted */
        if (code != 0u) {
            cmd_pend_err(p, code, detail);
        } else {
            p->post = 1u; /* journal begin -> reply OK -> stop path -> journal done -> reset */
            p->reply_close = 1u;
            cmd_pend_ok(p, NULL, 0u);
        }
        return 0;
    case CMD_T_SELF_REMOVE:
        run_self_remove(c, p);
        return 0;
    case CMD_T_CLOCK_SET:
        run_clock_set(c, p);
        return 0;
    case CMD_T_SELFTEST:
        start_fake_job(c, p);
        return 1;
    default:
        cmd_pend_err(p, MCP_E_UNSUPPORTED, p->type);
        return 0;
    }
}

/* REBOOT after OK: disarm what the link armed, the stop path, `done`, the reset or power-off call (returns only on failure).
 * Without force the running title is read once more first, as in cmd_post_app: an application opened since the worker's
 * check, or a read that fails, ends it with RUNNING_TITLE and nothing is stopped (OPEN-APP L3). */
int cmd_post_sys(CmdCtx *c, CmdPend *p)
{
    PlatArmResult r;
    uint64_t run = 0u;
    int rc;
    if ((p->arg8 & REBOOT_FORCE) == 0u && (plat_running_title(&run) != PLAT_OK || run != 0u)) {
        cmd_journal_done(c, p, MCP_E_RUNNING_TITLE);
        return PLAT_OK;
    }
    memset(&r, 0, sizeof r);
    (void)plat_disarm(PLAT_ARM_INPUT | PLAT_ARM_DEBUGGER, &r);
    rc = plat_stop_link();
    if (rc != PLAT_OK) {
        cmd_journal_done(c, p, MCP_E_IO);
        return rc;
    }
    cmd_journal_done(c, p, 0u);
    return plat_reboot((p->arg8 & REBOOT_OFF) != 0u);
}

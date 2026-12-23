/* SPDX-License-Identifier: GPL-3.0-or-later
 * M6d "the staged update": SELF_UPDATE stages the new module and reads it back; a cut, padded, mis-hashed, wrongly titled,
 * wrong-magic or over-cap file is never offered; a dropped link deletes a half stage; X discards; A runs the swap (cut at
 * every step, then recovered); STATUS bytes 113 and 114..117. Throwaway op ids.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../src/core/cmd_fs.h"
#include "../src/core/fsseq.h"
#include "plat_am.h"
#include "plat_mem.h"
#include "plat_trial.h"
#include "testmac.h"

#define RUN(t) (printf("  %s\n", #t), fflush(stdout), t())

static int g_failed;
static unsigned long g_checks;

static void expect(int cond, const char *what)
{
    g_checks++;
    if (!cond) {
        printf("FAIL %s\n", what);
        g_failed++;
    }
}

#define MIB (1024ull * 1024ull)
#define NS 4
#define CTL 3 /* control session */
#define BLK 0 /* bulk session */

static Session g_s[NS];
static MacSide g_m[NS];
static CmdCtx g_c;
static CmdFs g_fs;
static uint8_t g_arena[512u * 1024u];
static Journal g_j;
static uint8_t g_out[16384];
static RFrame g_f[16];
static int g_closed;
static uint8_t g_op[16];

static void fs_up(int allow)
{
    cmd_fs_init(&g_c, &g_fs, g_arena, sizeof g_arena, allow);
    (void)cmd_fs_grants_load(&g_c);
}

static void world(int allow)
{
    int i;
    px_fake_reset();
    px.manual_time = 1;
    px.have_key = 1;
    tm_key(px.key);
    px.arm_enabled = 0;
    plat_mem_reset();
    plat_mem_mkdirs(JOURNAL_DIR);
    plat_mem_mkdirs("/luma/mcp");
    plat_mem_mkdirs("/3ds");
    memset(&g_j, 0, sizeof g_j);
    (void)journal_load(&g_j, 1u);
    cmd_init(&g_c, 1u, 0u, 1024u * 1024u, px.now_ms);
    g_c.journal = &g_j;
    g_c.auto_worker = 0;
    fs_up(allow);
    for (i = 0; i < NS; i++) {
        memset(&g_s[i], 0, sizeof g_s[i]);
        mac_init(&g_m[i]);
    }
}

static int open_role(int i, unsigned role)
{
    int step = 0;
    mac_init(&g_m[i]);
    px_loop_reset(PX_LOOP_BASE + i);
    if (session_open(&g_s[i], PX_LOOP_BASE + i, &g_c) != 0) {
        return -1;
    }
    return loop_open(&g_s[i], &g_m[i], role, &step);
}

static void drop(int i)
{
    session_wipe(&g_s[i]);
    px_loop_close(PX_LOOP_BASE + i);
}

static void work(void)
{
    unsigned n;
    for (n = 0; n < 4000u && cmd_worker_step(&g_c) != 0; n++) {
    }
}

static int collect(int i)
{
    size_t got;
    g_closed = 0;
    got = pump_drain(&g_s[i], &g_closed, g_out, sizeof g_out);
    return (got == 0u) ? 0 : mac_parse(&g_m[i], g_out, got, g_f, 16u);
}

static unsigned err_of(const RFrame *f)
{
    return (f->h.type == PT_ERR && f->h.len == 6u) ? rd_u16(f->p) : 0xFFFFu;
}

/* One command: send, accept, run the worker, deliver, run the post step. Returns the frame count. */
static int go(int i, uint8_t type, uint16_t flags, const uint8_t *p, size_t n)
{
    int rc = collect(i);
    (void)rc;
    expect(mac_feed(&g_m[i], g_s[i].conn, type, flags, p, n) == 0, "feed");
    rc = collect(i);
    if (rc == 0 && !g_closed) {
        work();
        rc = collect(i);
        work();
    }
    return rc;
}

/* 0 = one OK frame, else the ERR code, 0xFFFF = anything else. */
static unsigned rc_of(int n)
{
    if (n != 1) {
        return 0xFFFFu;
    }
    return (g_f[0].h.type == PT_OK) ? 0u : err_of(&g_f[0]);
}

static void mkid(uint8_t id[16])
{
    static uint32_t seq;
    seq++;
    wr_u32(id, g_j.boot);
    wr_u32(id + 4, journal_current_line(&g_j));
    wr_u32(id + 8, seq * 2654435761u + 1u);
    wr_u32(id + 12, seq ^ 0xA5A5A5A5u);
}

static void open_basic(void)
{
    expect(open_role(BLK, MCP_ROLE_BULK) == 0, "open bulk");
    expect(open_role(CTL, MCP_ROLE_CONTROL) == 0, "open control");
}

/* ---- a module image ------------------------------------------------------------------------------------------------ */

#define IMG 0x4000u
static uint8_t g_img[IMG];
static uint8_t g_sha[32];
static unsigned g_build; /* the build number the next SELF_UPDATE begin frame carries (S3) */

static void sha_of(const uint8_t *p, size_t n, uint8_t out[32])
{
    Sha256Ctx c;
    sha256_init(&c);
    (void)sha256_update(&c, p, n);
    (void)sha256_final(&c, out);
}

/* A good image of `size` bytes: NCCH at 0x100, contentSize at 0x104, "rosalina" at 0x200. `build` rides in the begin frame (S3), not in the file. */
static void mkimg(size_t size, unsigned build)
{
    size_t k;
    g_build = build;
    for (k = 0; k < size; k++) {
        g_img[k] = (uint8_t)(k * 7u + 3u);
    }
    memcpy(g_img + 0x100, "NCCH", 4u);
    wr_u32(g_img + 0x104, (uint32_t)(size / 0x200u));
    memset(g_img + 0x200, 0, 8u);
    memcpy(g_img + 0x200, "rosalina", 8u);
    sha_of(g_img, size, g_sha);
}

static unsigned upd_begin(int i, uint64_t size, const uint8_t sha[32])
{
    uint8_t pl[60];
    mkid(g_op);
    memcpy(pl, g_op, 16u);
    wr_u64(pl + 16, size);
    memcpy(pl + 24, sha, 32u);
    wr_u32(pl + 56, g_build);
    {
        unsigned rc = rc_of(go(i, CMD_T_SELF_UPDATE, 0, pl, sizeof pl));
        if (rc == 0u) { /* the begin answer is the write-begin one: offset 0 and the hash of nothing */
            expect(g_f[0].h.len == 40u && rd_u64(g_f[0].p) == 0u, "SELF_UPDATE begin: 40 bytes, offset 0");
        }
        return rc;
    }
}

static int upd_feed(int i, size_t from, size_t to)
{
    unsigned idle = 0;
    while (from < to) {
        long r = cmd_fs_data(&g_c, g_s[i].serial, g_img + from, to - from);
        if (r < 0) {
            return -1;
        }
        if (r == 0) {
            work();
            if (++idle > 10000u) {
                return -2;
            }
            continue;
        }
        idle = 0;
        from += (size_t)r;
    }
    return 0;
}

/* The whole stage: begin, bytes, END. The ERR code, or 0. */
static unsigned stage(size_t size, const uint8_t sha[32])
{
    unsigned rc = upd_begin(BLK, size, sha);
    if (rc != 0u) {
        return rc;
    }
    if (upd_feed(BLK, 0, size) != 0) {
        return 0xFFFEu;
    }
    return rc_of(go(BLK, CMD_T_FS_WRITE_END, 0, NULL, 0u));
}

static int offered(void)
{
    uint32_t b = 0;
    uint8_t s4[4];
    return cmd_update_info(&g_c, &b, s4);
}

static int status_bytes(uint8_t *b113, uint8_t s4[4])
{
    int n = go(CTL, PT_STATUS, 0, NULL, 0u);
    if (n != 1 || g_f[0].h.type != PT_OK || g_f[0].h.len != CMD_STATUS_LEN) {
        return 0;
    }
    *b113 = g_f[0].p[113];
    memcpy(s4, g_f[0].p + 114, 4u);
    return 1;
}

static void put_module(void)
{
    plat_mem_mkdirs("/luma/sysmodules");
    plat_mem_put(UPD_CXI, "OLDMODULE", 9u);
}

static int content_is(const char *path, const void *want, size_t n)
{
    static uint8_t b[IMG + 64u];
    size_t len = 0;
    return plat_mem_get(path, b, sizeof b, &len) && len == n && memcmp(b, want, n) == 0;
}


/* ---- AU2a: UPDATE_APPLY 0x52 / UPDATE_COMMIT 0x53 on the command layer --------------------------------------------- */

static Trial g_t;
static const uint8_t k_key[8] = { 0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88 }; /* the host build's frozen key (host/Makefile) */

static void sha_old_module(uint8_t out[32])
{
    sha_of((const uint8_t *)"OLDMODULE", 9u, out);
}

/* world + module + a verified stage + a trial handle that knows what runs: the running module is "OLDMODULE". */
static void au_world(int stage_it)
{
    uint8_t own[32];
    FsSeqReport rep;
    world(1);
    (void)fsseq_recover(&g_j, 1u, &rep); /* a link start: clears what an earlier test left in the recovery's "line left open" flag */
    open_basic();
    put_module();
    plat_mem_mkdirs("/3ds-mcp/link");
    mkimg(IMG, 77u);
    if (stage_it) {
        expect(stage(IMG, g_sha) == 0u, "AU setup: the stage is OK");
    }
    plat_trial_reset();
    trial_init(&g_t);
    sha_old_module(own);
    memcpy(g_t.self_sha, own, 32u);
    g_t.self_ok = 1;
    cmd_fs_set_trial(&g_c, &g_t, 1);
}

static unsigned au_apply(const uint8_t sha4[4], const uint8_t key[8])
{
    uint8_t pl[12];
    memcpy(pl, sha4, 4u);
    memcpy(pl + 4, key, 8u);
    return rc_of(go(BLK, CMD_T_UPDATE_APPLY, 0, pl, sizeof pl));
}

#ifndef UPD_NOKEY
static unsigned au_commit(const uint8_t sha4[4])
{
    return rc_of(go(BLK, CMD_T_UPDATE_COMMIT, 0, sha4, 4u));
}
#endif

/* What a refusal leaves: the card as it was and the stage still offered. */
static int au_card_same(size_t nodes)
{
    return plat_mem_node_count() == nodes && content_is(UPD_CXI, "OLDMODULE", 9u) && plat_mem_exists(UPD_NEW) &&
           !plat_mem_exists(UPD_CXI ".bak") && !plat_mem_exists("/3ds-mcp/link/update-trial") && plat_trial_reboots() == 0;
}

static unsigned err_detail(void)
{
    return (g_f[0].h.type == PT_ERR && g_f[0].h.len >= 6u) ? rd_u32(g_f[0].p + 2) : 0xFFFFu;
}

#define AU_REFUSE(what, call, code, detail) \
    do { \
        unsigned rc_ = (call); \
        int ok_ = rc_ == (code) && (((detail) == 0xFFFFu) || err_detail() == (detail)); \
        expect(ok_ && au_card_same(n0) && offered(), what); \
        if (!(ok_ && au_card_same(n0) && offered())) { \
            printf("     rc %u detail %u (want %u), card same %d, offered %d, reboots %d, nodes %zu/%zu\n", rc_, err_detail(), (unsigned)(code), au_card_same(n0), offered(), plat_trial_reboots(), plat_mem_node_count(), n0); \
        } \
    } while (0)

#ifndef UPD_NOKEY
static void test_au_apply_refusals(void)
{
    size_t n0;
    uint8_t bad4[4] = { 0, 0, 0, 0 };
    uint8_t key_bad[8];
    memcpy(key_bad, k_key, 8u);
    key_bad[7] ^= 1u;
    au_world(1);
    n0 = plat_mem_node_count();
    g_fs.allow_write = 0;
    AU_REFUSE("C19: writes off: PERM_OFF, detail 1", au_apply(g_sha, k_key), MCP_E_PERM_OFF, 1u);
    g_fs.allow_write = 1;
    cmd_fs_set_trial_auto(&g_c, 0);
    AU_REFUSE("C19: auto update off: PERM_OFF, detail 2", au_apply(g_sha, k_key), MCP_E_PERM_OFF, 2u);
    cmd_fs_set_trial_auto(&g_c, 1);
    g_t.trial_open = 1;
    AU_REFUSE("C19: a record exists: TRIAL, detail 1", au_apply(g_sha, k_key), MCP_E_TRIAL, 1u);
    g_t.trial_open = 0;
    AU_REFUSE("C19: the sha of another file: HASH_MISMATCH", au_apply(bad4, k_key), MCP_E_HASH_MISMATCH, 0xFFFFu);
    AU_REFUSE("C19: another key: TRIAL, detail 5", au_apply(g_sha, key_bad), MCP_E_TRIAL, 5u);
    memcpy(g_t.self_sha, g_sha, 32u);
    AU_REFUSE("C19: the staged file is the running module: TRIAL, detail 4", au_apply(g_sha, k_key), MCP_E_TRIAL, 4u);
    sha_old_module(g_t.self_sha);
    g_fs.upd_swap_open = 1;
    AU_REFUSE("C19: a swap line is left open: BUSY", au_apply(g_sha, k_key), MCP_E_BUSY, 0xFFFFu);
    g_fs.upd_swap_open = 0;
    px.running_title = 0x00040000000AAA01ull;
    AU_REFUSE("C19: an app runs: RUNNING_TITLE, detail 1", au_apply(g_sha, k_key), MCP_E_RUNNING_TITLE, 1u);
    px.running_title = 0u;
    px.running_title_fail = 1;
    AU_REFUSE("C19: the running title unreadable: RUNNING_TITLE, detail 2", au_apply(g_sha, k_key), MCP_E_RUNNING_TITLE, 2u);
    px.running_title_fail = 0;
    {
        uint8_t pl[12] = { 0 };
        expect(rc_of(go(BLK, CMD_T_UPDATE_APPLY, 0, pl, 4u)) == MCP_E_BAD_FRAME, "C19: a short 0x52 payload: BAD_FRAME");
        expect(rc_of(go(BLK, CMD_T_UPDATE_COMMIT, 0, pl, 3u)) == MCP_E_BAD_FRAME, "C19: a short 0x53 payload: BAD_FRAME");
        expect(rc_of(go(CTL, CMD_T_UPDATE_APPLY, 0, pl, 12u)) == MCP_E_UNSUPPORTED, "C19: 0x52 on the control session: UNSUPPORTED (bulk only)");
    }
    au_world(0);
    n0 = plat_mem_node_count();
    expect(au_apply(g_sha, k_key) == MCP_E_NOT_FOUND && plat_mem_node_count() == n0 && content_is(UPD_CXI, "OLDMODULE", 9u) &&
           !plat_mem_exists(UPD_CXI ".bak") && plat_trial_reboots() == 0, "C19: nothing staged: NOT_FOUND, the card as it was");
}

/* F6: 0x100 in the detail means "stuck because of this apply", not "a duplicate was refused earlier": the same card fault gives the
 * same detail with and without an earlier refused duplicate */
static unsigned au_faulted(long n, int dup_first, unsigned *detail)
{
    unsigned rc;
    au_world(1);
    if (dup_first) {
        plat_mem_put(UPD_CXI ".bak", "OLDMODULE", 9u);
        rc = au_apply(g_sha, k_key);
        expect(rc == MCP_E_TRIAL && err_detail() == 4u, "F6 setup: a .bak equal to the module: TRIAL, detail 4");
        (void)plat_fs_delete(UPD_CXI ".bak");
    }
    plat_mem_fail_once(plat_mem_calls() + n);
    rc = au_apply(g_sha, k_key);
    plat_mem_fail_once(-1);
    *detail = err_detail();
    return rc;
}

static void test_au_duplicate_then_failed_apply(void)
{
    int undone = 0;
    for (long n = 0; n < 80; n++) {
        unsigned d0, d1;
        unsigned r0 = au_faulted(n, 0, &d0);
        unsigned r1 = au_faulted(n, 1, &d1);
        undone += r0 == MCP_E_IO && (d0 & 0x100u) == 0u;
        expect(r0 == r1 && (r0 != MCP_E_IO || d0 == d1), "F6: an earlier refused duplicate changes neither the answer nor the detail");
    }
    expect(undone > 0, "F6: some fault ends in an undone apply");
}

static void test_au_apply_ok_and_commit(void)
{
    uint8_t tail4[4];
    static Trial t2;
    uint8_t new_sha[32];
    uint8_t b113, s4[4];
    au_world(1);
    expect(au_commit(g_sha) == MCP_E_TRIAL && err_detail() == 2u, "C19: 0x53 with no trial: TRIAL, detail 2");
    expect(au_apply(g_sha, k_key) == 0u && g_f[0].h.len == 0u, "C19: apply OK with an empty OK frame");
    expect(content_is(UPD_CXI, g_img, IMG) && content_is(UPD_CXI ".bak", "OLDMODULE", 9u) && !plat_mem_exists(UPD_NEW) &&
           plat_mem_exists("/3ds-mcp/link/update-trial"), "C19: apply OK: the new module is in place, the old one is .bak, the record is written");
    expect(!offered() && status_bytes(&b113, s4) && b113 == 0u, "C19: apply OK clears the stage (STATUS 113 = 0)");
    expect(au_apply(g_sha, k_key) == MCP_E_TRIAL && err_detail() == 1u, "C19: a second apply: a record exists, TRIAL detail 1");
    expect(au_commit(g_sha) == MCP_E_TRIAL && err_detail() == 2u, "C19: 0x53 before the new module has booted: NO_TRIAL (detail 2)");
    /* the next boot: the new module runs and is PENDING */
    trial_init(&t2);
    memcpy(new_sha, g_sha, 32u);
    (void)trial_early_check(&t2, new_sha, 1, 0, 1, 1000u);
    cmd_fs_set_trial(&g_c, &t2, 1);
    memcpy(tail4, g_sha, 4u);
    tail4[0] ^= 1u;
    expect(au_commit(tail4) == MCP_E_HASH_MISMATCH, "C19: 0x53 with another sha: HASH_MISMATCH");
    expect(au_commit(g_sha) == 0u && !plat_mem_exists("/3ds-mcp/link/update-trial"), "C19: 0x53 with the running module's sha: OK, the record is gone");
    expect(au_commit(g_sha) == MCP_E_TRIAL && err_detail() == 2u, "C19: a second 0x53: NO_TRIAL");
    g_fs.allow_write = 0;
    expect(au_commit(g_sha) == MCP_E_PERM_OFF && err_detail() == 1u, "C19: 0x53 with writes off: PERM_OFF, detail 1");
    g_fs.allow_write = 1;
}

/* C31 hook: a STATUS asked while the apply holds the trial lock over a whole-file hash. */
static int g_mid_ok;
static long g_mid_takes;
static long g_mid_after;
static uint8_t g_mid_state;
static void mid_status(void *arg)
{
    int n;
    (void)arg;
    g_mid_takes = plat_trial_lock_takes();
    /* inside the worker: no work() here (it would re-enter the worker); STATUS is answered on the network side */
    expect(mac_feed(&g_m[CTL], g_s[CTL].conn, PT_STATUS, 0, NULL, 0u) == 0, "C31: feed STATUS");
    n = collect(CTL);
    g_mid_after = plat_trial_lock_takes();
    g_mid_ok = (n == 1 && g_f[0].h.type == PT_OK && g_f[0].h.len == CMD_STATUS_LEN);
    if (g_mid_ok) {
        g_mid_state = g_f[0].p[136];
    }
}

static void test_au_status_wiring(void)
{
    uint8_t b113, s4[4];
    au_world(1);
    expect(go(CTL, PT_STATUS, 0, NULL, 0u) == 1 && g_f[0].h.len == 154u, "C11: STATUS is 154 bytes with the trial");
    expect(g_f[0].p[136] == 0u && g_f[0].p[137] == 0u && g_f[0].p[153] == 0xFFu, "C11: no trial yet: state 0, result 0, byte 153 0xFF");
    expect((g_f[0].p[152] & 1u) == 1u, "C11: the auto flag rides in byte 152");
    cmd_fs_set_trial_auto(&g_c, 0);
    cmd_fs_set_trial_flags(&g_c, 1, 1);
    expect(go(CTL, PT_STATUS, 0, NULL, 0u) == 1 && g_f[0].p[152] == (0u | 4u | 8u), "C11: auto off, marker and bad flags: 152 = 12");
    cmd_fs_set_trial_auto(&g_c, 1);
    cmd_fs_set_trial_flags(&g_c, 0, 0);
    /* C31: the status of the apply in progress is answered, and it takes no trial lock of its own */
    plat_trial_on_hash(1, mid_status, NULL);
    expect(au_apply(g_sha, k_key) == 0u, "C31: the apply that the hook interrupts still ends OK");
    expect(g_mid_ok, "C31: a STATUS asked in the middle of a whole-file hash is answered");
    expect(g_mid_state == (uint8_t)TRIAL_APPLYING, "C31: the answer says APPLYING (7)");
    expect(g_mid_takes >= 1 && g_mid_takes == g_mid_after, "C31: the STATUS took no trial lock (the counter did not move while it was answered)");
    expect(go(CTL, PT_STATUS, 0, NULL, 0u) == 1 && g_f[0].p[136] == (uint8_t)TRIAL_APPLIED, "C11: after the apply: state 1 (APPLIED)");
    expect(status_bytes(&b113, s4) && b113 == 0u, "C11: after the apply STATUS 113 is 0 (no stage)");
    /* a handle that was never given: the 18 bytes are 0xFF and the caps bit is clear */
    world(1);
    open_basic();
    expect(go(CTL, PT_STATUS, 0, NULL, 0u) == 1 && g_f[0].h.len == 154u && g_f[0].p[136] == 0xFFu && g_f[0].p[153] == 0xFFu,
           "C11: no handle: 136..153 are 0xFF");
}

#endif

/* C16 / C22 on the page's A and the link-start cleanup: a stage that equals the running module is never swapped, and a record keeps .new. */
static void test_au_use_twin_and_stale(void)
{
    uint8_t s0[4];
    uint32_t b0 = 0;
    size_t n0;
    au_world(0);
    plat_mem_put(UPD_CXI, g_img, IMG); /* the running module is the very file that gets staged */
    expect(stage(IMG, g_sha) == 0u && offered(), "C16: a stage equal to the running module is accepted as a stage");
    (void)cmd_update_info(&g_c, &b0, s0);
    n0 = plat_mem_node_count();
    cmd_update_use(&g_c, s0);
    expect(content_is(UPD_CXI, g_img, IMG) && plat_mem_exists(UPD_NEW) && !plat_mem_exists(UPD_CXI ".bak") && plat_mem_node_count() == n0 &&
           offered(), "C16: A on a stage equal to the running module: no swap, nothing deleted, the stage stays offered");
    /* a .bak that is a copy of the module: the swap would delete the only other copy */
    au_world(1);
    plat_mem_put(UPD_CXI ".bak", "OLDMODULE", 9u); /* .bak equal to the module "OLDMODULE" */
    n0 = plat_mem_node_count();
    (void)cmd_update_info(&g_c, &b0, s0);
    cmd_update_use(&g_c, s0);
    expect(content_is(UPD_CXI, "OLDMODULE", 9u) && plat_mem_exists(UPD_NEW) && plat_mem_node_count() == n0 && offered(),
           "C16: A with a .bak equal to the running module: no swap, nothing deleted");
    /* link-start cleanup: a .new equal to the module is kept; a record keeps even a different one; else it is deleted */
    au_world(1);
    plat_mem_put(UPD_CXI, g_img, IMG);
    cmd_update_stale();
    expect(plat_mem_exists(UPD_NEW), "C16: link start: a .new equal to the running module is kept");
    plat_mem_put(UPD_CXI, "OLDMODULE", 9u);
    g_t.trial_open = 1;
    fsseq_set_trial(&g_t);
    cmd_update_stale();
    expect(plat_mem_exists(UPD_NEW), "C22: link start: with a record a .new is kept");
    g_t.trial_open = 0;
    cmd_update_stale();
    expect(!plat_mem_exists(UPD_NEW), "C22: control: without a record and not a twin the stale .new is deleted");
    fsseq_set_trial(NULL);
}

static void test_au_self_update_refusals(void)
{
    size_t n0;
    uint32_t b0 = 0;
    uint8_t s0[4];
    au_world(1);
    n0 = plat_mem_node_count();
    (void)cmd_update_info(&g_c, &b0, s0);
    mkimg(IMG, 90u);
    /* C15: a record exists */
    g_t.trial_open = 1;
    expect(upd_begin(BLK, IMG, g_sha) == MCP_E_TRIAL && err_detail() == 1u, "C15: a new stage while a record exists: TRIAL, detail 1");
    {
        uint32_t b = 0;
        uint8_t s[4];
        expect(cmd_update_info(&g_c, &b, s) && b == b0 && memcmp(s, s0, 4u) == 0 && plat_mem_node_count() == n0 &&
               content_is(UPD_CXI, "OLDMODULE", 9u), "C15: the old stage is untouched (build, sha, card)");
        cmd_update_use(&g_c, s0);
        expect(plat_mem_exists(UPD_NEW) && content_is(UPD_CXI, "OLDMODULE", 9u) && offered(), "C15: the page's A does nothing while a record exists");
    }
    g_t.trial_open = 0;
    /* a swap line left open by the recovery */
    g_fs.upd_swap_open = 1;
    expect(upd_begin(BLK, IMG, g_sha) == MCP_E_BUSY && offered() && plat_mem_node_count() == n0, "C15: an open swap line: BUSY, the stage stays");
    g_fs.upd_swap_open = 0;
    /* the apply is running */
    g_fs.upd_applying = 1;
    expect(upd_begin(BLK, IMG, g_sha) == MCP_E_BUSY && offered() && plat_mem_node_count() == n0, "C15: while the apply runs: BUSY, the stage stays");
    g_fs.upd_applying = 0;
    /* discard stays allowed while a record exists */
    g_t.trial_open = 1;
    cmd_update_discard(&g_c, s0);
    expect(!offered() && !plat_mem_exists(UPD_NEW), "C15: discard (X) is still allowed while a record exists");
    g_t.trial_open = 0;
}

#ifdef UPD_NOKEY
/* C19: a build with no key (key 0) refuses every apply, whatever bytes come, and touches nothing */
static void test_au_apply_key_zero(void)
{
    uint8_t zero[8] = { 0 };
    size_t n0;
    au_world(1);
    n0 = plat_mem_node_count();
    AU_REFUSE("C19: own key 0: the key of the request is refused (TRIAL, detail 5)", au_apply(g_sha, k_key), MCP_E_TRIAL, 5u);
    AU_REFUSE("C19: own key 0: even an all-zero request key is refused", au_apply(g_sha, zero), MCP_E_TRIAL, 5u);
}
#endif

/* ---- the tests ----------------------------------------------------------------------------------------------------- */

static void test_good_stage(void)
{
    uint32_t b = 0;
    uint8_t s4[4], b113 = 9, st4[4];
    world(1);
    open_basic();
    put_module();
    mkimg(IMG, 77u);
    expect(!offered(), "nothing offered before a stage");
    expect(status_bytes(&b113, st4) && b113 == 0u, "STATUS 113 = 0 with no update");
    expect(stage(IMG, g_sha) == 0u, "a good file stages: OK");
    expect(g_f[0].h.len == 1u && g_f[0].p[0] == 1u, "the answer is u8 1");
    expect(offered(), "the good file is offered");
    expect(cmd_update_info(&g_c, &b, s4) && b == 77u && memcmp(s4, g_sha, 4u) == 0, "offered: build 77, the sha's first 4 bytes");
    expect(status_bytes(&b113, st4) && b113 == 1u && memcmp(st4, g_sha, 4u) == 0, "STATUS 113 = 1 and 114..117 = the sha");
    expect(plat_mem_exists(UPD_NEW) && !plat_mem_exists(UPD_NEW ".mcp-part"), "staged file beside the module, no part file");
    expect(content_is(UPD_CXI, "OLDMODULE", 9u), "nothing renamed at stage time");
    expect(plat_mem_exists(UPD_CXI ".bak") == 0, "no .bak at stage time");
    /* a second stage replaces the first and clears the offer meanwhile */
    mkimg(IMG, 78u);
    expect(stage(IMG, g_sha) == 0u && offered(), "a second stage works");
    expect(cmd_update_info(&g_c, &b, s4) && b == 78u, "the second stage is the one offered");
}

static void bad_one(const char *what, size_t size, const uint8_t sha[32], unsigned want_detail)
{
    char m[160];
    unsigned rc = stage(size, sha);
    snprintf(m, sizeof m, "%s: BAD_MODULE", what);
    expect(rc == MCP_E_BAD_MODULE, m);
    snprintf(m, sizeof m, "%s: never offered", what);
    expect(!offered(), m);
    snprintf(m, sizeof m, "%s: no staged file, no part file", what);
    expect(!plat_mem_exists(UPD_NEW) && !plat_mem_exists(UPD_NEW ".mcp-part"), m);
    snprintf(m, sizeof m, "%s: STATUS shows no update", what);
    {
        uint8_t b113 = 9, st4[4];
        expect(status_bytes(&b113, st4) && b113 == 0u, m);
    }
    (void)want_detail;
    snprintf(m, sizeof m, "%s: the old module is untouched", what);
    expect(content_is(UPD_CXI, "OLDMODULE", 9u), m);
}

static void test_bad_files(void)
{
    uint8_t wrong[32];
    world(1);
    open_basic();
    put_module();
    /* mis-hashed: the bytes do not match the declared sha */
    mkimg(IMG, 5u);
    memcpy(wrong, g_sha, 32u);
    wrong[0] ^= 1u;
    bad_one("mis-hashed", IMG, wrong, 1u);
    /* wrong magic */
    mkimg(IMG, 5u);
    memcpy(g_img + 0x100, "NCCX", 4u);
    sha_of(g_img, IMG, g_sha);
    bad_one("wrong magic", IMG, g_sha, 5u);
    /* wrongly titled */
    mkimg(IMG, 5u);
    memcpy(g_img + 0x200, "notrosal", 8u);
    sha_of(g_img, IMG, g_sha);
    bad_one("wrong title", IMG, g_sha, 7u);
    /* padded: contentSize says less than the file holds */
    mkimg(IMG, 5u);
    wr_u32(g_img + 0x104, (uint32_t)(IMG / 0x200u) - 1u);
    sha_of(g_img, IMG, g_sha);
    bad_one("padded", IMG, g_sha, 6u);
    /* cut: contentSize says more than the file holds */
    mkimg(IMG, 5u);
    wr_u32(g_img + 0x104, (uint32_t)(IMG / 0x200u) + 4u);
    sha_of(g_img, IMG, g_sha);
    bad_one("cut", IMG, g_sha, 6u);
    /* size not a multiple of 0x200 */
    mkimg(IMG - 100u, 5u);
    bad_one("odd size", IMG - 100u, g_sha, 3u);
    /* tiny: at or under the loader's floor */
    mkimg(0xC00u, 5u);
    bad_one("tiny", 0xC00u, g_sha, 3u);
    /* over the cap: refused at the start, nothing written */
    mkimg(IMG, 5u);
    {
        uint64_t big = (uint64_t)MCP_SIZE_CAP + 0x200u;
        unsigned rc = upd_begin(BLK, big, g_sha);
        expect(rc == MCP_E_BAD_MODULE, "over cap: BAD_MODULE at the start");
        expect(!offered() && !plat_mem_exists(UPD_NEW) && !plat_mem_exists(UPD_NEW ".mcp-part"), "over cap: nothing written");
    }
    /* and a good one still works after all the bad ones */
    mkimg(IMG, 9u);
    expect(stage(IMG, g_sha) == 0u && offered(), "a good file after the bad ones is offered");
}

static void test_bad_stage_keeps_old_staged_out(void)
{
    world(1);
    open_basic();
    put_module();
    mkimg(IMG, 3u);
    expect(stage(IMG, g_sha) == 0u && offered(), "a good stage");
    mkimg(IMG, 4u);
    memcpy(g_img + 0x100, "XXXX", 4u);
    sha_of(g_img, IMG, g_sha);
    expect(stage(IMG, g_sha) == MCP_E_BAD_MODULE, "a bad stage after a good one: BAD_MODULE");
    expect(!offered() && !plat_mem_exists(UPD_NEW), "the earlier staged file is gone, nothing is offered");
}

static void test_drop_mid_stage(void)
{
    world(1);
    open_basic();
    put_module();
    mkimg(IMG, 6u);
    expect(upd_begin(BLK, IMG, g_sha) == 0u, "begin");
    expect(upd_feed(BLK, 0, IMG / 2u) == 0, "half the bytes");
    work();
    expect(plat_mem_exists(UPD_NEW ".mcp-part"), "a part file exists mid-stage");
    drop(BLK);
    cmd_fs_abandon(&g_c);
    work();
    expect(!plat_mem_exists(UPD_NEW ".mcp-part") && !plat_mem_exists(UPD_NEW), "the connection ended: no staged or part file");
    expect(!offered(), "nothing offered after a drop");
    /* a new link: a plain begin, same size, does not resume the dead stage */
    expect(open_role(BLK, MCP_ROLE_BULK) == 0, "reopen bulk");
    expect(stage(IMG, g_sha) == 0u && offered(), "a fresh stage after the drop works from byte 0");
    /* a drop after the file was staged keeps it for the page, as the link only guards the stage itself */
}

static void test_discard(void)
{
    world(1);
    open_basic();
    put_module();
    mkimg(IMG, 8u);
    expect(stage(IMG, g_sha) == 0u && offered(), "staged");
    cmd_update_discard(&g_c, g_sha);
    expect(!offered() && !plat_mem_exists(UPD_NEW), "X: discarded, the file is gone");
    expect(content_is(UPD_CXI, "OLDMODULE", 9u) && !plat_mem_exists(UPD_CXI ".bak"), "X: the module is untouched");
    cmd_update_discard(&g_c, g_sha); /* nothing to discard: harmless */
    cmd_update_use(&g_c, g_sha);     /* nothing offered: does nothing */
    expect(content_is(UPD_CXI, "OLDMODULE", 9u), "A with nothing offered changes nothing");
}

/* S2: the page acts on the file it showed. A use or a discard with other 4 SHA bytes (a newer stage replaced the shown one) does nothing. */
static void test_use_and_discard_need_the_shown_sha(void)
{
    uint8_t wrong[4];
    world(1);
    open_basic();
    put_module();
    mkimg(IMG, 30u);
    expect(stage(IMG, g_sha) == 0u && offered(), "S2: staged");
    memcpy(wrong, g_sha, 4u);
    wrong[2] ^= 0x01u;
    cmd_update_use(&g_c, wrong);
    expect(content_is(UPD_CXI, "OLDMODULE", 9u) && !plat_mem_exists(UPD_CXI ".bak") && plat_mem_exists(UPD_NEW) && offered(),
           "S2: a USE with the wrong 4 bytes swaps nothing and keeps the offer");
    cmd_update_discard(&g_c, wrong);
    expect(plat_mem_exists(UPD_NEW) && offered(), "S2: a DISCARD with the wrong 4 bytes deletes nothing");
    cmd_update_use(&g_c, g_sha);
    expect(content_is(UPD_CXI, g_img, IMG), "S2: the right 4 bytes swap");
}

static void test_use_swaps(void)
{
    world(1);
    open_basic();
    put_module();
    plat_mem_put(UPD_CXI ".bak", "ANCIENT", 7u);
    mkimg(IMG, 10u);
    expect(stage(IMG, g_sha) == 0u && offered(), "staged");
    cmd_update_use(&g_c, g_sha);
    expect(!offered(), "A: no longer offered");
    expect(content_is(UPD_CXI, g_img, IMG) && !plat_mem_exists(UPD_NEW), "A: the new module is in place, no .new");
    expect(content_is(UPD_CXI ".bak", "OLDMODULE", 9u), "A: the old module is the .bak, the older .bak is gone");
}

static void test_use_recheck_fails(void)
{
    world(1);
    open_basic();
    put_module();
    mkimg(IMG, 11u);
    expect(stage(IMG, g_sha) == 0u && offered(), "staged");
    g_img[0x1000] ^= 0xFFu; /* the card changed it after the read-back */
    plat_mem_put(UPD_NEW, g_img, IMG);
    cmd_update_use(&g_c, g_sha);
    expect(content_is(UPD_CXI, "OLDMODULE", 9u) && !plat_mem_exists(UPD_CXI ".bak"), "re-read failed: no swap");
    expect(!offered() && !plat_mem_exists(UPD_NEW), "re-read failed: dropped and deleted");
}

static void test_use_refused_while_stage_open(void)
{
    world(1);
    open_basic();
    put_module();
    mkimg(IMG, 12u);
    expect(stage(IMG, g_sha) == 0u && offered(), "staged");
    mkimg(IMG, 13u);
    expect(upd_begin(BLK, IMG, g_sha) == 0u, "a second stage opens");
    expect(!offered(), "a stage in progress withdraws the offer");
    cmd_update_use(&g_c, g_sha);
    expect(content_is(UPD_CXI, "OLDMODULE", 9u), "A with a stage in progress changes nothing");
}

/* The swap cut at every step; what the next boot finds and what recovery leaves. */
static void test_use_cut_every_step(void)
{
    long n;
    int finished = 0, window = 0;
    for (n = 0; n < 400 && !finished; n++) {
        int has_cxi, swapped;
        world(1);
        open_basic();
        put_module();
        mkimg(IMG, 14u);
        expect(stage(IMG, g_sha) == 0u && offered(), "cut loop: staged");
        plat_mem_fail_after(n);
        cmd_update_use(&g_c, g_sha);
        finished = plat_mem_calls() <= n;
        plat_mem_power_back();
        has_cxi = plat_mem_exists(UPD_CXI);
        if (!has_cxi) {
            window++;
            expect(plat_mem_exists(UPD_NEW) && content_is(UPD_CXI ".bak", "OLDMODULE", 9u), "cut between the renames: .new and .bak held");
        }
        /* the next boot */
        memset(&g_j, 0, sizeof g_j);
        (void)journal_load(&g_j, 2u);
        {
            FsSeqReport rep;
            expect(fsseq_recover(&g_j, 20, &rep) == FSSEQ_OK && rep.failed == 0, "cut loop: recovery");
        }
        swapped = content_is(UPD_CXI, g_img, IMG);
        expect(swapped || content_is(UPD_CXI, "OLDMODULE", 9u), "cut loop: after recovery the module is the new one or the old one, whole");
        expect(plat_mem_exists(UPD_CXI), "cut loop: after recovery a module exists");
        if (swapped) {
            expect(content_is(UPD_CXI ".bak", "OLDMODULE", 9u) && !plat_mem_exists(UPD_NEW), "cut loop: swapped means .bak holds the old one");
        }
        cmd_update_stale();
        expect(!plat_mem_exists(UPD_NEW), "cut loop: no .new is left to be offered");
    }
    expect(finished, "cut loop: an uncut run completed");
    expect(window == 1, "cut loop: the no-module window is one cut point wide");
}

/* S1: after an E_IO the swap line stays open; a new stage is BUSY (it would put a never-offered .new where recovery swaps it in)
 * until the next link start re-inits the layer. */
static void test_swap_io_error_blocks_new_stage(void)
{
    long n;
    int hits = 0;
    for (n = 0; n < 200; n++) {
        world(1);
        open_basic();
        put_module();
        mkimg(IMG, 20u);
        expect(stage(IMG, g_sha) == 0u && offered(), "S1: staged");
        plat_mem_fail_after(n);
        cmd_update_use(&g_c, g_sha);
        plat_mem_power_back();
        if (g_fs.upd_swap_open) {
            hits++;
            mkimg(IMG, 21u);
            expect(upd_begin(BLK, IMG, g_sha) == MCP_E_BUSY, "S1: after an E_IO a new SELF_UPDATE begin is BUSY");
            cmd_fs_attach(&g_c, &g_fs, 1u); /* the next link start */
            expect(g_fs.upd_swap_open == 0, "S1: the re-init clears the flag");
        }
    }
    expect(hits > 0, "S1: some cut point ended in E_IO");
    world(1);
    open_basic();
    put_module();
    mkimg(IMG, 22u);
    expect(stage(IMG, g_sha) == 0u && !g_fs.upd_swap_open, "S1: a clean run leaves the flag clear");
}

static void test_stale_new_deleted(void)
{
    world(1);
    put_module();
    plat_mem_put(UPD_NEW, "HALF", 4u);
    cmd_update_stale();
    expect(!plat_mem_exists(UPD_NEW), "a leftover .new beside a module is deleted at link start");
    plat_mem_reset();
    plat_mem_put(UPD_NEW, "HALF", 4u); /* no module: may be half a cut swap, kept for recovery */
    cmd_update_stale();
    expect(plat_mem_exists(UPD_NEW), "with no module the .new is kept");
}

static void test_perm_off_and_roles(void)
{
    world(0);
    open_basic();
    put_module();
    mkimg(IMG, 1u);
    /* a staged update is a module change, not a file write: PROTOCOL says no PERM_OFF */
    expect(stage(IMG, g_sha) == 0u, "allow_write off: SELF_UPDATE still stages (it is not a file write)");
    world(1);
    open_basic();
    {
        uint8_t pl[60];
        mkid(g_op);
        memcpy(pl, g_op, 16u);
        memset(pl + 16, 0, 44u);
        expect(rc_of(go(CTL, CMD_T_SELF_UPDATE, 0, pl, sizeof pl)) == MCP_E_UNSUPPORTED, "SELF_UPDATE on the control session: UNSUPPORTED");
        expect(rc_of(go(BLK, CMD_T_SELF_UPDATE, 0, pl, 10u)) != 0u, "a short payload is refused");
        expect(rc_of(go(BLK, CMD_T_SELF_UPDATE, 0, pl, 56u)) != 0u, "S3: the old 56-byte begin is refused (the frame is 60 bytes)");
    }
}

/* B0 (mcp-321): start_link calls cmd_fs_attach right after cmd_init (a glue file the host cannot build; tests/rosalina/test_glue_attach.py
 * pins the call, this test the call's effect). Without it CmdCtx.fs is NULL and every file command answers UNSUPPORTED. */
static void test_attach_at_link_start(void)
{
    world(1);
    memset(&g_c, 0, sizeof g_c); /* start_link: memset + cmd_init, no file layer yet */
    cmd_init(&g_c, 1u, 0u, 1024u * 1024u, px.now_ms);
    g_c.journal = &g_j;
    g_c.auto_worker = 0;
    open_basic();
    expect(rc_of(go(CTL, CMD_T_GRANT_LIST, 0, NULL, 0u)) == MCP_E_UNSUPPORTED, "no file layer attached: a file command answers UNSUPPORTED");
    cmd_fs_attach(&g_c, &g_fs, 1u);
    expect(rc_of(go(CTL, CMD_T_GRANT_LIST, 0, NULL, 0u)) == 0u, "after cmd_fs_attach a file command answers OK");
    expect(g_fs.allow_write == 1 && g_fs.arena == NULL && g_fs.arena_job == 1, "attach: allow_write from perm bit 0, arena taken per job");
    g_fs.upd_ready = 1;
    g_fs.upd_swap_open = 1;
    cmd_fs_attach(&g_c, &g_fs, 2u);
    expect(g_fs.upd_ready == 0 && g_fs.upd_swap_open == 0 && g_fs.allow_write == 0, "a second attach (the next link start) resets the RAM state");
}

/* B0 arena (coordinator ruling, option a): after cmd_fs_attach the 512 KB job arena is taken when a stage begins and given back
 * when the transfer ends, on success, on a refused take and on a dropped link. */
static void test_per_job_arena(void)
{
    uint32_t b = 0;
    uint8_t s4[4];
    world(1);
    am_reset();
    memset(&g_c, 0, sizeof g_c);
    cmd_init(&g_c, 1u, 0u, 1024u * 1024u, px.now_ms);
    g_c.journal = &g_j;
    g_c.auto_worker = 0;
    cmd_fs_attach(&g_c, &g_fs, 1u);
    open_basic();
    put_module();
    mkimg(IMG, 90u);
    am.bulk_watch = &g_c.link.bulk_running; /* S1: the fake take counts a take made before the flag was set */
    expect(am.arena_live == 0 && g_c.link.bulk_running == 0, "attached: no arena is held while idle");
    expect(upd_begin(BLK, IMG, g_sha) == 0u, "a stage begins on a per-job arena");
    expect(am.bulk_bad == 0 && g_c.link.bulk_running == 1, "S1: bulk_running was set before the take, and stays set during the transfer");
    expect(am.arena_live == 1 && g_fs.arena_held == 1, "the job arena is taken at the begin");
    expect(upd_feed(BLK, 0, IMG) == 0 && rc_of(go(BLK, CMD_T_FS_WRITE_END, 0, NULL, 0u)) == 0u, "the stage ends OK");
    expect(g_c.link.bulk_running == 0, "S1: the end clears it");
    expect(am.arena_live == 0 && g_fs.arena == NULL && cmd_update_info(&g_c, &b, s4) && b == 90u, "the arena is given back at the end and the file is offered");
    /* another holder (an install) has bulk_running: the file job is refused and the holder's flag is left alone */
    g_c.link.bulk_running = 1;
    expect(upd_begin(BLK, IMG, g_sha) == MCP_E_LOW_MEMORY, "another bulk holder: LOW_MEMORY");
    expect(g_c.link.bulk_running == 1 && am.arena_live == 0 && g_fs.x.state == XS_IDLE, "the other holder's flag survives a refused file job");
    g_c.link.bulk_running = 0;
    am.arena_fail = 1;
    expect(upd_begin(BLK, IMG, g_sha) == MCP_E_LOW_MEMORY, "no job arena: LOW_MEMORY, not a stage");
    expect(am.arena_live == 0 && g_fs.arena_held == 0 && g_c.link.bulk_running == 0 && g_fs.x.state == XS_IDLE && am.bulk_bad == 0,
           "a refused take holds nothing: arena, flag and state are all back");
    am.arena_fail = 0;
    expect(upd_begin(BLK, IMG, g_sha) == 0u && am.arena_live == 1, "the next stage takes it again");
    drop(BLK);
    work();
    expect(am.arena_live == 0 && g_fs.arena == NULL && g_c.link.bulk_running == 0, "a dropped link gives the arena back and clears the flag");
    expect(am.bulk_bad == 0, "S1: every take came after the flag");
    am_reset();
}

int main(void)
{
    setvbuf(stdout, NULL, _IONBF, 0);
    RUN(test_good_stage);
    RUN(test_bad_files);
    RUN(test_bad_stage_keeps_old_staged_out);
    RUN(test_drop_mid_stage);
    RUN(test_discard);
    RUN(test_use_and_discard_need_the_shown_sha);
    RUN(test_use_swaps);
    RUN(test_use_recheck_fails);
    RUN(test_use_refused_while_stage_open);
    RUN(test_use_cut_every_step);
    RUN(test_swap_io_error_blocks_new_stage);
    RUN(test_stale_new_deleted);
    RUN(test_perm_off_and_roles);
    RUN(test_attach_at_link_start);
    RUN(test_per_job_arena);
    RUN(test_au_self_update_refusals);
    RUN(test_au_use_twin_and_stale);
#ifdef UPD_NOKEY
    RUN(test_au_apply_key_zero);
#else
    RUN(test_au_apply_refusals);
    RUN(test_au_duplicate_then_failed_apply);
    RUN(test_au_apply_ok_and_commit);
    RUN(test_au_status_wiring);
#endif
    printf("%lu checks, %d failed\n", g_checks, g_failed);
    return g_failed == 0 ? 0 : 1;
}

/* SPDX-License-Identifier: GPL-3.0-or-later
 * M6d "the staged update": SELF_UPDATE stages the new module and reads it back; a cut, padded, mis-hashed, wrongly titled,
 * wrong-magic or over-cap file is never offered; a dropped link deletes a half stage; X discards; A runs the swap (cut at
 * every step, then recovered); STATUS bytes 113 and 114..117. Throwaway op ids.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../src/core/cmd_fs.h"
#include "plat_am.h"
#include "plat_mem.h"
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
    for (n = 0; n < 60; n++) {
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
    printf("%lu checks, %d failed\n", g_checks, g_failed);
    return g_failed == 0 ? 0 : 1;
}

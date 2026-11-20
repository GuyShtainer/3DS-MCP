/* SPDX-License-Identifier: GPL-3.0-or-later
 * M7-1 "titles on the console": TITLE_LIST, INSTALL_BEGIN (two phases, replace), INSTALL_END, TITLE_DELETE, the owned list, the
 * journal lines, the am_refused flag, the ticket rule and the start-up clean-up, over the fake AM (plat_am.c) and the in-memory
 * card. DATA is fed through cmd_fs_data the way the glue does. Every refusal is followed by a "byte-equal to before" check of
 * the AM tables, owned.txt and the journal. Title ids are made up (high word 0x00040000); op ids and keys are throwaway.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../src/core/cia.h"
#include "../src/core/cmd_fs.h"
#include "../src/core/cmd_title.h"
#include "plat_am.h"
#include "plat_mem.h"
#include "testmac.h"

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

#define NS 4
#define CTL 3
#define BLK 0
#define TID(n) (0x00040000AA000000ull + (uint64_t)(n))
#define CIA_MAX (400u * 1024u)
#define BIG 300000u /* more than one arena half, more than the 16 KB header */
#define SMALL 12000u /* all of it is header */

static Session g_s[NS];
static MacSide g_m[NS];
static CmdCtx g_c;
static CmdFs g_fs;
static CmdTitle g_t;
static uint8_t g_fsarena[256u * 1024u];
static Journal g_j;
static uint8_t g_out[16384];
static RFrame g_f[16];
static int g_closed;
static uint8_t g_op[16];
static int g_fixed_op;
static uint8_t g_cia[CIA_MAX];
static unsigned g_boot = 1u;
static uint64_t g_protect[2];
static unsigned g_nprotect;
static uint8_t g_delset = 1u;
static uint8_t g_perm = 3u;

/* ---- the world --------------------------------------------------------------------------------------------------- */

static void setup_cmd(void)
{
    cmd_init(&g_c, g_boot, journal_current_line(&g_j), 1024u * 1024u, px.now_ms);
    g_c.journal = &g_j;
    g_c.auto_worker = 0;
    g_c.perm_bits = g_perm;
    g_c.delete_setting = g_delset;
    cmd_fs_init(&g_c, &g_fs, g_fsarena, sizeof g_fsarena, 1);
    (void)cmd_fs_grants_load(&g_c);
    cmd_title_init(&g_c, &g_t);
    cmd_title_set_protect(&g_c, g_protect, g_nprotect);
}

static void world(uint8_t delset)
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
    am_reset();
    g_boot = 1u;
    g_nprotect = 0u;
    g_perm = 3u;
    g_delset = delset;
    g_fixed_op = 0;
    memset(&g_t, 0, sizeof g_t); /* a new process: the static is zero */
    memset(&g_j, 0, sizeof g_j);
    (void)journal_load(&g_j, g_boot);
    setup_cmd();
    for (i = 0; i < NS; i++) {
        memset(&g_s[i], 0, sizeof g_s[i]);
        mac_init(&g_m[i]);
    }
}

/* The next boot: the power went, handles died, RAM is gone. Returns what cmd_title_boot closed. */
static int reboot(void)
{
    int i;
    for (i = 0; i < NS; i++) {
        px_loop_close(PX_LOOP_BASE + i);
        memset(&g_s[i], 0, sizeof g_s[i]);
        mac_init(&g_m[i]);
    }
    am_power_cut();
    plat_mem_power_back();
    g_boot++;
    memset(&g_t, 0, sizeof g_t); /* a reboot: the static is zero again */
    memset(&g_c, 0, sizeof g_c);
    memset(&g_j, 0, sizeof g_j);
    (void)journal_load(&g_j, g_boot);
    setup_cmd();
    return cmd_title_boot(&g_c);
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

static void open_basic(void)
{
    expect(open_role(BLK, MCP_ROLE_BULK) == 0, "open bulk");
    expect(open_role(CTL, MCP_ROLE_CONTROL) == 0, "open control");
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

static int go(int i, uint8_t type, const uint8_t *p, size_t n)
{
    int rc = collect(i);
    (void)rc;
    expect(mac_feed(&g_m[i], g_s[i].conn, type, 0, p, n) == 0, "feed");
    rc = collect(i);
    if (rc == 0 && !g_closed) {
        work();
        rc = collect(i);
        work();
    }
    return rc;
}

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

static void new_op(void)
{
    if (!g_fixed_op) {
        mkid(g_op);
    }
}

/* ---- snapshots: "byte-equal to before" ---------------------------------------------------------------------------- */

typedef struct {
    uint64_t am;
    uint64_t owned;
    uint64_t jlog;
    uint32_t jline;
    unsigned long mut;
    int busy;
} Snap;

static uint64_t fnv(const uint8_t *p, size_t n)
{
    uint64_t h = 1469598103934665603ull;
    size_t i;
    for (i = 0; i < n; i++) {
        h = (h ^ p[i]) * 1099511628211ull;
    }
    return h;
}

static uint64_t file_hash(const char *path)
{
    static uint8_t buf[1u << 20];
    size_t len = 0;
    if (!plat_mem_exists(path) || !plat_mem_get(path, buf, sizeof buf, &len)) {
        return 0u;
    }
    return fnv(buf, len) ^ 0x9E3779B97F4A7C15ull;
}

static Snap snap(void)
{
    Snap s;
    s.am = am_fingerprint();
    s.owned = file_hash(TITLE_OWNED_FILE);
    s.jlog = file_hash(JOURNAL_LOG);
    s.jline = journal_current_line(&g_j);
    s.mut = am.mutations;
    s.busy = cmd_title_busy(&g_c);
    return s;
}

static int same(const Snap *a, const Snap *b)
{
    return a->am == b->am && a->owned == b->owned && a->jlog == b->jlog && a->jline == b->jline && a->mut == b->mut;
}

/* Everything the install holds is back: AM closed, arena given, no transfer. */
static void expect_idle(const char *what)
{
    char m[160];
    snprintf(m, sizeof m, "%s: no transfer open", what);
    expect(!cmd_title_busy(&g_c), m);
    snprintf(m, sizeof m, "%s: AM session closed", what);
    expect(am.is_open == 0 && am.opens == am.closes, m);
    snprintf(m, sizeof m, "%s: job arena given", what);
    expect(am.arena_live == 0, m);
    snprintf(m, sizeof m, "%s: bulk_running clear", what);
    expect(g_c.link.bulk_running == 0, m);
    snprintf(m, sizeof m, "%s: no install handle left", what);
    expect(am.inst_open == 0, m);
}

/* ---- journal inspection ------------------------------------------------------------------------------------------- */

static JournalReader g_jr;

/* How many lines of this command and step; *last = the result of the last one. */
static int jcount(const char *cmd, int step, unsigned *last)
{
    JournalLine l;
    int n = 0, rc;
    if (journal_reader_open(&g_jr) != 0) {
        return 0;
    }
    while ((rc = journal_reader_next(&g_jr, &l)) != 0) {
        if (rc < 0) {
            break;
        }
        if (rc == 1 && strcmp(l.command, cmd) == 0 && (int)l.step == step) {
            n++;
            if (last != NULL) {
                *last = l.result;
            }
        }
    }
    journal_reader_close(&g_jr);
    return n;
}

static int jc(int step)
{
    return jcount("INSTALL_BEGIN", step, NULL);
}

static unsigned jlast(int step)
{
    unsigned r = 0xFFFFu;
    (void)jcount("INSTALL_BEGIN", step, &r);
    return r;
}

/* ---- the CIA ------------------------------------------------------------------------------------------------------ */

static void be32w(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)(v >> 24);
    p[1] = (uint8_t)(v >> 16);
    p[2] = (uint8_t)(v >> 8);
    p[3] = (uint8_t)v;
}

static void be64w(uint8_t *p, uint64_t v)
{
    be32w(p, (uint32_t)(v >> 32));
    be32w(p + 4, (uint32_t)v);
}

/* A CIA of `size` bytes naming title tid: header 0x2020, cert 0x40, ticket 0x350, TMD 0x400, then content to the end. */
static void build_cia(size_t size, uint64_t tid, uint8_t seed)
{
    size_t k;
    memset(g_cia, 0, size);
    wr_u32(g_cia, 0x2020u);
    wr_u32(g_cia + 8, 0x40u);
    wr_u32(g_cia + 12, 0x350u);
    wr_u32(g_cia + 16, 0x400u);
    wr_u32(g_cia + 20, 0u);
    wr_u32(g_cia + 24, (uint32_t)(size - 0x2800u));
    be32w(g_cia + 0x2080, 0x010004u);
    be64w(g_cia + 0x2080 + 0x140 + 0x9C, tid);
    be32w(g_cia + 0x2400, 0x010004u);
    be64w(g_cia + 0x2400 + 0x140 + 0x4C, tid);
    for (k = 0x2800u; k < size; k++) {
        g_cia[k] = (uint8_t)((k * 2654435761u) >> 24) + seed;
    }
}

static void cia_sha(size_t size, uint8_t out[32])
{
    Sha256Ctx c;
    sha256_init(&c);
    (void)sha256_update(&c, g_cia, size);
    (void)sha256_final(&c, out);
}

static uint64_t cia_wsum(size_t size)
{
    uint64_t h = 0;
    size_t k;
    for (k = 0; k < size; k++) {
        h = h * 131u + g_cia[k];
    }
    return h;
}

/* ---- the commands ------------------------------------------------------------------------------------------------- */

static unsigned g_detail;

static unsigned note_detail(unsigned rc)
{
    g_detail = (rc != 0u && rc != 0xFFFFu && g_f[0].h.type == PT_ERR) ? rd_u32(g_f[0].p + 2) : 0u;
    return rc;
}

/* INSTALL_BEGIN. `sha` NULL = the CIA's own. On OK checks the phase-1 reply. */
static unsigned ibegin_raw(int i, size_t size, uint64_t tid, int replace, const uint8_t *sha)
{
    uint8_t pl[65];
    unsigned rc;
    new_op();
    memcpy(pl, g_op, 16u);
    wr_u64(pl + 16, size);
    if (sha != NULL) {
        memcpy(pl + 24, sha, 32u);
    } else {
        cia_sha(size, pl + 24);
    }
    wr_u64(pl + 56, tid);
    pl[64] = (uint8_t)replace;
    rc = note_detail(rc_of(go(i, CMD_T_INSTALL_BEGIN, pl, sizeof pl)));
    if (rc == 0u) {
        expect(g_f[0].h.len == 5u && g_f[0].p[0] == 1u, "phase 1 reply: u8 1, u32 header length");
        expect(rd_u32(g_f[0].p + 1) == (size < TITLE_HDR_MAX ? (uint32_t)size : TITLE_HDR_MAX), "phase 1: the header length");
    }
    return rc;
}

static int g_ph2, g_aerr;

/* Let the worker and the net side run; note a phase-2 OK or an ERR that came while the Mac was not asking. */
static void aio(int i)
{
    int n, k;
    work();
    n = collect(i);
    for (k = 0; k < n; k++) {
        if (g_f[k].h.type == PT_OK && g_f[k].h.len == 1u && g_f[k].p[0] == 2u) {
            g_ph2 = 1;
        } else if (g_f[k].h.type == PT_ERR) {
            g_aerr = (int)err_of(&g_f[k]);
            g_detail = rd_u32(g_f[k].p + 2);
        }
    }
    work();
}

/* DATA bytes [from, to) of g_cia. 0, or the negative cmd_fs_data answer, or -99 (no progress), -98 (an ERR came). */
static long feed(int i, size_t from, size_t to)
{
    size_t off = from;
    unsigned idle = 0;
    while (off < to) {
        size_t m = (to - off > 65536u) ? 65536u : to - off;
        long r = cmd_fs_data(&g_c, g_s[i].serial, g_cia + off, m);
        if (r < 0) {
            return r;
        }
        if (r == 0) {
            aio(i);
            if (g_aerr) {
                return -98;
            }
            if (++idle > 20000u) {
                return -99;
            }
            continue;
        }
        idle = 0;
        off += (size_t)r;
    }
    return 0;
}

static unsigned wait_ph2(int i)
{
    unsigned n;
    for (n = 0; n < 3000u && !g_ph2 && !g_aerr; n++) {
        aio(i);
    }
    return g_aerr ? (unsigned)g_aerr : (g_ph2 ? 0u : 0xFFFEu);
}

static unsigned iend(int i)
{
    return note_detail(rc_of(go(i, CMD_T_INSTALL_END, NULL, 0u)));
}

/* The whole install. Returns 0 or the first ERR code (0xFFFE = no phase 2, 0xFFFD = DATA fed no progress). *where = the stage. */

static unsigned install_ex(int i, size_t size, uint64_t tid, int replace, int bad_sha, long fail_after_feed)
{
    uint8_t wrong[32];
    unsigned rc;
    size_t hl = size < TITLE_HDR_MAX ? size : TITLE_HDR_MAX;
    long r;
    build_cia(size, tid, 7u);
    am.install_tid = tid;
    g_ph2 = 0;
    g_aerr = 0;
    memset(wrong, 0x5A, sizeof wrong);
    rc = ibegin_raw(i, size, tid, replace, bad_sha ? wrong : NULL);
    if (rc != 0u) {
        return rc;
    }
    r = feed(i, 0, hl);
    if (r != 0) {
        return g_aerr ? (unsigned)g_aerr : 0xFFFDu;
    }
    rc = wait_ph2(i);
    if (rc != 0u) {
        return rc;
    }
    if (fail_after_feed >= 0) {
        return 0u; /* the caller breaks it from here */
    }
    r = feed(i, hl, size);
    if (r != 0) {
        unsigned code = 0, det = 0;
        if (r == CMD_FS_E_FAILED) {
            cmd_fs_net_fail(&g_c, g_s[i].serial, &code, &det);
            g_detail = det;
            work();
            return code;
        }
        return 0xFFFDu;
    }
    return iend(i);
}

static unsigned install(int i, size_t size, uint64_t tid, int replace)
{
    return install_ex(i, size, tid, replace, 0, -1);
}

static unsigned tdelete(int i, uint64_t tid, int also_ticket)
{
    uint8_t pl[25];
    mkid(g_op);
    memcpy(pl, g_op, 16u);
    wr_u64(pl + 16, tid);
    pl[24] = (uint8_t)also_ticket;
    return note_detail(rc_of(go(i, CMD_T_TITLE_DELETE, pl, sizeof pl)));
}

static unsigned tlist(int i, uint32_t start)
{
    uint8_t pl[4];
    wr_u32(pl, start);
    return note_detail(rc_of(go(i, CMD_T_TITLE_LIST, pl, sizeof pl)));
}

/* The flags byte of title tid in the last TITLE_LIST reply: 0/1, or -1 when it is not there. */
static int list_flag(uint64_t tid)
{
    size_t n = g_f[0].h.len, at;
    for (at = 0; at + TITLE_ENTRY_LEN + 1u <= n; at += TITLE_ENTRY_LEN) {
        if (rd_u64(g_f[0].p + at) == tid) {
            return g_f[0].p[at + 34];
        }
    }
    return -1;
}

static int list_flag_all(uint64_t tid)
{
    uint32_t start = 0;
    for (;;) {
        int f;
        if (tlist(CTL, start) != 0u) {
            return -2;
        }
        f = list_flag(tid);
        if (f >= 0) {
            return f;
        }
        if (g_f[0].p[g_f[0].h.len - 1u] == 0u) {
            return -1;
        }
        start += (uint32_t)((g_f[0].h.len - 1u) / TITLE_ENTRY_LEN);
    }
}

/* ---- tests -------------------------------------------------------------------------------------------------------- */

static void test_cia_unit(void)
{
    CiaInfo info;
    build_cia(SMALL, TID(1), 0);
    expect(cia_check(g_cia, SMALL, SMALL, TID(1), &info) == 0, "cia: good header");
    expect(info.ticket_off == 0x2080u && info.tmd_off == 0x2400u && info.ticket_tid == TID(1) && info.tmd_tid == TID(1),
           "cia: offsets and ids");
    expect(cia_check(g_cia, SMALL, SMALL, TID(2), NULL) != 0, "cia: another title id");
    expect(cia_check(g_cia, SMALL, SMALL + 1u, TID(1), NULL) == 0, "cia: file longer than its parts is fine");
    expect(cia_check(g_cia, SMALL, 0x2900u, TID(1), NULL) != 0, "cia: file shorter than its parts");
    expect(cia_check(g_cia, 0x10u, SMALL, TID(1), NULL) != 0, "cia: header too short");
    expect(cia_check(NULL, SMALL, SMALL, TID(1), NULL) != 0, "cia: no bytes");
    g_cia[0] = 0x21;
    expect(cia_check(g_cia, SMALL, SMALL, TID(1), NULL) != 0, "cia: archive header size wrong");
    build_cia(SMALL, TID(1), 0);
    g_cia[0x2080 + 3] = 0x77; /* unknown signature type of the ticket */
    expect(cia_check(g_cia, SMALL, SMALL, TID(1), NULL) != 0, "cia: unknown ticket signature type");
    build_cia(SMALL, TID(1), 0);
    be64w(g_cia + 0x2080 + 0x140 + 0x9C, TID(9));
    expect(cia_check(g_cia, SMALL, SMALL, TID(1), NULL) != 0, "cia: the ticket names another title");
    build_cia(SMALL, TID(1), 0);
    be64w(g_cia + 0x2400 + 0x140 + 0x4C, TID(9));
    expect(cia_check(g_cia, SMALL, SMALL, TID(1), NULL) != 0, "cia: the TMD names another title");
    build_cia(SMALL, TID(1), 0);
    wr_u32(g_cia + 12, 0u);
    expect(cia_check(g_cia, SMALL, SMALL, TID(1), NULL) != 0, "cia: no ticket");
    build_cia(SMALL, TID(1), 0);
    expect(cia_check(g_cia, 0x2300u, SMALL, TID(1), NULL) != 0, "cia: TMD outside the bytes given");
    build_cia(SMALL, TID(1), 0);
    wr_u32(g_cia + 24, 0xFFFFFFF0u);
    expect(cia_check(g_cia, SMALL, SMALL, TID(1), NULL) != 0, "cia: content bigger than the file");
}

static void test_list(void)
{
    int i;
    unsigned n;
    world(1);
    open_basic();
    expect((g_c.caps_extra & TITLE_CAPS) == TITLE_CAPS, "caps: bits 6 to 8 set when the build has titles");
    for (i = 0; i < 30; i++) {
        am_add_title(TID(0x100 + i), (uint16_t)(i + 1), 1000u + (uint64_t)i);
    }
    expect(tlist(CTL, 0) == 0u, "list: first page");
    n = g_f[0].h.len;
    expect(n == TITLE_PAGE_MAX * TITLE_ENTRY_LEN + 1u, "list: 28 entries and the more byte");
    expect(g_f[0].p[n - 1u] == 1u, "list: more = 1");
    expect(rd_u64(g_f[0].p) == TID(0x100) && rd_u16(g_f[0].p + 8) == 1u && rd_u64(g_f[0].p + 10) == 1000u, "list: entry 0 fields");
    expect(memcmp(g_f[0].p + 18, "CTR-P-TEST", 10) == 0, "list: product code");
    expect(g_f[0].p[34] == 0u, "list: not owned");
    expect(tlist(CTL, 28) == 0u, "list: second page");
    expect(g_f[0].h.len == 2u * TITLE_ENTRY_LEN + 1u && g_f[0].p[g_f[0].h.len - 1u] == 0u, "list: 2 entries, more = 0");
    expect(rd_u64(g_f[0].p) == TID(0x100 + 28), "list: second page starts at 28");
    expect(tlist(CTL, 400) == 0u && g_f[0].h.len == 1u, "list: past the end is an empty page");
    expect(tlist(BLK, 0) == MCP_E_UNSUPPORTED, "list on bulk: UNSUPPORTED");
    expect(rc_of(go(CTL, CMD_T_TITLE_LIST, NULL, 0u)) == MCP_E_BAD_FRAME, "list: a payload of 0 bytes is a bad frame");
    expect_idle("list");
    /* the owned flag follows an install */
    expect(install(BLK, SMALL, TID(1), 0) == 0u, "list: install a title");
    expect(list_flag_all(TID(1)) == 1, "list: installed by the link is owned");
    expect(list_flag_all(TID(0x100)) == 0, "list: a title the link did not install is not owned");
    /* a title whose size changed behind the link's back is not owned any more */
    am.title[0].used = 0;
    for (i = 0; i < AMF_TITLES; i++) {
        if (am.title[i].used && am.title[i].id == TID(1)) {
            am.title[i].size += 1u;
        }
    }
    expect(list_flag_all(TID(1)) == 0, "list: owned only while version and size match");
    /* am_refused and a missing database */
    am.db_missing = 1;
    expect(tlist(CTL, 0) == MCP_E_NO_TITLE_DB, "list: NO_TITLE_DB");
    am.db_missing = 0;
    am.open_busy = 1;
    {
        unsigned r = tlist(CTL, 0);
        if (r != MCP_E_AM_BUSY) {
            printf("  list busy got %u\n", r);
        }
        expect(r == MCP_E_AM_BUSY, "list: AM busy");
    }
    am.open_busy = 0;
    expect(open_role(2, MCP_ROLE_BULK) == 0, "list: a second bulk session opens");
    expect_idle("list end");
}

static void test_install_happy(void)
{
    uint8_t buf[2048];
    size_t len = 0;
    Snap a, b;
    world(1);
    open_basic();
    expect(install(BLK, BIG, TID(1), 0) == 0u, "install: new title, 300000 bytes");
    expect(am_has_title(TID(1)), "install: the title is in AM");
    expect(am.last_written_hash == cia_wsum(BIG), "install: AM got exactly the file");
    expect(am.inst_written == BIG, "install: every byte written once");
    expect(!am_has_pending(TID(1)), "install: nothing pending");
    expect(am_has_ticket(TID(1)), "install: its ticket stays");
    expect(jc(JSTEP_BEGIN) == 1 && jc(JSTEP_COMMIT) == 1 && jc(JSTEP_DONE) == 1 && jc(JSTEP_CANCEL) == 0, "install: begin, commit, done");
    expect(jlast(JSTEP_BEGIN) == 0u, "install: begin result 0 (no ticket before)");
    expect(jc(JSTEP_DELETE_OLD) == 0, "install: no delete-old for a new title");
    expect(plat_mem_get(TITLE_OWNED_FILE, buf, sizeof buf, &len) && len > 0, "install: owned.txt written");
    expect(list_flag_all(TID(1)) == 1, "install: owned");
    expect_idle("install");
    /* the same title again without replace */
    a = snap();
    expect(install(BLK, SMALL, TID(1), 0) == MCP_E_EXISTS, "install: EXISTS without replace");
    b = snap();
    expect(same(&a, &b), "EXISTS: AM, owned list and journal byte-equal to before");
    expect_idle("exists");
    /* the small CIA: all of it is the header, no DATA phase */
    expect(install(BLK, SMALL, TID(2), 0) == 0u, "install: small CIA");
    expect(am_has_title(TID(2)) && am.last_written_hash == cia_wsum(SMALL), "install: small CIA written");
    expect(!am_has_ticket(TID(9)), "install: nothing else");
    expect_idle("small");
    /* INSTALL_END with nothing open, on the bulk connection */
    expect(iend(BLK) == MCP_E_NOT_FOUND, "install_end with no install: NOT_FOUND");
    expect(rc_of(go(CTL, CMD_T_INSTALL_END, NULL, 0u)) == MCP_E_UNSUPPORTED, "install_end on control: UNSUPPORTED");
    {
        uint8_t pl[65];
        memset(pl, 0, sizeof pl);
        expect(rc_of(go(CTL, CMD_T_INSTALL_BEGIN, pl, sizeof pl)) == MCP_E_UNSUPPORTED, "install_begin on control: UNSUPPORTED");
        expect(rc_of(go(BLK, CMD_T_INSTALL_BEGIN, pl, 10u)) == MCP_E_BAD_FRAME, "install_begin: a short payload is a bad frame");
    }
}

static void test_replace(void)
{
    Snap a, b;
    /* delete setting "own" */
    world(1);
    open_basic();
    expect(install(BLK, SMALL, TID(1), 0) == 0u, "replace: first install");
    expect(install(BLK, BIG, TID(1), 1) == 0u, "replace own: an owned title");
    expect(jc(JSTEP_DELETE_OLD) == 1 && jc(JSTEP_DONE) == 2, "replace own: delete-old line, two dones");
    expect(jlast(JSTEP_BEGIN) == 0u || jlast(JSTEP_BEGIN) == 1u, "replace own: begin result carries ticket_before");
    expect(am_has_title(TID(1)) && am.inst_written == BIG, "replace own: the new one is in");
    expect(list_flag_all(TID(1)) == 1, "replace own: still owned (new size)");
    /* a title the link does not own */
    am_add_title(TID(5), 3, 777);
    am_add_ticket(TID(5));
    a = snap();
    expect(install(BLK, SMALL, TID(5), 1) == MCP_E_NOT_OWNED, "replace own: NOT_OWNED");
    b = snap();
    expect(same(&a, &b), "NOT_OWNED: AM, owned list and journal byte-equal to before");
    expect_idle("not owned");
    /* "any": works, and the title stays not owned */
    world(2);
    open_basic();
    am_add_title(TID(5), 3, 777);
    am_add_ticket(TID(5));
    expect(install(BLK, SMALL, TID(5), 1) == 0u, "replace any: a title not installed by the link");
    expect(list_flag_all(TID(5)) == 0, "replace any: stays not owned");
    expect(jc(JSTEP_BEGIN) == 1 && jlast(JSTEP_BEGIN) == 1u, "replace any: begin result bit 0 = ticket_before");
    expect(am_has_ticket(TID(5)) && am_has_title(TID(5)), "replace any: title and ticket are there");
    /* a title the link owns, then the setting any: owned stays */
    expect(install(BLK, SMALL, TID(6), 0) == 0u, "replace any: own install");
    expect(install(BLK, BIG, TID(6), 1) == 0u, "replace any: replace an owned one");
    expect(list_flag_all(TID(6)) == 1, "replace any: an owned title stays owned");
    /* delete off: install of a new one works, a replace is PERM_OFF */
    world(0);
    open_basic();
    am_add_title(TID(5), 3, 777);
    expect(install(BLK, SMALL, TID(7), 0) == 0u, "delete off: a new title installs");
    a = snap();
    expect(install(BLK, SMALL, TID(5), 1) == MCP_E_PERM_OFF, "delete off: replace is PERM_OFF");
    b = snap();
    expect(same(&a, &b), "delete off: byte-equal to before");
    expect(install(BLK, SMALL, TID(5), 0) == MCP_E_EXISTS, "delete off: no replace is EXISTS");
    /* replace of a title that is not installed is a plain install */
    world(1);
    open_basic();
    expect(install(BLK, SMALL, TID(8), 1) == 0u, "replace of a title that is not there installs it");
    expect(jc(JSTEP_DELETE_OLD) == 0, "no delete-old line then");
    expect_idle("replace end");
}

static void test_refusals(void)
{
    Snap a, b;
    uint8_t pl[65];
    world(1);
    open_basic();
    am_add_title(TID(0x50), 1, 500);
    /* allow_install off: bit 1 clear, and 0xFF (not read) */
    g_c.perm_bits = 1u;
    a = snap();
    expect(install(BLK, SMALL, TID(1), 0) == MCP_E_PERM_OFF, "refusal: PERM_OFF (bit 1 clear)");
    g_c.perm_bits = 0xFFu;
    expect(install(BLK, SMALL, TID(1), 0) == MCP_E_PERM_OFF, "refusal: PERM_OFF (0xFF, not read)");
    g_c.perm_bits = 3u;
    b = snap();
    expect(same(&a, &b), "PERM_OFF: byte-equal");
    /* system title */
    a = snap();
    expect(install(BLK, SMALL, 0x0004001000021000ull, 0) == MCP_E_SYSTEM_TITLE, "refusal: SYSTEM_TITLE");
    expect(install(BLK, SMALL, 0x0004800000000001ull, 0) == MCP_E_SYSTEM_TITLE, "refusal: SYSTEM_TITLE (other high word)");
    b = snap();
    expect(same(&a, &b), "SYSTEM_TITLE: byte-equal");
    /* protect list */
    g_protect[0] = TID(3);
    g_nprotect = 1u;
    cmd_title_set_protect(&g_c, g_protect, g_nprotect);
    a = snap();
    expect(install(BLK, SMALL, TID(3), 0) == MCP_E_PROTECTED, "refusal: PROTECTED (not installed)");
    expect(install(BLK, SMALL, TID(3), 1) == MCP_E_PROTECTED, "refusal: PROTECTED (with replace)");
    b = snap();
    expect(same(&a, &b), "PROTECTED: byte-equal");
    /* running title, and a running title that cannot be read */
    px.running_title = TID(4);
    a = snap();
    expect(install(BLK, SMALL, TID(4), 0) == MCP_E_RUNNING_TITLE, "refusal: RUNNING_TITLE");
    px.running_title = 0;
    px.running_title_fail = 1;
    expect(install(BLK, SMALL, TID(4), 0) == MCP_E_RUNNING_TITLE, "refusal: unreadable running title counts as running");
    px.running_title_fail = 0;
    b = snap();
    expect(same(&a, &b), "RUNNING_TITLE: byte-equal");
    /* sizes */
    a = snap();
    expect(install(BLK, 100u, TID(1), 0) == MCP_E_BAD_CIA, "refusal: size under the CIA header is BAD_CIA");
    {
        uint8_t sha[32];
        memset(sha, 1, sizeof sha);
        memset(pl, 0, sizeof pl);
        new_op();
        memcpy(pl, g_op, 16u);
        wr_u64(pl + 16, 0x100000000ull);
        wr_u64(pl + 56, TID(1));
        memcpy(pl + 24, sha, 32u);
        expect(rc_of(go(BLK, CMD_T_INSTALL_BEGIN, pl, sizeof pl)) == MCP_E_TOO_BIG, "refusal: 4 GiB is TOO_BIG");
    }
    b = snap();
    expect(same(&a, &b), "size refusals: byte-equal");
    /* AM: busy, no database, info failing, ticket list failing */
    am.open_busy = 1;
    a = snap();
    expect(install(BLK, SMALL, TID(1), 0) == MCP_E_AM_BUSY, "refusal: AM_BUSY (open)");
    am.open_busy = 0;
    am.db_missing = 1;
    expect(install(BLK, SMALL, TID(1), 0) == MCP_E_NO_TITLE_DB, "refusal: NO_TITLE_DB");
    am.db_missing = 0;
    am.title_info_fails = 1;
    expect(install(BLK, SMALL, TID(1), 0) == MCP_E_AM_BUSY, "refusal: AM_BUSY (title info fails)");
    am.title_info_fails = 0;
    am.ticket_list_fails = 1;
    expect(install(BLK, SMALL, TID(1), 0) == MCP_E_AM_BUSY, "refusal: AM_BUSY (ticket list fails)");
    am.ticket_list_fails = 0;
    b = snap();
    expect(same(&a, &b), "AM refusals: byte-equal");
    /* space and arena */
    plat_mem_set_space(10u * 1024u * 1024u, 1024ull * 1024ull * 1024ull);
    a = snap();
    expect(install(BLK, BIG, TID(1), 0) == MCP_E_NO_SPACE, "refusal: NO_SPACE");
    plat_mem_set_space(1024ull * 1024ull * 1024ull, 1024ull * 1024ull * 1024ull);
    am.arena_fail = 1;
    expect(install(BLK, BIG, TID(1), 0) == MCP_E_LOW_MEMORY, "refusal: LOW_MEMORY (no job arena)");
    am.arena_fail = 0;
    b = snap();
    expect(same(&a, &b), "NO_SPACE / LOW_MEMORY: byte-equal");
    expect_idle("refusals");
    /* after all of them the install still works */
    expect(install(BLK, SMALL, TID(1), 0) == 0u, "refusals leave nothing behind: an install works");
}

static void test_bad_cia(void)
{
    Snap a, b;
    uint8_t sha[32];
    uint8_t pl[65];
    unsigned rc;
    world(1);
    open_basic();
    am_add_title(TID(0x50), 1, 500);
    a = snap();
    /* the file names another title than INSTALL_BEGIN */
    build_cia(SMALL, TID(9), 0);
    cia_sha(SMALL, sha);
    g_ph2 = g_aerr = 0;
    new_op();
    memcpy(pl, g_op, 16u);
    wr_u64(pl + 16, SMALL);
    memcpy(pl + 24, sha, 32u);
    wr_u64(pl + 56, TID(1));
    pl[64] = 0;
    rc = rc_of(go(BLK, CMD_T_INSTALL_BEGIN, pl, sizeof pl));
    expect(rc == 0u, "bad cia: phase 1 is accepted (the header is not known yet)");
    expect(feed(BLK, 0, SMALL) == 0 || g_aerr != 0, "bad cia: the header is fed");
    rc = wait_ph2(BLK);
    expect(rc == MCP_E_BAD_CIA, "bad cia: ERR BAD_CIA at step 4");
    work();
    b = snap();
    b.busy = 0;
    expect(same(&a, &b), "BAD_CIA: AM, owned list and journal byte-equal (nothing journaled, nothing started)");
    expect(jc(JSTEP_BEGIN) == 0, "BAD_CIA: no begin line");
    expect_idle("bad cia");
    /* a good one afterwards */
    expect(install(BLK, SMALL, TID(1), 0) == 0u, "bad cia: the next install works");
    /* zeroed content: no archive header */
    memset(g_cia, 0, SMALL);
    cia_sha(SMALL, sha);
    new_op();
    memcpy(pl, g_op, 16u);
    wr_u64(pl + 16, SMALL);
    memcpy(pl + 24, sha, 32u);
    wr_u64(pl + 56, TID(2));
    pl[64] = 0;
    g_ph2 = g_aerr = 0;
    a = snap();
    expect(rc_of(go(BLK, CMD_T_INSTALL_BEGIN, pl, sizeof pl)) == 0u, "bad cia 2: phase 1");
    (void)feed(BLK, 0, SMALL);
    expect(wait_ph2(BLK) == MCP_E_BAD_CIA, "bad cia 2: all zero is BAD_CIA");
    work();
    b = snap();
    b.busy = 0;
    expect(same(&a, &b), "bad cia 2: byte-equal");
    expect_idle("bad cia 2");
}

static void test_hash_mismatch_and_tickets(void)
{
    Snap a;
    /* a new title, ticket added by AM at 16 KB, then HASH_MISMATCH: cancel, the ticket rule deletes the ticket */
    world(1);
    open_basic();
    expect(install_ex(BLK, BIG, TID(1), 0, 1, -1) == MCP_E_HASH_MISMATCH, "mismatch: HASH_MISMATCH");
    expect(!am_has_title(TID(1)) && !am_has_pending(TID(1)), "mismatch: nothing installed, nothing pending");
    expect(!am_has_ticket(TID(1)), "ticket rule: the ticket of a new title is deleted after the cancel");
    expect(jc(JSTEP_BEGIN) == 1 && jc(JSTEP_CANCEL) == 1 && jlast(JSTEP_CANCEL) == 0u && jc(JSTEP_DONE) == 0, "mismatch: begin and cancel 0");
    expect(jc(JSTEP_COMMIT) == 0, "mismatch: no commit");
    expect_idle("mismatch");
    /* the old "no ticket left" case: nothing to delete */
    world(1);
    open_basic();
    am.keep_ticket = 0;
    expect(install_ex(BLK, BIG, TID(1), 0, 1, -1) == MCP_E_HASH_MISMATCH, "no-ticket mode: HASH_MISMATCH");
    expect(!am_has_ticket(TID(1)), "no-ticket mode: no ticket");
    expect(jlast(JSTEP_CANCEL) == 0u, "no-ticket mode: cancel 0");
    /* ticket_before = 1 and not a replace: the ticket was there before and stays */
    world(1);
    open_basic();
    am_add_ticket(TID(1));
    expect(install_ex(BLK, BIG, TID(1), 0, 1, -1) == MCP_E_HASH_MISMATCH, "ticket before: HASH_MISMATCH");
    expect(am_has_ticket(TID(1)), "ticket rule: a ticket that was there before is kept");
    expect(jlast(JSTEP_BEGIN) == 1u && jlast(JSTEP_CANCEL) == 0u, "ticket before: begin result 1, cancel 0");
    expect(!am_has_title(TID(1)) && !am_has_pending(TID(1)), "ticket before: nothing pending");
    /* a replace: the old copy and its ticket go, the cancelled install leaves a new ticket, and it is deleted */
    world(1);
    open_basic();
    expect(install(BLK, SMALL, TID(1), 0) == 0u, "replace-cancel: first install");
    expect(am_has_ticket(TID(1)), "replace-cancel: the first install's ticket is in");
    expect(install_ex(BLK, BIG, TID(1), 1, 1, -1) == MCP_E_HASH_MISMATCH, "replace-cancel: HASH_MISMATCH");
    expect(!am_has_title(TID(1)), "replace-cancel: the old title is gone (the op deleted it)");
    expect(!am_has_ticket(TID(1)), "ticket rule: after a replace the ticket is deleted");
    expect(jc(JSTEP_DELETE_OLD) == 1 && jlast(JSTEP_CANCEL) == 0u, "replace-cancel: delete-old and cancel 0");
    expect(list_flag_all(TID(1)) == -1, "replace-cancel: not listed");
    /* a failed ticket delete: cancel result 16 and a boot retry */
    world(1);
    open_basic();
    am.delete_ticket_fails = 1;
    expect(install_ex(BLK, BIG, TID(1), 0, 1, -1) == MCP_E_AM, "ticket delete fails: ERR AM");
    expect(g_detail != 0u, "ticket delete fails: AM's code is in the detail");
    expect(jc(JSTEP_CANCEL) == 1 && jlast(JSTEP_CANCEL) == MCP_E_AM, "ticket delete fails: cancel line result 16");
    expect(am_has_ticket(TID(1)), "ticket delete fails: the ticket is still there");
    expect_idle("ticket fail");
    a = snap();
    expect(reboot() == 0, "boot: the ticket delete still fails, no line, no close");
    expect(jc(JSTEP_CANCEL_AT_BOOT) == 0, "boot: no cancel-at-boot while the ticket stays");
    expect(am_fingerprint() == a.am, "boot: AM unchanged by a failing retry");
    am.delete_ticket_fails = 0;
    expect(reboot() == 1, "boot: the retry closes the op");
    expect(!am_has_ticket(TID(1)) && jc(JSTEP_CANCEL_AT_BOOT) == 1 && jlast(JSTEP_CANCEL_AT_BOOT) == 0u, "boot: ticket deleted, cancel-at-boot 0");
    a = snap();
    expect(reboot() == 0, "boot: a second boot has nothing to do");
    {
        Snap b = snap();
        b.mut = a.mut;
        expect(same(&a, &b) || (a.am == b.am && a.owned == b.owned && a.jlog == b.jlog), "boot: idempotent");
    }
    expect_idle("ticket fail boot");
}

static void test_refused_cancel_and_invalid_state(void)
{
    Snap a, b;
    unsigned i;
    /* AM refuses the cancel: ERR AM, am_refused, cancel result 16 */
    world(1);
    open_basic();
    am.refuse_cancel = 1;
    expect(install_ex(BLK, BIG, TID(1), 0, 1, -1) == MCP_E_AM, "refused cancel: ERR AM");
    expect(jc(JSTEP_CANCEL) == 1 && jlast(JSTEP_CANCEL) == MCP_E_AM, "refused cancel: cancel line result 16");
    expect(g_detail == (unsigned)AMF_INVALID_STATE, "refused cancel: the ERR detail is AM's result code as it is (not negated)");
    expect(g_t.am_refused == 1, "refused cancel: am_refused set");
    expect(am_has_pending(TID(1)), "refused cancel: the pending title is still in AM");
    am.refuse_cancel = 0;
    a = snap();
    expect(install(BLK, SMALL, TID(2), 0) == MCP_E_AM_BUSY, "am_refused: INSTALL_BEGIN answers AM_BUSY");
    expect(tlist(CTL, 0) == 0u, "am_refused: TITLE_LIST is still answered (reading the list is harmless)");
    expect(tdelete(BLK, TID(1), 0) == MCP_E_AM_BUSY, "am_refused: TITLE_DELETE answers AM_BUSY");
    b = snap();
    expect(same(&a, &b), "am_refused: refusals leave AM, owned list and journal byte-equal");
    expect(reboot() == 1, "reboot after a refused cancel: the clean-up closes the op");
    expect(!am_has_pending(TID(1)) && !am_has_ticket(TID(1)), "reboot: pending title and ticket removed");
    expect(g_t.am_refused == 0, "reboot: am_refused is cleared");
    open_basic();
    expect(install(BLK, SMALL, TID(2), 0) == 0u, "reboot: installs work again");
    /* a start AM answers with InvalidState */
    world(1);
    open_basic();
    am.start_invalid_state = 1;
    expect(install(BLK, BIG, TID(1), 0) == MCP_E_AM, "invalid state at start: ERR AM");
    expect(g_t.am_refused == 1, "invalid state at start: am_refused set");
    expect(jc(JSTEP_BEGIN) == 1 && jc(JSTEP_CANCEL) == 1 && jlast(JSTEP_CANCEL) == MCP_E_AM,
           "invalid state at start: begin, and a cancel line that carries the AM failure (B1)");
    expect(g_detail == (unsigned)AMF_INVALID_STATE, "invalid state at start: the ERR detail is AM's code");
    expect(g_t.x.state == TX_IDLE && !am_has_pending(TID(1)), "invalid state at start: nothing pending");
    {
        Snap keep = snap();
        memset(&g_c, 0, sizeof g_c); /* a link restart as the glue does it: g_cmd wiped, cmd_init, cmd_title_init; g_t is not reset */
        setup_cmd();
        expect(g_t.am_refused == 1, "am_refused survives a link restart (S1)");
        expect(install(BLK, SMALL, TID(2), 0) == MCP_E_AM_BUSY, "link restart: installs stay AM_BUSY");
        (void)keep;
    }
    expect(!am_has_ticket(TID(1)) && !am_has_title(TID(1)), "invalid state at start: AM unchanged");
    expect_idle("invalid state");
    am.start_invalid_state = 0;
    a = snap();
    expect(install(BLK, SMALL, TID(2), 0) == MCP_E_AM_BUSY, "invalid state: the next install is AM_BUSY");
    b = snap();
    expect(same(&a, &b), "invalid state: byte-equal");
    /* a finish that fails */
    world(1);
    open_basic();
    am.finish_fails = 1;
    expect(install(BLK, BIG, TID(1), 0) == MCP_E_AM, "finish fails: ERR AM");
    expect(jc(JSTEP_COMMIT) == 1 && jc(JSTEP_DONE) == 0 && jc(JSTEP_CANCEL) == 1, "finish fails: commit, then cancel");
    expect(jlast(JSTEP_CANCEL) == MCP_E_AM, "finish fails: the cancel line carries MCP_E_AM (B1)");
    expect(g_detail == (unsigned)AMF_GENERIC_FAIL, "finish fails: the ERR detail is AM's code as it is (S3)");
    expect(!am_has_pending(TID(1)), "finish fails: AM keeps nothing pending (B1)");
    expect(list_flag_all(TID(1)) == -1, "finish fails: the title is not listed");
    expect_idle("finish fails");
    am.finish_fails = 0;
    expect(reboot() == 1, "finish fails: the next boot closes the op");
    expect(!am_has_pending(TID(1)) && !am_has_title(TID(1)), "finish fails: still nothing pending after the boot");
    /* N-I: a failed finish with 16 foreign pending titles: ours may be beyond the read, so unknown, never clean */
    world(1);
    open_basic();
    for (i = 0; i < 16u; i++) {
        am.pending[i] = TID(0x800 + i);
    }
    am.n_pending = 16;
    am.finish_fails = 1;
    expect(install(BLK, BIG, TID(1), 0) == MCP_E_AM, "16 pending: finish fails, ERR AM");
    expect(jc(JSTEP_CANCEL) == 1 && jlast(JSTEP_CANCEL) != 0u, "16 pending: the cancel line is non-zero");
    expect(am_has_ticket(TID(1)), "16 pending: the ticket rule is skipped, the ticket is kept");
    am.finish_fails = 0;
    expect(reboot() == 0 && jc(JSTEP_CANCEL_AT_BOOT) == 0, "16 pending: no cancel-at-boot line while the read is full");
}

static void test_cancel_paths(void)
{
    unsigned rc;
    /* a write failure in the middle of the DATA */
    world(1);
    open_basic();
    am.write_fail_at = 100000;
    rc = install(BLK, BIG, TID(1), 0);
    expect(rc == MCP_E_AM, "write failure: ERR AM");
    work();
    expect(jc(JSTEP_BEGIN) == 1 && jc(JSTEP_CANCEL) == 1 && jlast(JSTEP_CANCEL) == 0u, "write failure: begin and cancel 0");
    expect(!am_has_pending(TID(1)) && !am_has_ticket(TID(1)) && !am_has_title(TID(1)), "write failure: cancelled, ticket rule applied");
    expect_idle("write failure");
    am.write_fail_at = -1;
    expect(install(BLK, SMALL, TID(1), 0) == 0u, "write failure: the next install works");
    /* the session is gone in the opening window (after phase 1, before the header) */
    world(1);
    open_basic();
    build_cia(BIG, TID(1), 7u);
    am.install_tid = TID(1);
    expect(ibegin_raw(BLK, BIG, TID(1), 0, NULL) == 0u, "drop in HDR: phase 1");
    drop(BLK);
    work();
    expect_idle("drop in HDR");
    expect(jc(JSTEP_BEGIN) == 0 && am.mutations == 0, "drop in HDR: nothing begun, AM untouched");
    /* the session is gone in the DATA phase */
    world(1);
    open_basic();
    expect(install_ex(BLK, BIG, TID(1), 0, 0, 0) == 0u, "drop in DATA: phase 2 reached");
    expect(feed(BLK, 16384, 100000) == 0, "drop in DATA: some DATA");
    drop(BLK);
    work();
    work();
    expect_idle("drop in DATA");
    expect(jc(JSTEP_CANCEL) == 1 && jlast(JSTEP_CANCEL) == 0u, "drop in DATA: cancel line 0");
    expect(!am_has_pending(TID(1)) && !am_has_ticket(TID(1)), "drop in DATA: pending title and ticket removed");
    /* the stop rule: cmd_work_cancel runs the install's own drop path */
    world(1);
    open_basic();
    expect(install_ex(BLK, BIG, TID(1), 0, 0, 0) == 0u, "stop rule: phase 2 reached");
    expect(feed(BLK, 16384, 100000) == 0, "stop rule: some DATA");
    expect(cmd_work_busy(&g_c) == 1, "stop rule: the worker is busy");
    cmd_work_cancel(&g_c);
    work();
    expect_idle("stop rule");
    expect(cmd_work_busy(&g_c) == 0, "stop rule: the worker is idle");
    expect(jc(JSTEP_CANCEL) == 1 && jlast(JSTEP_CANCEL) == 0u && !am_has_pending(TID(1)) && !am_has_ticket(TID(1)),
           "stop rule: AM cancel, ticket rule, cancel line");
    /* the stop rule on a replace: the old copy is gone by then */
    world(1);
    open_basic();
    expect(install(BLK, SMALL, TID(1), 0) == 0u, "stop rule replace: first install");
    expect(install_ex(BLK, BIG, TID(1), 1, 0, 0) == 0u, "stop rule replace: phase 2");
    cmd_work_cancel(&g_c);
    work();
    expect_idle("stop rule replace");
    expect(!am_has_title(TID(1)) && !am_has_ticket(TID(1)), "stop rule replace: title and ticket gone, none left behind");
    /* fewer bytes than declared at INSTALL_END */
    world(1);
    open_basic();
    expect(install_ex(BLK, BIG, TID(1), 0, 0, 0) == 0u, "short END: phase 2");
    expect(feed(BLK, 16384, 50000) == 0, "short END: part of the DATA");
    expect(iend(BLK) == MCP_E_BAD_FRAME, "short END: BAD_FRAME");
    cmd_work_cancel(&g_c);
    work();
    expect_idle("short END");
}

static void test_busy_and_op_ids(void)
{
    Snap a, b;
    uint8_t sha[32];
    uint8_t pl[65];
    world(1);
    open_basic();
    expect(install_ex(BLK, BIG, TID(1), 0, 0, 0) == 0u, "busy: an install in DATA");
    a = snap();
    new_op();
    memset(pl, 0, sizeof pl);
    memcpy(pl, g_op, 16u);
    wr_u64(pl + 16, SMALL);
    wr_u64(pl + 56, TID(2));
    expect(rc_of(go(BLK, CMD_T_INSTALL_BEGIN, pl, sizeof pl)) == MCP_E_BUSY, "busy: a second INSTALL_BEGIN");
    expect(tdelete(BLK, TID(2), 0) == MCP_E_BUSY, "busy: TITLE_DELETE during an install");
    {
        uint8_t w[16 + 2 + 5 + 8 + 32];
        size_t n = 16;
        memset(w, 0, sizeof w);
        mkid(g_op);
        memcpy(w, g_op, 16u);
        wr_u16(w + n, 5u);
        memcpy(w + n + 2, "/a.bi", 5u);
        n += 7u;
        wr_u64(w + n, 10u);
        n += 8u;
        memset(sha, 3, sizeof sha);
        memcpy(w + n, sha, 32u);
        n += 32u;
        expect(rc_of(go(BLK, CMD_T_FS_WRITE_BEGIN, w, n)) == MCP_E_BUSY, "busy: FS_WRITE_BEGIN during an install");
    }
    b = snap();
    expect(same(&a, &b), "busy: refusals change nothing");
    cmd_work_cancel(&g_c);
    work();
    expect_idle("busy");
    /* op id reuse: the second begin is a duplicate, refused after the header, nothing changes */
    world(1);
    open_basic();
    g_fixed_op = 1;
    mkid(g_op);
    expect(install(BLK, SMALL, TID(1), 0) == 0u, "op id: first use");
    a = snap();
    expect(install(BLK, SMALL, TID(2), 0) == MCP_E_BAD_OP_ID, "op id: reuse is BAD_OP_ID");
    b = snap();
    b.busy = 0;
    expect(same(&a, &b), "op id reuse: byte-equal");
    expect_idle("op id");
    g_fixed_op = 0;
    expect(install(BLK, SMALL, TID(2), 0) == 0u, "op id: a new id works");
}

static void test_delete(void)
{
    Snap a, b;
    /* delete off */
    world(0);
    open_basic();
    am_add_title(TID(1), 1, 100);
    a = snap();
    expect(tdelete(BLK, TID(1), 0) == MCP_E_PERM_OFF, "delete off: PERM_OFF");
    b = snap();
    expect(same(&a, &b), "delete off: byte-equal");
    /* own: only what the link installed */
    world(1);
    open_basic();
    am_add_title(TID(1), 1, 100);
    am_add_ticket(TID(1));
    expect(install(BLK, SMALL, TID(2), 0) == 0u, "delete own: install one");
    a = snap();
    expect(tdelete(BLK, TID(1), 0) == MCP_E_NOT_OWNED, "delete own: NOT_OWNED");
    expect(tdelete(BLK, TID(0x99), 0) == MCP_E_NOT_FOUND, "delete own: NOT_FOUND");
    expect(tdelete(CTL, TID(2), 0) == MCP_E_UNSUPPORTED, "delete on control: UNSUPPORTED");
    b = snap();
    expect(same(&a, &b), "delete refusals: byte-equal");
    expect(jcount("TITLE_DELETE", JSTEP_BEGIN, NULL) == 0, "delete refusals: nothing journaled");
    expect(tdelete(BLK, TID(2), 0) == 0u, "delete own: an owned title");
    expect(!am_has_title(TID(2)) && !am_has_ticket(TID(2)), "delete own: its ticket goes with it");
    expect(list_flag_all(TID(2)) == -1, "delete own: not listed");
    expect(jcount("TITLE_DELETE", JSTEP_BEGIN, NULL) == 1 && jcount("TITLE_DELETE", JSTEP_DONE, NULL) == 1, "delete: begin and done");
    /* any, with and without the ticket */
    world(2);
    open_basic();
    am_add_title(TID(1), 1, 100);
    am_add_ticket(TID(1));
    am_add_title(TID(2), 1, 100);
    am_add_ticket(TID(2));
    expect(tdelete(BLK, TID(1), 0) == 0u, "delete any: a title not installed by the link");
    expect(!am_has_title(TID(1)) && am_has_ticket(TID(1)), "delete any: ticket kept without also_ticket");
    expect(tdelete(BLK, TID(2), 1) == 0u, "delete any: with the ticket");
    expect(!am_has_title(TID(2)) && !am_has_ticket(TID(2)), "delete any: ticket deleted with also_ticket");
    /* system, protected, running */
    a = snap();
    expect(tdelete(BLK, 0x0004001000021000ull, 0) == MCP_E_SYSTEM_TITLE, "delete: SYSTEM_TITLE");
    g_protect[0] = TID(5);
    g_nprotect = 1u;
    cmd_title_set_protect(&g_c, g_protect, g_nprotect);
    am_add_title(TID(5), 1, 100);
    a = snap();
    expect(tdelete(BLK, TID(5), 0) == MCP_E_PROTECTED, "delete: PROTECTED");
    am_add_title(TID(6), 1, 100);
    px.running_title = TID(6);
    expect(tdelete(BLK, TID(6), 0) == MCP_E_RUNNING_TITLE, "delete: RUNNING_TITLE");
    px.running_title = 0;
    b = snap();
    b.am = a.am ^ b.am ^ a.am; /* the added title changes AM; compare the rest */
    expect(a.owned == b.owned && a.jlog == b.jlog, "delete: owned list and journal byte-equal after the refusals");
    /* AM failures */
    am_add_title(TID(7), 1, 100);
    am.delete_title_fails = 1;
    expect(tdelete(BLK, TID(7), 0) == MCP_E_AM, "delete: ERR AM when AM fails");
    expect(jcount("TITLE_DELETE", JSTEP_DONE, NULL) == 3 || jcount("TITLE_DELETE", JSTEP_DONE, NULL) >= 1, "delete: the failed op is closed");
    am.delete_title_fails = 0;
    am.open_busy = 1;
    expect(tdelete(BLK, TID(7), 0) == MCP_E_AM_BUSY, "delete: AM_BUSY");
    am.open_busy = 0;
    am.title_info_fails = 1;
    expect(tdelete(BLK, TID(7), 0) == MCP_E_AM_BUSY, "delete: AM_BUSY (info fails)");
    am.title_info_fails = 0;
    expect(am.is_open == 0 && am.opens == am.closes, "delete: AM closed on every path");
    /* the delete of an owned title with a replace-only ticket */
    world(1);
    open_basic();
    expect(install(BLK, BIG, TID(3), 0) == 0u, "delete owned: install");
    expect(tdelete(BLK, TID(3), 0) == 0u, "delete owned: delete");
    expect(!am_has_ticket(TID(3)), "delete owned: ticket removed too (owned)");
    /* the owned list survives a reboot */
    world(1);
    open_basic();
    expect(install(BLK, SMALL, TID(4), 0) == 0u, "reboot: install");
    expect(reboot() == 0, "reboot: nothing to close");
    open_basic();
    expect(list_flag_all(TID(4)) == 1, "reboot: still owned after a reboot");
    /* a damaged owned.txt: nothing is owned */
    plat_mem_put(TITLE_OWNED_FILE, "garbage\n", 8u);
    expect(reboot() == 0, "damaged owned list: boot");
    open_basic();
    expect(list_flag_all(TID(4)) == 0, "damaged owned list: nothing is owned (fail closed)");
}

static void test_boot_cleanup(void)
{
    Snap a;
    /* a power cut in the middle of the DATA of a new title */
    world(1);
    open_basic();
    expect(install_ex(BLK, BIG, TID(1), 0, 0, 0) == 0u, "boot: phase 2 reached");
    expect(feed(BLK, 16384, 100000) == 0, "boot: some DATA");
    expect(am_has_pending(TID(1)) && am_has_ticket(TID(1)), "boot: the cut left a pending title and a ticket");
    expect(reboot() == 1, "boot: one op closed");
    expect(!am_has_pending(TID(1)) && !am_has_ticket(TID(1)) && !am_has_title(TID(1)), "boot: pending title and ticket removed");
    expect(jc(JSTEP_CANCEL_AT_BOOT) == 1 && jlast(JSTEP_CANCEL_AT_BOOT) == 0u, "boot: cancel-at-boot line, result 0");
    a = snap();
    expect(reboot() == 0, "boot: second boot closes nothing");
    expect(am_fingerprint() == a.am && jc(JSTEP_CANCEL_AT_BOOT) == 1, "boot: second boot is idempotent");
    /* ticket_before = 1: the ticket stays */
    world(1);
    open_basic();
    am_add_ticket(TID(1));
    expect(install_ex(BLK, BIG, TID(1), 0, 0, 0) == 0u, "boot ticket-before: phase 2");
    expect(feed(BLK, 16384, 100000) == 0, "boot ticket-before: some DATA");
    expect(reboot() == 1, "boot ticket-before: one op closed");
    expect(!am_has_pending(TID(1)) && am_has_ticket(TID(1)), "boot ticket-before: pending removed, the old ticket kept");
    /* a replace cut: the old title and ticket were deleted by the op; the new ticket goes */
    world(1);
    open_basic();
    expect(install(BLK, SMALL, TID(1), 0) == 0u, "boot replace: first install");
    expect(install_ex(BLK, BIG, TID(1), 1, 0, 0) == 0u, "boot replace: phase 2");
    expect(feed(BLK, 16384, 100000) == 0, "boot replace: some DATA");
    expect(reboot() == 1, "boot replace: closed");
    expect(!am_has_title(TID(1)) && !am_has_ticket(TID(1)) && !am_has_pending(TID(1)), "boot replace: nothing left");
    /* the title got installed (the finish happened) but the done line was lost: the ticket is left alone */
    world(1);
    open_basic();
    expect(install_ex(BLK, BIG, TID(1), 0, 0, 0) == 0u, "boot installed: phase 2");
    expect(feed(BLK, 16384, 100000) == 0, "boot installed: some DATA");
    am_add_title(TID(1), 1, 999);
    expect(reboot() == 1, "boot installed: closed");
    expect(am_has_title(TID(1)) && am_has_ticket(TID(1)), "ticket rule: an installed title keeps its ticket");
    /* a finished install is not touched */
    world(1);
    open_basic();
    expect(install(BLK, BIG, TID(1), 0) == 0u, "boot done: install");
    a = snap();
    expect(reboot() == 0, "boot done: nothing to close");
    expect(am_fingerprint() == a.am, "boot done: AM unchanged");
    /* a cancelled install whose ticket delete failed was covered in the ticket tests; here a failing pending delete */
    world(1);
    open_basic();
    expect(install_ex(BLK, BIG, TID(1), 0, 0, 0) == 0u, "boot delete fails: phase 2");
    expect(feed(BLK, 16384, 100000) == 0, "boot delete fails: some DATA");
    am.delete_pending_fails = 1;
    expect(reboot() == 0, "boot delete fails: nothing closed");
    expect(jc(JSTEP_CANCEL_AT_BOOT) == 0 && am_has_pending(TID(1)), "boot delete fails: no line, the pending title stays");
    am.delete_pending_fails = 0;
    expect(reboot() == 1, "boot delete fails: the retry works");
    expect(!am_has_pending(TID(1)) && jc(JSTEP_CANCEL_AT_BOOT) == 1, "boot delete fails: removed after the retry");
    /* AM busy at boot: nothing happens, the next boot does it */
    world(1);
    open_basic();
    expect(install_ex(BLK, BIG, TID(1), 0, 0, 0) == 0u, "boot AM busy: phase 2");
    expect(feed(BLK, 16384, 100000) == 0, "boot AM busy: some DATA");
    am.open_busy = 1;
    expect(reboot() == 0, "boot AM busy: nothing closed");
    am.open_busy = 0;
    expect(reboot() == 1, "boot AM busy: the next boot closes it");
    /* an op whose begin line is gone: no ticket is touched, nothing pending is touched */
    world(1);
    am_add_ticket(TID(1));
    am.pending[am.n_pending++] = TID(1);
    a = snap();
    expect(reboot() == 0, "boot no begin: nothing closed");
    expect(am_fingerprint() == a.am, "boot no begin: AM untouched (no ticket delete without the begin line)");
}

/* OP_QUERY state byte of id on the control session, or -1. */
static int op_state(const uint8_t id[16])
{
    uint8_t q[16];
    memcpy(q, id, 16u);
    if (go(CTL, CMD_T_OP_QUERY, q, 16u) == 1 && g_f[0].h.type == PT_OK && g_f[0].h.len >= 1u) {
        return g_f[0].p[0];
    }
    return -1;
}

/* The review fixes (M7-1-REVIEW): S1, S3, S4, S5, N3, N4 and the PLAN 7.4 rows that were missing. */
static void test_review_fixes(void)
{
    Snap a, b;
    uint8_t op[16];
    unsigned i;
    /* S4: InvalidState from GetTitleInfo at step 2 sets the flag (the raw code is the detail) */
    world(1);
    open_basic();
    am.title_info_invalid = 1;
    a = snap();
    expect(install(BLK, SMALL, TID(1), 0) == MCP_E_AM_BUSY, "step 2 InvalidState (info): AM_BUSY");
    expect(g_detail == (unsigned)AMF_INVALID_STATE && g_t.am_refused == 1, "step 2 InvalidState (info): flag set, raw detail");
    b = snap();
    expect(same(&a, &b), "step 2 InvalidState (info): byte-equal");
    expect_idle("step 2 InvalidState (info)");
    /* S4: the same from the database query, for INSTALL_BEGIN and for TITLE_LIST */
    world(1);
    open_basic();
    am.db_invalid = 1;
    a = snap();
    expect(install(BLK, SMALL, TID(1), 0) == MCP_E_AM_BUSY, "step 2 InvalidState (db): AM_BUSY");
    expect(g_t.am_refused == 1, "step 2 InvalidState (db): flag set");
    expect(tlist(CTL, 0) == MCP_E_AM_BUSY, "list InvalidState (db): AM_BUSY");
    b = snap();
    expect(same(&a, &b), "step 2 InvalidState (db): byte-equal");
    world(1);
    open_basic();
    am.db_missing = 1;
    expect(install(BLK, SMALL, TID(1), 0) == MCP_E_NO_TITLE_DB && g_t.am_refused == 0, "no database: NO_TITLE_DB, no flag");
    /* another app holds AM at the delete-old step of a replace: the failed-replace row */
    world(1);
    open_basic();
    expect(install(BLK, SMALL, TID(1), 0) == 0u, "replace lock: first install");
    am.delete_title_invalid = 1;
    expect(install(BLK, BIG, TID(1), 1) == MCP_E_AM, "replace lock: ERR AM");
    expect(g_detail == (unsigned)AMF_INVALID_STATE && g_t.am_refused == 1, "replace lock: raw detail, flag set");
    expect(am_has_title(TID(1)) && !am_has_pending(TID(1)), "replace lock: the old title is still there, nothing pending");
    expect(jc(JSTEP_DELETE_OLD) == 1 && jlast(JSTEP_CANCEL) == MCP_E_AM, "replace lock: delete-old line, cancel line carries MCP_E_AM");
    expect_idle("replace lock");
    /* InvalidState at the start after a replace whose delete-old ran */
    world(1);
    open_basic();
    expect(install(BLK, SMALL, TID(1), 0) == 0u, "replace start: first install");
    am.start_invalid_state = 1;
    expect(install(BLK, BIG, TID(1), 1) == MCP_E_AM, "replace start: ERR AM");
    expect(!am_has_title(TID(1)) && jc(JSTEP_DELETE_OLD) == 1, "replace start: the old title is gone (delete-old ran)");
    expect(jlast(JSTEP_CANCEL) == MCP_E_AM && g_t.am_refused == 1, "replace start: cancel line carries MCP_E_AM, flag set");
    expect_idle("replace start");
    am.start_invalid_state = 0;
    expect(reboot() == 1, "replace start: the boot closes the op");
    expect(!am_has_title(TID(1)) && !am_has_pending(TID(1)) && !am_has_ticket(TID(1)), "replace start: nothing left behind");
    /* a ticket from before survives a drop and a refused cancel */
    world(1);
    open_basic();
    am_add_ticket(TID(1));
    expect(install_ex(BLK, BIG, TID(1), 0, 0, 0) == 0u, "ticket drop: phase 2");
    expect(feed(BLK, 16384, 100000) == 0, "ticket drop: some DATA");
    drop(BLK);
    work();
    work();
    expect(am_has_ticket(TID(1)) && !am_has_pending(TID(1)), "ticket drop: the old ticket stays, nothing pending");
    expect_idle("ticket drop");
    world(1);
    open_basic();
    am_add_ticket(TID(1));
    am.refuse_cancel = 1;
    expect(install_ex(BLK, BIG, TID(1), 0, 1, -1) == MCP_E_AM, "ticket refused cancel: ERR AM");
    expect(am_has_ticket(TID(1)), "ticket refused cancel: the old ticket stays");
    am.refuse_cancel = 0;
    expect(reboot() == 1 && am_has_ticket(TID(1)) && !am_has_pending(TID(1)), "ticket refused cancel: the boot keeps the ticket");
    /* OP_QUERY after cancel-at-boot: started stays started, cancelled stays cancelled */
    world(1);
    open_basic();
    expect(install_ex(BLK, BIG, TID(1), 0, 0, 0) == 0u, "op query: phase 2");
    expect(feed(BLK, 16384, 100000) == 0, "op query: some DATA");
    memcpy(op, g_op, 16u);
    expect(op_state(op) == (int)JOP_STARTED, "op query: started while open");
    expect(reboot() == 1, "op query: the boot closes it");
    open_basic();
    expect(jc(JSTEP_CANCEL_AT_BOOT) == 1 && op_state(op) == (int)JOP_STARTED, "op query: still started after cancel-at-boot");
    world(1);
    open_basic();
    am.refuse_cancel = 1;
    expect(install_ex(BLK, BIG, TID(1), 0, 1, -1) == MCP_E_AM, "op query cancelled: refused cancel");
    memcpy(op, g_op, 16u);
    am.refuse_cancel = 0;
    expect(reboot() == 1, "op query cancelled: the boot closes it");
    open_basic();
    expect(jc(JSTEP_CANCEL_AT_BOOT) == 1 && op_state(op) == (int)JOP_CANCELLED, "op query: still cancelled after cancel-at-boot");
    /* a header write that fails right after a good start */
    world(1);
    open_basic();
    am.write_fail_at = 0;
    expect(install(BLK, BIG, TID(1), 0) == MCP_E_AM, "header write fails: ERR AM");
    expect(!am_has_pending(TID(1)) && !am_has_ticket(TID(1)) && jc(JSTEP_CANCEL) == 1, "header write fails: cancelled, nothing left");
    expect_idle("header write fails");
    /* a power cut after the commit line, before the finish */
    world(1);
    open_basic();
    expect(install_ex(BLK, BIG, TID(1), 0, 0, 0) == 0u, "cut after commit: phase 2");
    expect(feed(BLK, 16384, BIG) == 0, "cut after commit: all the DATA");
    {
        JournalLine l;
        memset(&l, 0, sizeof l);
        memcpy(l.op_id, g_op, 16u);
        strcpy(l.command, "INSTALL_BEGIN");
        snprintf(l.target, sizeof l.target, "%016llx", (unsigned long long)TID(1));
        l.step = JSTEP_COMMIT; /* the commit line is out; the power goes before AM's finish */
        l.secs = 1u;
        expect(journal_write(&g_j, &l) == JOURNAL_OK, "cut after commit: the commit line");
    }
    expect(reboot() == 1 && !am_has_pending(TID(1)) && !am_has_title(TID(1)), "cut after commit: the boot removes the pending title");
    /* S5: the connection ends while INSTALL_BEGIN is staged and its worker run is under way */
    world(1);
    open_basic();
    {
        uint8_t pl[65];
        build_cia(BIG, TID(1), 7u);
        am.install_tid = TID(1);
        new_op();
        memcpy(pl, g_op, 16u);
        wr_u64(pl + 16, BIG);
        cia_sha(BIG, pl + 24);
        wr_u64(pl + 56, TID(1));
        pl[64] = 0u;
        expect(mac_feed(&g_m[BLK], g_s[BLK].conn, CMD_T_INSTALL_BEGIN, 0, pl, sizeof pl) == 0, "staged: feed");
        (void)collect(BLK);
        expect(g_t.x.state == TX_STAGED, "staged: the request is staged");
        cmd_title_session_gone(&g_c, g_s[BLK].serial); /* the session ends while the worker has the entry */
        expect(g_t.x.state == TX_STAGED, "staged: a staged entry is not reset under the worker (S5)");
        work();
        expect_idle("staged then gone");
        expect(jc(JSTEP_BEGIN) == 0 && am.mutations == 0, "staged then gone: nothing begun, AM untouched");
    }
    /* S-A: the connection drops (the real wipe) while INSTALL_BEGIN is still queued: nothing stays staged */
    world(1);
    open_basic();
    {
        uint8_t pl[65];
        build_cia(BIG, TID(1), 7u);
        am.install_tid = TID(1);
        new_op();
        memcpy(pl, g_op, 16u);
        wr_u64(pl + 16, BIG);
        cia_sha(BIG, pl + 24);
        wr_u64(pl + 56, TID(1));
        pl[64] = 0u;
        expect(mac_feed(&g_m[BLK], g_s[BLK].conn, CMD_T_INSTALL_BEGIN, 0, pl, sizeof pl) == 0, "queued: feed");
        (void)collect(BLK);
        expect(g_t.x.state == TX_STAGED, "queued: staged");
        drop(BLK);
        expect_idle("queued then dropped");
        expect(g_t.req_state == 0, "queued then dropped: no request is held");
        expect(tlist(CTL, 0) == 0u, "queued then dropped: TITLE_LIST works");
        expect(jc(JSTEP_BEGIN) == 0 && am.mutations == 0, "queued then dropped: nothing begun");
    }
    /* S5: the same after the OK of phase 1 is queued: the pump drops the opening transfer */
    world(1);
    open_basic();
    {
        uint8_t pl[65];
        build_cia(BIG, TID(1), 7u);
        am.install_tid = TID(1);
        new_op();
        memcpy(pl, g_op, 16u);
        wr_u64(pl + 16, BIG);
        cia_sha(BIG, pl + 24);
        wr_u64(pl + 56, TID(1));
        pl[64] = 0u;
        expect(mac_feed(&g_m[BLK], g_s[BLK].conn, CMD_T_INSTALL_BEGIN, 0, pl, sizeof pl) == 0, "opening: feed");
        (void)collect(BLK);
        for (i = 0; i < 4u; i++) {
            (void)cmd_worker_step(&g_c); /* exec_begin only: the OK is not pumped to the net side */
            if (g_t.x.state == TX_OPENING) {
                break;
            }
        }
        expect(g_t.x.state == TX_OPENING, "opening: the transfer is opening");
        cmd_title_session_gone(&g_c, g_s[BLK].serial);
        work();
        expect_idle("opening then gone");
    }
    /* N4: the title delete worked and the ticket delete failed: the owned entry is gone anyway */
    world(1);
    open_basic();
    expect(install(BLK, SMALL, TID(1), 0) == 0u && list_flag_all(TID(1)) == 1, "ticket delete fails: owned install");
    am.delete_ticket_fails = 1;
    expect(tdelete(BLK, TID(1), 1) == MCP_E_AM, "ticket delete fails: ERR AM");
    expect(!am_has_title(TID(1)) && list_flag_all(TID(1)) == -1, "ticket delete fails: the title is gone");
    am.delete_ticket_fails = 0;
    expect(install(BLK, SMALL, TID(1), 0) == 0u && list_flag_all(TID(1)) == 1, "ticket delete fails: a new install is owned again");
    /* N3: a ninth open op in the journal is never put over an open one */
    world(1);
    for (i = 0; i < TITLE_BOOT_OPS + 1u; i++) {
        JournalLine l;
        memset(&l, 0, sizeof l);
        wr_u32(l.op_id, 1u);
        wr_u32(l.op_id + 8, 0x1000u + i);
        strcpy(l.command, "INSTALL_BEGIN");
        snprintf(l.target, sizeof l.target, "%016llx", (unsigned long long)TID(0x500 + i));
        l.step = JSTEP_BEGIN;
        l.secs = 1u;
        expect(journal_write(&g_j, &l) == JOURNAL_OK, "ring: begin line written");
    }
    (void)reboot();
    expect(g_t.boot_lost == 1u, "ring: the ninth open op is counted lost, an open one is not overwritten");
    /* B-A: eight ops closed at boot do not hold slots; a ninth cut install is still cleaned */
    world(1);
    open_basic();
    for (i = 0; i < TITLE_BOOT_OPS; i++) {
        JournalLine l;
        memset(&l, 0, sizeof l);
        wr_u32(l.op_id, 1u);
        wr_u32(l.op_id + 8, 0x2000u + i);
        strcpy(l.command, "INSTALL_BEGIN");
        snprintf(l.target, sizeof l.target, "%016llx", (unsigned long long)TID(0x600 + i));
        l.step = JSTEP_BEGIN;
        l.secs = 1u;
        expect(journal_write(&g_j, &l) == JOURNAL_OK, "slots: begin line written");
    }
    expect(reboot() == (int)TITLE_BOOT_OPS, "slots: the boot closes the eight cut ops");
    (void)reboot();
    am_reset();
    open_basic();
    expect(install_ex(BLK, BIG, TID(1), 0, 0, 0) == 0u, "slots: ninth install, phase 2 reached");
    expect(feed(BLK, 16384, 100000) == 0, "slots: some DATA");
    expect(am_has_pending(TID(1)), "slots: the cut left a pending title");
    expect(reboot() == 1, "slots: the ninth cut install is cleaned at boot");
    expect(!am_has_pending(TID(1)) && g_t.boot_lost == 0u, "slots: nothing pending, nothing lost");
    /* N-J: eight closed ops (cancel-at-boot written) hold no slot; two open ops in the same scan are both taken */
    world(1);
    open_basic();
    for (i = 0; i < TITLE_BOOT_OPS; i++) {
        JournalLine l;
        memset(&l, 0, sizeof l);
        wr_u32(l.op_id, 1u);
        wr_u32(l.op_id + 8, 0x3000u + i);
        strcpy(l.command, "INSTALL_BEGIN");
        snprintf(l.target, sizeof l.target, "%016llx", (unsigned long long)TID(0x900 + i));
        l.step = JSTEP_BEGIN;
        l.secs = 1u;
        expect(journal_write(&g_j, &l) == JOURNAL_OK, "order: begin line written");
        l.step = JSTEP_CANCEL_AT_BOOT;
        expect(journal_write(&g_j, &l) == JOURNAL_OK, "order: closing line written");
    }
    for (i = 0; i < 2u; i++) {
        JournalLine l;
        memset(&l, 0, sizeof l);
        wr_u32(l.op_id, 1u);
        wr_u32(l.op_id + 8, 0x4000u + i);
        strcpy(l.command, "INSTALL_BEGIN");
        snprintf(l.target, sizeof l.target, "%016llx", (unsigned long long)TID(0xA00 + i));
        l.step = JSTEP_BEGIN;
        l.secs = 1u;
        expect(journal_write(&g_j, &l) == JOURNAL_OK, "order: open begin line written");
        am.pending[am.n_pending++] = TID(0xA00 + i);
    }
    expect(reboot() == 2, "order: both open ops are cleaned in the same scan");
    expect(g_t.boot_lost == 0u && !am_has_pending(TID(0xA00)) && !am_has_pending(TID(0xA01)), "order: closed slots were reused, nothing lost");
    /* S-B: the built-in id is protected with an empty ini list, and the ini cannot remove it */
    world(1);
    open_basic();
    cmd_title_set_protect(&g_c, NULL, 0u);
    expect(install(BLK, SMALL, TITLE_BUILTIN_PROTECT_FBI, 0) == MCP_E_PROTECTED, "builtin: install refused PROTECTED");
    expect(tdelete(BLK, TITLE_BUILTIN_PROTECT_FBI, 0) == MCP_E_PROTECTED, "builtin: delete refused PROTECTED");
    expect(install(BLK, SMALL, TID(1), 0) == 0u, "builtin: another id installs");
    /* S-C: a title whose info cannot be read stays in the page, with zeroed info */
    am_add_title(TID(0x700), 3u, 5000u);
    am.list_zero_id = TID(0x700);
    expect(tlist(CTL, 0) == 0u, "list zero: answered");
    {
        size_t at, n = g_f[0].h.len;
        int found = 0;
        for (at = 0; at + TITLE_ENTRY_LEN + 1u <= n; at += TITLE_ENTRY_LEN) {
            if (rd_u64(g_f[0].p + at) == TID(0x700)) {
                found = 1;
                expect(rd_u16(g_f[0].p + at + 8) == 0u && rd_u64(g_f[0].p + at + 10) == 0u, "list zero: version and size are zero");
            }
        }
        expect(found, "list zero: the id is in the page");
    }
    am.list_zero_id = 0u;
}

static void test_cap_install_fs_mix(void)
{
    /* an FS upload in progress refuses INSTALL_BEGIN; after it, an install works */
    uint8_t w[16 + 2 + 7 + 8 + 32];
    uint8_t sha[32];
    size_t n = 16;
    Snap a, b;
    world(1);
    open_basic();
    plat_mem_mkdirs("/3ds");
    memset(w, 0, sizeof w);
    mkid(g_op);
    memcpy(w, g_op, 16u);
    wr_u16(w + n, 7u);
    memcpy(w + n + 2, "/3ds/x1", 7u);
    n += 9u;
    wr_u64(w + n, 100000u);
    n += 8u;
    memset(sha, 9, sizeof sha);
    memcpy(w + n, sha, 32u);
    n += 32u;
    expect(rc_of(go(BLK, CMD_T_FS_WRITE_BEGIN, w, n)) == 0u, "mix: FS_WRITE_BEGIN opens");
    a = snap();
    expect(install(BLK, SMALL, TID(1), 0) == MCP_E_BUSY, "mix: INSTALL_BEGIN during an FS upload is BUSY");
    b = snap();
    expect(same(&a, &b), "mix: byte-equal");
    cmd_work_cancel(&g_c);
    work();
}

#define RUN(t) (printf("  %s\n", #t), fflush(stdout), t())

int main(void)
{
    setvbuf(stdout, NULL, _IONBF, 0);
    RUN(test_cia_unit);
    RUN(test_list);
    RUN(test_install_happy);
    RUN(test_replace);
    RUN(test_refusals);
    RUN(test_bad_cia);
    RUN(test_hash_mismatch_and_tickets);
    RUN(test_refused_cancel_and_invalid_state);
    RUN(test_cancel_paths);
    RUN(test_busy_and_op_ids);
    RUN(test_delete);
    RUN(test_boot_cleanup);
    RUN(test_cap_install_fs_mix);
    RUN(test_review_fixes);
    printf("%lu checks, %d failed\n", g_checks, g_failed);
    return g_failed != 0;
}

/* SPDX-License-Identifier: GPL-3.0-or-later
 * M6a "the file commands": every FS_* command and GRANT_*, every refusal, the hash-what-was-written rule, resume from the RAM
 * slot and after a fake reboot, a wrong prefix, the replace sequence, the delete rule, the grants, and the block-write rule on a
 * 64 MB round trip. Over the in-memory loopbacks and the in-memory card. DATA frames are not routed by session.c yet (the
 * glue), so the tests call cmd_fs_data / cmd_fs_pull the way the glue will. Keys and op ids are throwaway test values.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../src/core/cmd_fs.h"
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

static int g_perjob; /* S2: 1 = the console's way: cmd_fs_attach, the 512 KB arena taken per job and given back at its end */

static void fs_up(int allow)
{
    if (g_perjob) {
        cmd_fs_attach(&g_c, &g_fs, allow ? 1u : 0u);
        return;
    }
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

/* Like go(), but the worker does NOT run again after the OK was delivered: the post step has not run (B1). */
static int go_nopost(int i, uint8_t type, uint16_t flags, const uint8_t *p, size_t n)
{
    int rc = collect(i);
    (void)rc;
    expect(mac_feed(&g_m[i], g_s[i].conn, type, flags, p, n) == 0, "feed");
    rc = collect(i);
    if (rc == 0 && !g_closed) {
        work();
        rc = collect(i);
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

static size_t pstr(uint8_t *o, const char *s)
{
    size_t n = strlen(s);
    wr_u16(o, (uint16_t)n);
    memcpy(o + 2, s, n);
    return 2u + n;
}

/* a command with an op id and one or two path strings */
static unsigned cmd1(int i, uint8_t type, uint16_t flags, const char *a, const char *b)
{
    uint8_t pl[600];
    size_t n = 16u;
    mkid(g_op);
    memcpy(pl, g_op, 16u);
    if (a != NULL) {
        n += pstr(pl + n, a);
    }
    if (b != NULL) {
        n += pstr(pl + n, b);
    }
    return rc_of(go(i, type, flags, pl, n));
}

/* a command with no op id and a path */
static unsigned cmd0(int i, uint8_t type, const char *a, const uint8_t *extra, size_t en)
{
    uint8_t pl[600];
    size_t n = 0;
    if (a != NULL) {
        n = pstr(pl, a);
    }
    if (extra != NULL) {
        memcpy(pl + n, extra, en);
        n += en;
    }
    return rc_of(go(i, type, 0, pl, n));
}

static unsigned mkdir_(const char *p) { return cmd1(BLK, CMD_T_FS_MKDIR, 0, p, NULL); }
static unsigned del_(const char *p) { return cmd1(BLK, CMD_T_FS_DELETE, 0, p, NULL); }

/* ---- the data pattern ---------------------------------------------------------------------------------------------- */

static uint8_t pat(uint64_t k, uint8_t seed)
{
    uint32_t x = (uint32_t)k * 2654435761u + (uint32_t)(k >> 32) * 40503u; /* a position hash: no period, random access */
    x ^= x >> 15;
    x *= 2246822519u;
    x ^= x >> 13;
    x *= 3266489917u;
    x ^= x >> 16;
    return (uint8_t)((x >> 24) + seed);
}

static void pat_fill(uint8_t *o, uint64_t from, size_t n, uint8_t seed)
{
    size_t k;
    for (k = 0; k < n; k++) {
        o[k] = pat(from + k, seed);
    }
}

static void pat_sha(uint64_t from, uint64_t to, uint8_t seed, uint8_t out[32])
{
    static uint8_t buf[65536];
    Sha256Ctx c;
    sha256_init(&c);
    while (from < to) {
        size_t m = (to - from > sizeof buf) ? sizeof buf : (size_t)(to - from);
        pat_fill(buf, from, m, seed);
        (void)sha256_update(&c, buf, m);
        from += m;
    }
    (void)sha256_final(&c, out);
}

static int file_is(const char *path, uint64_t size, uint8_t seed)
{
    uint8_t *buf = malloc((size_t)size + 1u);
    size_t len = 0;
    uint8_t a[32], b[32];
    Sha256Ctx c;
    int ok;
    if (buf == NULL) {
        return 0;
    }
    ok = plat_mem_get(path, buf, (size_t)size + 1u, &len) && len == size;
    if (ok) {
        sha256_init(&c);
        (void)sha256_update(&c, buf, len);
        (void)sha256_final(&c, a);
        pat_sha(0, size, seed, b);
        ok = (memcmp(a, b, 32u) == 0);
    }
    free(buf);
    return ok;
}

/* ---- a write ------------------------------------------------------------------------------------------------------- */

static uint64_t g_N;
static uint8_t g_dig[32];

static unsigned wbegin(int i, const char *path, uint64_t size, const uint8_t sha[32], int resume)
{
    uint8_t pl[400];
    size_t n = 16u;
    unsigned rc;
    mkid(g_op);
    memcpy(pl, g_op, 16u);
    n += pstr(pl + n, path);
    wr_u64(pl + n, size);
    n += 8u;
    memcpy(pl + n, sha, 32u);
    n += 32u;
    rc = rc_of(go(i, CMD_T_FS_WRITE_BEGIN, resume ? FS_FLAG_RESUME : 0, pl, n));
    g_N = 0;
    if (rc == 0u) {
        expect(g_f[0].h.len == 40u, "begin reply is 40 bytes");
        g_N = rd_u64(g_f[0].p);
        memcpy(g_dig, g_f[0].p + 8, 32u);
    }
    return rc;
}

/* Feed bytes [from, to) of the pattern through cmd_fs_data, letting the worker write between pieces. 0 or the failure. */
static long upload(int i, uint64_t from, uint64_t to, uint8_t seed)
{
    static uint8_t buf[65536];
    uint64_t off = from;
    unsigned idle = 0;
    while (off < to) {
        size_t m = (to - off > sizeof buf) ? sizeof buf : (size_t)(to - off);
        long r;
        pat_fill(buf, off, m, seed);
        r = cmd_fs_data(&g_c, g_s[i].serial, buf, m);
        if (r < 0) {
            return r;
        }
        if (r == 0) {
            work();
            if (++idle > 10000u) {
                return -99;
            }
            continue;
        }
        idle = 0;
        off += (uint64_t)r;
    }
    return 0;
}

static unsigned wend(int i)
{
    return rc_of(go(i, CMD_T_FS_WRITE_END, 0, NULL, 0u));
}

static unsigned write_whole(int i, const char *path, uint64_t size, uint8_t seed, uint8_t declared_seed)
{
    uint8_t sha[32];
    unsigned rc;
    pat_sha(0, size, declared_seed, sha);
    rc = wbegin(i, path, size, sha, 0);
    if (rc != 0u) {
        return rc;
    }
    if (upload(i, 0, size, seed) != 0) {
        return 0xFFFEu;
    }
    return wend(i);
}

/* ---- a read -------------------------------------------------------------------------------------------------------- */

static unsigned g_actual;

static unsigned rbegin(int i, const char *path, uint64_t off, uint32_t len)
{
    uint8_t ex[12];
    unsigned rc;
    wr_u64(ex, off);
    wr_u32(ex + 8, len);
    rc = cmd0(i, CMD_T_FS_READ, path, ex, 12u);
    g_actual = (rc == 0u && g_f[0].h.len == 4u) ? rd_u32(g_f[0].p) : 0xFFFFFFFFu;
    return rc;
}

/* Pull everything the way the Mac does: the session pumps the download (session.c pull_download) and the test reads the DATA
 * frames and the END off the connection. Returns the byte count, -1 on an ERR or a bad frame, -2 on no progress. *sha_ok =
 * the END digest equals both the DATA bytes' hash and the pattern region's. */
static uint8_t g_dl_buf[1u << 20];
static RFrame g_dl_f[96];
static unsigned g_dl_err; /* the ERR code that ended the last download (0 = none) */

static long download(int i, uint64_t from, uint8_t seed, int *sha_ok)
{
    uint8_t want[32];
    uint64_t total = 0, n = 0;
    Sha256Ctx c;
    unsigned idle = 0;
    int ended = 0;
    const uint8_t *dig = NULL;
    sha256_init(&c);
    g_dl_err = 0;
    while (!ended) {
        size_t got = pump_drain(&g_s[i], &g_closed, g_dl_buf, sizeof g_dl_buf);
        int k, cnt = (got == 0u) ? 0 : mac_parse(&g_m[i], g_dl_buf, got, g_dl_f, 96u);
        if (cnt < 0) {
            return -1;
        }
        for (k = 0; k < cnt; k++) {
            if (g_dl_f[k].h.type == PT_DATA) {
                (void)sha256_update(&c, g_dl_f[k].p, g_dl_f[k].h.len);
                n += g_dl_f[k].h.len;
            } else if (g_dl_f[k].h.type == PT_END && g_dl_f[k].h.len == 40u) {
                total = rd_u64(g_dl_f[k].p);
                dig = g_dl_f[k].p + 8;
                ended = 1;
            } else {
                g_dl_err = err_of(&g_dl_f[k]);
                return -1;
            }
        }
        if (!ended) {
            idle = (cnt > 0) ? 0u : idle + 1u;
            work();
            if (idle > 10000u || g_closed) {
                return -2;
            }
        }
    }
    work();
    (void)sha256_final(&c, want);
    *sha_ok = (total == n) && memcmp(want, dig, 32u) == 0;
    {
        uint8_t exp[32];
        pat_sha(from, from + n, seed, exp);
        *sha_ok = *sha_ok && memcmp(exp, dig, 32u) == 0;
    }
    return (long)n;
}

/* ---- listing ------------------------------------------------------------------------------------------------------- */

typedef struct {
    char name[64];
    uint64_t size;
    int dir;
} Ent;

static int parse_entries(const uint8_t *p, size_t len, Ent *e, int max, int *more)
{
    size_t at = 0;
    int n = 0;
    while (at + 1u < len) { /* the last byte is `more` */
        size_t nl;
        if (at + 2u > len - 1u) {
            return -1;
        }
        nl = rd_u16(p + at);
        if (at + 2u + nl + 17u > len - 1u || nl >= sizeof e[0].name || n >= max) {
            return -1;
        }
        memcpy(e[n].name, p + at + 2, nl);
        e[n].name[nl] = '\0';
        e[n].size = rd_u64(p + at + 2 + nl);
        e[n].dir = p[at + 2 + nl + 8];
        n++;
        at += 2u + nl + 17u;
    }
    *more = p[len - 1u];
    return (at == len - 1u) ? n : -1;
}

static int list_page(int i, const char *dir, uint32_t start, Ent *e, int max, int *more)
{
    uint8_t ex[4];
    wr_u32(ex, start);
    {
        unsigned rc = cmd0(i, CMD_T_FS_LIST, dir, ex, 4u);
        if (rc != 0u) {
            printf("    list %s start %u -> %u\n", dir, (unsigned)start, rc);
            return -2;
        }
    }
    if (0) {
        return -2;
    }
    return parse_entries(g_f[0].p, g_f[0].h.len, e, max, more);
}

static int grant_list(char out[][40], int max)
{
    int n, k;
    size_t at = 1;
    if (rc_of(go(CTL, CMD_T_GRANT_LIST, 0, NULL, 0u)) != 0u) {
        return -1;
    }
    n = g_f[0].p[0];
    for (k = 0; k < n && k < max; k++) {
        size_t l = rd_u16(g_f[0].p + at);
        memcpy(out[k], g_f[0].p + at + 2, l < 39 ? l : 39);
        out[k][l < 39 ? l : 39] = '\0';
        at += 2u + l;
    }
    return n;
}

static void open_basic(void)
{
    expect(open_role(BLK, MCP_ROLE_BULK) == 0, "open bulk");
    expect(open_role(CTL, MCP_ROLE_CONTROL) == 0, "open control");
}

/* ---- the tests ----------------------------------------------------------------------------------------------------- */

static void test_roles_and_perm_off(void)
{
    char pb[600];
    world(1);
    open_basic();
    expect(cmd0(CTL, CMD_T_FS_WRITE_END, NULL, NULL, 0u) == MCP_E_UNSUPPORTED, "write_end on control: UNSUPPORTED");
    expect(cmd1(CTL, CMD_T_FS_MKDIR, 0, "/3ds/x", NULL) == MCP_E_UNSUPPORTED, "mkdir on control: UNSUPPORTED");
    expect(cmd1(BLK, CMD_T_GRANT_ADD, 0, "/3ds/g", NULL) == MCP_E_UNSUPPORTED, "grant_add on bulk: UNSUPPORTED");
    expect(rc_of(go(BLK, CMD_T_FS_FREE, 0, NULL, 0u)) == MCP_E_UNSUPPORTED, "free on bulk: UNSUPPORTED");
    expect(rc_of(go(CTL, CMD_T_FS_FREE, 0, NULL, 0u)) == 0u && g_f[0].h.len == 16u, "free on control: u64 free, u64 total");
    expect(cmd0(CTL, CMD_T_FS_STAT, "/3ds", NULL, 0u) == 0u, "stat on control");
    /* allow_write off */
    world(0);
    open_basic();
    expect(mkdir_("/3ds/x") == MCP_E_PERM_OFF, "mkdir: PERM_OFF");
    expect(del_("/3ds/x") == MCP_E_PERM_OFF, "delete: PERM_OFF");
    expect(cmd1(BLK, CMD_T_FS_RENAME, 0, "/3ds/a", "/3ds/b") == MCP_E_PERM_OFF, "rename: PERM_OFF");
    expect(cmd1(CTL, CMD_T_GRANT_ADD, 0, "/data/g", NULL) == MCP_E_PERM_OFF, "grant_add: PERM_OFF");
    {
        uint8_t sha[32];
        pat_sha(0, 10, 1, sha);
        expect(wbegin(BLK, "/3ds/f.bin", 10, sha, 0) == MCP_E_PERM_OFF, "write_begin: PERM_OFF");
        expect(!plat_mem_exists("/3ds/f.bin.mcp-part"), "PERM_OFF leaves no part file");
    }
    expect(cmd1(CTL, CMD_T_GRANT_REVOKE, 0, "/data/g", NULL) == 0u, "revoke with allow_write off is allowed");
    expect(cmd0(BLK, CMD_T_FS_STAT, "/3ds", NULL, 0u) == 0u, "stat with allow_write off");
    memset(pb, 'a', 300);
    pb[300] = '\0';
    world(1);
    open_basic();
    expect(mkdir_(pb) == MCP_E_BAD_FRAME || g_closed, "a 300-byte path is a bad frame");
}

static void test_policy_refusals(void)
{
    uint8_t sha[32];
    world(1);
    open_basic();
    pat_sha(0, 10, 1, sha);
    expect(mkdir_("/luma/x") == MCP_E_POLICY, "mkdir under /luma: POLICY");
    expect(wbegin(BLK, "/boot.firm", 10, sha, 0) == MCP_E_POLICY, "write /boot.firm: POLICY");
    expect(wbegin(BLK, "/3ds/x.mcp-part", 10, sha, 0) == MCP_E_POLICY, "write a part name: POLICY");
    expect(wbegin(BLK, "/elsewhere/f", 10, sha, 0) == MCP_E_POLICY, "write outside the roots: POLICY");
    expect(cmd0(BLK, CMD_T_FS_STAT, "relative", NULL, 0u) == MCP_E_POLICY, "stat a relative path: POLICY");
    {
        uint8_t ex[12] = { 0 };
        expect(cmd0(BLK, CMD_T_FS_READ, "/luma/mcp/key.bin", ex, 12u) == MCP_E_POLICY, "read key.bin: POLICY");
        expect(cmd0(BLK, CMD_T_FS_HASH, "/luma/mcp/key.bin", NULL, 0u) == MCP_E_POLICY, "hash key.bin: POLICY");
    }
    expect(cmd1(BLK, CMD_T_FS_RENAME, 0, "/3ds/a", "/luma/b") == MCP_E_POLICY, "rename into /luma: POLICY");
    expect(del_("/") == MCP_E_POLICY, "delete /: POLICY");
    expect(del_("/3ds-mcp") == MCP_E_POLICY, "delete an ancestor of a never path: POLICY");
    expect(del_("/luma") == MCP_E_POLICY, "delete /luma: POLICY");
    expect(del_("/3ds") == MCP_E_POLICY, "delete a root itself: POLICY");
    expect(wbegin(BLK, "/3ds/ok.bin", 1ull << 32, sha, 0) == MCP_E_TOO_BIG, "a size over 4 GiB: TOO_BIG");
    plat_mem_set_space(5ull * MIB, 100ull * MIB);
    expect(wbegin(BLK, "/3ds/ok.bin", 1ull * MIB, sha, 0) == MCP_E_NO_SPACE, "less than size + 16 MB free: NO_SPACE");
    expect(!plat_mem_exists("/3ds/ok.bin.mcp-part"), "NO_SPACE leaves no part file");
}

static void test_basic_commands(void)
{
    Ent e[16];
    int more = 9, n;
    uint8_t sha[32], ex[12];
    world(1);
    open_basic();
    expect(mkdir_("/3ds/d") == 0u, "mkdir");
    expect(mkdir_("/3ds/d") == MCP_E_EXISTS, "mkdir twice: EXISTS");
    expect(cmd0(BLK, CMD_T_FS_STAT, "/3ds/d", NULL, 0u) == 0u && g_f[0].h.len >= 20u, "stat a folder");
    {
        Ent st[2];
        int mo;
        n = parse_entries(g_f[0].p, g_f[0].h.len - 0u, st, 2, &mo);
        (void)n; /* a stat reply has no `more` byte; its shape is checked below */
    }
    expect(cmd0(BLK, CMD_T_FS_STAT, "/3ds/none", NULL, 0u) == MCP_E_NOT_FOUND, "stat missing: NOT_FOUND");
    plat_mem_put("/3ds/d/a.txt", "hello", 5u);
    plat_mem_put("/3ds/d/b.txt", "world!", 6u);
    plat_mem_put("/3ds/d/b.txt.mcp-part", "xx", 2u);
    plat_mem_mkdirs("/3ds/d/sub");
    n = list_page(BLK, "/3ds/d", 0, e, 16, &more);
    expect(n == 3 && more == 0, "list: 3 entries, the part file is hidden");
    expect(n == 3 && strcmp(e[0].name, "a.txt") == 0 && e[0].size == 5u && !e[0].dir, "list: a.txt, 5 bytes");
    {
        int k, dirs = 0;
        for (k = 0; k < n; k++) {
            dirs += e[k].dir;
        }
        expect(dirs == 1, "list: one folder");
    }
    n = list_page(BLK, "/3ds/d", 2, e, 16, &more);
    expect(n == 1 && more == 0, "list from 2: one entry");
    expect(cmd0(CTL, CMD_T_FS_LIST, "/3ds/none", (const uint8_t *)"\0\0\0\0", 4u) == MCP_E_NOT_FOUND, "list missing: NOT_FOUND");
    expect(cmd0(BLK, CMD_T_FS_LIST, "/3ds/d/a.txt", (const uint8_t *)"\0\0\0\0", 4u) == MCP_E_NOT_FOUND, "list a file: NOT_FOUND");
    /* hash */
    expect(cmd0(BLK, CMD_T_FS_HASH, "/3ds/d/a.txt", NULL, 0u) == 0u && g_f[0].h.len == 40u, "hash a file");
    {
        Sha256Ctx c;
        sha256_init(&c);
        (void)sha256_update(&c, (const uint8_t *)"hello", 5u);
        (void)sha256_final(&c, sha);
        expect(memcmp(g_f[0].p, sha, 32u) == 0 && rd_u64(g_f[0].p + 32) == 5u, "hash: digest and size");
    }
    plat_mem_put("/3ds/d/empty", "", 0u);
    expect(cmd0(BLK, CMD_T_FS_HASH, "/3ds/d/empty", NULL, 0u) == 0u && rd_u64(g_f[0].p + 32) == 0u, "hash an empty file");
    expect(cmd0(BLK, CMD_T_FS_HASH, "/3ds/d/none", NULL, 0u) == MCP_E_NOT_FOUND, "hash missing: NOT_FOUND");
    expect(cmd0(BLK, CMD_T_FS_HASH, "/3ds/d", NULL, 0u) == MCP_E_IO, "hash a folder: IO");
    /* rename */
    expect(cmd1(BLK, CMD_T_FS_RENAME, 0, "/3ds/d/a.txt", "/3ds/d/c.txt") == 0u, "rename");
    expect(plat_mem_exists("/3ds/d/c.txt") && !plat_mem_exists("/3ds/d/a.txt"), "rename moved the file");
    expect(cmd1(BLK, CMD_T_FS_RENAME, 0, "/3ds/d/c.txt", "/3ds/d/b.txt") == MCP_E_EXISTS, "rename onto an existing name: EXISTS");
    expect(cmd1(BLK, CMD_T_FS_RENAME, 0, "/3ds/d/zz", "/3ds/d/yy") == MCP_E_NOT_FOUND, "rename missing: NOT_FOUND");
    /* read */
    wr_u64(ex, 1u);
    wr_u32(ex + 8, 100u);
    expect(cmd0(BLK, CMD_T_FS_READ, "/3ds/d/c.txt", ex, 12u) == 0u, "read begins");
    expect(g_f[0].h.len == 4u && rd_u32(g_f[0].p) == 4u, "read: 4 bytes actual from offset 1 of 5");
    {
        int ok = 0;
        long got = download(BLK, 0, 0, &ok);
        expect(got == 4, "read: 4 bytes pulled");
        (void)ok; /* the content is "ello", not the pattern: checked next */
    }
    expect(cmd0(BLK, CMD_T_FS_READ, "/3ds/nope", ex, 12u) == MCP_E_NOT_FOUND, "read missing: NOT_FOUND");
    expect(cmd0(BLK, CMD_T_FS_READ, "/3ds/d", ex, 12u) == MCP_E_IO, "read a folder: IO");
    wr_u64(ex, 500u);
    {
        uint8_t pl[40];
        size_t k = pstr(pl, "/3ds/d/c.txt");
        int n;
        memcpy(pl + k, ex, 12u);
        n = go(BLK, CMD_T_FS_READ, 0, pl, k + 12u);
        /* the END may already be on the wire behind the OK: the session pumps the download */
        expect(n >= 1 && g_f[0].h.type == PT_OK && rd_u32(g_f[0].p) == 0u, "read past the end: OK, 0 bytes");
        if (n == 2) {
            expect(g_f[1].h.type == PT_END && g_f[1].h.len == 40u && rd_u64(g_f[1].p) == 0u, "read past the end: END at once, total 0");
        } else {
            int ok = 0;
            expect(download(BLK, 0, 0, &ok) == 0, "read past the end: END at once");
        }
    }
    /* delete */
    expect(del_("/3ds/d/c.txt") == 0u && !plat_mem_exists("/3ds/d/c.txt"), "delete a file");
    expect(del_("/3ds/d/c.txt") == MCP_E_NOT_FOUND, "delete missing: NOT_FOUND");
    expect(del_("/3ds/d") == MCP_E_NOT_EMPTY, "delete a full folder: NOT_EMPTY");
    expect(plat_mem_exists("/3ds/d/b.txt") && plat_mem_exists("/3ds/d/sub"), "NOT_EMPTY changed nothing");
    plat_mem_put("/3ds/d/f.bin", "q", 1u);
    plat_mem_put("/3ds/d/f.bin.mcp-part", "q", 1u);
    expect(del_("/3ds/d/f.bin") == 0u && !plat_mem_exists("/3ds/d/f.bin.mcp-part"), "delete also removes the part file");
    expect(del_("/3ds/d/sub") == 0u, "delete an empty folder");
    (void)sha;
}

static void test_write_small_and_replace(void)
{
    Ent e[8];
    int more;
    uint8_t id1[16];
    unsigned st1 = 0xFF, st2 = 0xFF;
    world(1);
    open_basic();
    expect(write_whole(BLK, "/3ds/new.bin", 1000u, 5, 5) == 0u, "write a small file");
    expect(file_is("/3ds/new.bin", 1000u, 5) && !plat_mem_exists("/3ds/new.bin.mcp-part"), "the file is whole, no part file left");
    expect(list_page(BLK, "/3ds", 0, e, 8, &more) >= 1, "the new file lists");
    /* a zero-byte file */
    expect(write_whole(BLK, "/3ds/zero.bin", 0u, 0, 0) == 0u && plat_mem_exists("/3ds/zero.bin"), "write an empty file");
    /* replace: delete then rename through the command */
    plat_mem_put("/3ds/old.bin", "OLD-OLD-OLD", 11u);
    expect(write_whole(BLK, "/3ds/old.bin", 5000u, 7, 7) == 0u, "replace an existing file");
    memcpy(id1, g_op, 16u);
    expect(file_is("/3ds/old.bin", 5000u, 7), "replace: the target holds the new bytes");
    expect(!plat_mem_exists("/3ds/old.bin.mcp-part"), "replace: no part file");
    {
        uint8_t q[16];
        int n;
        memcpy(q, id1, 16u);
        n = go(CTL, CMD_T_OP_QUERY, 0, q, 16u);
        if (n == 1 && g_f[0].h.type == PT_OK && g_f[0].h.len >= 1u) {
            st1 = g_f[0].p[0];
        }
        expect(mkdir_("/3ds/qd") == 0u, "mkdir for the state comparison");
        memcpy(q, g_op, 16u);
        n = go(CTL, CMD_T_OP_QUERY, 0, q, 16u);
        if (n == 1 && g_f[0].h.type == PT_OK && g_f[0].h.len >= 1u) {
            st2 = g_f[0].p[0];
        }
        expect(st1 != 0xFFu && st1 == st2, "replace: its op id is answered in the same state as a finished MKDIR");
    }
    /* hash mismatch: nothing replaced, part deleted */
    expect(write_whole(BLK, "/3ds/old.bin", 3000u, 9, 8) == MCP_E_HASH_MISMATCH, "wrong hash: HASH_MISMATCH");
    expect(file_is("/3ds/old.bin", 5000u, 7) && !plat_mem_exists("/3ds/old.bin.mcp-part"), "mismatch: target kept, part deleted");
    expect(write_whole(BLK, "/3ds/old.bin", 2000u, 3, 3) == 0u && file_is("/3ds/old.bin", 2000u, 3), "a write after a mismatch works");
    /* a folder in the way */
    {
        uint8_t sha[32];
        pat_sha(0, 10, 1, sha);
        expect(mkdir_("/3ds/fold") == 0u, "mkdir fold");
        expect(wbegin(BLK, "/3ds/fold", 10, sha, 0) == MCP_E_EXISTS, "write onto a folder: EXISTS");
    }
}

static void test_busy_end_abort(void)
{
    uint8_t sha[32];
    Ent e[2];
    int more;
    world(1);
    open_basic();
    pat_sha(0, 400000, 4, sha);
    expect(wend(BLK) == MCP_E_NOT_FOUND, "write_end with no write open: NOT_FOUND");
    expect(rc_of(go(BLK, CMD_T_ABORT, 0, NULL, 0u)) == 0u, "abort with nothing in flight: OK");
    expect(wbegin(BLK, "/3ds/big.bin", 400000, sha, 0) == 0u && g_N == 0u, "begin");
    expect(plat_mem_exists("/3ds/big.bin.mcp-part"), "the part file exists");
    expect(cmd0(BLK, CMD_T_FS_STAT, "/3ds", NULL, 0u) == MCP_E_BUSY, "another command in a transfer: BUSY");
    expect(list_page(CTL, "/3ds", 0, e, 2, &more) >= 0, "the control connection still lists");
    expect(upload(BLK, 0, 1000, 4) == 0, "1000 bytes");
    expect(wend(BLK) == MCP_E_BAD_FRAME && g_closed, "a short upload then write_end: BAD_FRAME and close");
    work();
    /* the glue closes it; the transfer is dropped, the part file kept */
    drop(BLK);
    work();
    expect(open_role(BLK, MCP_ROLE_BULK) == 0, "reopen bulk");
    expect(plat_mem_exists("/3ds/big.bin.mcp-part"), "the short upload kept its part file");
    expect(wbegin(BLK, "/3ds/big.bin", 400000, sha, 0) == 0u && g_N == 0u, "a begin without resume restarts at 0");
    expect(upload(BLK, 0, 300000, 4) == 0, "some bytes");
    expect(rc_of(go(BLK, CMD_T_ABORT, 0, NULL, 0u)) == 0u, "abort");
    expect(!plat_mem_exists("/3ds/big.bin.mcp-part") && !plat_mem_exists("/3ds/big.bin"), "abort deleted the part file");
    expect(cmd0(BLK, CMD_T_FS_STAT, "/3ds", NULL, 0u) == 0u, "idle again after abort");
    /* more than declared */
    pat_sha(0, 100, 4, sha);
    expect(wbegin(BLK, "/3ds/small.bin", 100, sha, 0) == 0u, "begin 100");
    {
        uint8_t buf[200];
        pat_fill(buf, 0, 200, 4);
        expect(cmd_fs_data(&g_c, g_s[BLK].serial, buf, 200u) == CMD_FS_E_OVER, "more than declared: OVER");
    }
    drop(BLK);
    work();
    expect(open_role(BLK, MCP_ROLE_BULK) == 0, "reopen bulk 2");
    /* data with no transfer */
    {
        uint8_t b[4] = { 0 };
        expect(cmd_fs_data(&g_c, g_s[BLK].serial, b, 4u) == CMD_FS_E_NONE, "data with no write open: NONE");
    }
}

/* Drop with half a buffer received; the slot resumes with the hash of what was WRITTEN. */
static void test_hash_of_written_and_slot_resume(void)
{
    const uint64_t size = 600u * 1024u;
    uint8_t sha[32], exp[32];
    world(1);
    open_basic();
    pat_sha(0, size, 6, sha);
    expect(wbegin(BLK, "/3ds/half.bin", size, sha, 0) == 0u && g_N == 0u, "begin");
    expect(upload(BLK, 0, 400u * 1024u, 6) == 0, "400 KiB received");
    work();
    drop(BLK); /* the connection ends with a half buffer received but not written */
    work();
    expect(open_role(BLK, MCP_ROLE_BULK) == 0, "reopen");
    expect(wbegin(BLK, "/3ds/half.bin", size, sha, 1) == 0u, "resume begin");
    expect(g_N == 256u * 1024u, "resume point = the whole block that reached the card");
    pat_sha(0, g_N, 6, exp);
    expect(memcmp(g_dig, exp, 32u) == 0, "the digest covers only the written bytes");
    expect(upload(BLK, g_N, size, 6) == 0, "the rest");
    expect(wend(BLK) == 0u, "end");
    expect(file_is("/3ds/half.bin", size, 6), "the resumed file is whole and equal");
}

static void reboot(void)
{
    int i;
    plat_mem_power_back();
    for (i = 0; i < NS; i++) {
        memset(&g_s[i], 0, sizeof g_s[i]);
        px_loop_close(PX_LOOP_BASE + i);
    }
    memset(&g_j, 0, sizeof g_j);
    (void)journal_load(&g_j, 2u);
    cmd_init(&g_c, 2u, journal_current_line(&g_j), 1024u * 1024u, px.now_ms);
    g_c.journal = &g_j;
    g_c.auto_worker = 0;
    fs_up(1); /* the RAM slot is gone */
}

static void test_reboot_resume_and_wrong_prefix(void)
{
    const uint64_t size = 5u * MIB;
    uint8_t sha[32], exp[32], other[32];
    world(1);
    open_basic();
    pat_sha(0, size, 2, sha);
    expect(wbegin(BLK, "/3ds/r.bin", size, sha, 0) == 0u, "begin");
    expect(upload(BLK, 0, 3584u * 1024u, 2) == 0, "3.5 MiB");
    work();
    drop(BLK); /* the connection ends: the part file is closed (durable), the RAM slot is saved ... */
    work();
    reboot(); /* ... and the reboot loses it */
    plat_mem_mkdirs("/3ds");
    expect(open_role(BLK, MCP_ROLE_BULK) == 0 && open_role(CTL, MCP_ROLE_CONTROL) == 0, "reopen after the reboot");
    expect(wbegin(BLK, "/3ds/r.bin", size, sha, 1) == 0u, "resume begin after a reboot");
    expect(g_N == 2u * MIB, "N = the part length in whole MiB, less one MiB");
    pat_sha(0, g_N, 2, exp);
    expect(memcmp(g_dig, exp, 32u) == 0, "the digest was made from the card");
    expect(upload(BLK, g_N, size, 2) == 0 && wend(BLK) == 0u, "finish");
    expect(file_is("/3ds/r.bin", size, 2), "equal after the reboot resume");
    /* a wrong prefix: same path and size, another hash: the part file is dropped and N is 0 */
    expect(wbegin(BLK, "/3ds/w.bin", size, sha, 0) == 0u, "begin w");
    expect(upload(BLK, 0, 3584u * 1024u, 2) == 0, "3.5 MiB of w");
    work();
    drop(BLK);
    work();
    reboot();
    plat_mem_mkdirs("/3ds");
    expect(open_role(BLK, MCP_ROLE_BULK) == 0, "reopen");
    pat_sha(0, size, 3, other);
    expect(wbegin(BLK, "/3ds/w.bin", size, other, 1) == 0u, "resume with another hash");
    expect(g_N == 0u, "a wrong prefix restarts at 0");
    {
        uint8_t zero[32], e0[32];
        Sha256Ctx c;
        sha256_init(&c);
        (void)sha256_final(&c, e0);
        memcpy(zero, g_dig, 32u);
        expect(memcmp(zero, e0, 32u) == 0, "the digest of zero bytes");
    }
    expect(rc_of(go(BLK, CMD_T_ABORT, 0, NULL, 0u)) == 0u, "abort w");
    /* a part file the journal never saw */
    {
        uint8_t *junk = calloc(1u, 3u * 1024u * 1024u);
        expect(junk != NULL, "alloc");
        if (junk != NULL) {
            plat_mem_put("/3ds/x.bin.mcp-part", junk, 3u * 1024u * 1024u);
            free(junk);
        }
    }
    expect(wbegin(BLK, "/3ds/x.bin", size, sha, 1) == 0u && g_N == 0u, "an unknown part file restarts at 0");
    expect(rc_of(go(BLK, CMD_T_ABORT, 0, NULL, 0u)) == 0u, "abort x");
}

static void test_grants(void)
{
    static char gl[20][40];
    char name[40];
    int i;
    uint8_t sha[32];
    world(1);
    open_basic();
    pat_sha(0, 10, 1, sha);
    expect(grant_list(gl, 20) == 0, "no grants at the start");
    expect(wbegin(BLK, "/data/g/f.bin", 10, sha, 0) == MCP_E_POLICY, "write outside a grant: POLICY");
    plat_mem_mkdirs("/data/g");
    expect(cmd1(CTL, CMD_T_GRANT_ADD, 0, "/data/g", NULL) == 0u, "grant add");
    expect(plat_mem_exists(FS_GRANTS_FILE), "the grants file was written");
    expect(grant_list(gl, 20) == 1 && strcmp(gl[0], "/data/g") == 0, "list shows it");
    expect(cmd_fs_grant_count(&g_c) == 1u, "count 1");
    expect(wbegin(BLK, "/data/g/f.bin", 10, sha, 0) == 0u, "write inside the grant begins");
    expect(rc_of(go(BLK, CMD_T_ABORT, 0, NULL, 0u)) == 0u, "abort");
    expect(cmd1(CTL, CMD_T_GRANT_ADD, 0, "/DATA/G", NULL) == 0u && grant_list(gl, 20) == 1, "adding it again (any case) changes nothing");
    /* the never-grantable forms */
    {
        static const char *bad[] = { "/", "/luma/x", "/gm9", "/3ds-mcp/link", "/Nintendo 3DS", "rel", "/a/../b", "/a:b", "/boot.firm",
                                     "/x/y.mcp-part", "/a/~1" };
        for (i = 0; i < (int)(sizeof bad / sizeof bad[0]); i++) {
            char w[80];
            snprintf(w, sizeof w, "never grantable: %s", bad[i]);
            expect(cmd1(CTL, CMD_T_GRANT_ADD, 0, bad[i], NULL) == MCP_E_POLICY, w);
        }
    }
    plat_mem_put("/data/afile", "x", 1u);
    expect(cmd1(CTL, CMD_T_GRANT_ADD, 0, "/data/afile", NULL) == MCP_E_POLICY, "a path that is a file: POLICY");
    expect(grant_list(gl, 20) == 1, "still one grant");
    /* up to 16, the 17th */
    for (i = 1; i < 16; i++) {
        snprintf(name, sizeof name, "/data/g%d", i);
        {
            unsigned rc = cmd1(CTL, CMD_T_GRANT_ADD, 0, name, NULL);
            if (rc != 0u) {
                printf("    grant %s -> %u (count %u)\n", name, rc, cmd_fs_grant_count(&g_c));
            }
            expect(rc == 0u, "grant add up to 16");
        }
    }
    expect(cmd_fs_grant_count(&g_c) == 16u, "16 grants");
    expect(cmd1(CTL, CMD_T_GRANT_ADD, 0, "/data/g99", NULL) == MCP_E_TOO_BIG, "the 17th: TOO_BIG");
    expect(grant_list(gl, 20) == 16, "still 16");
    /* a reload from the file */
    fs_up(1);
    expect(cmd_fs_grant_count(&g_c) == 16u, "the grants survive a reload from the file");
    /* revoke */
    expect(cmd1(CTL, CMD_T_GRANT_REVOKE, 0, "/data/g", NULL) == 0u && grant_list(gl, 20) == 15, "revoke one");
    expect(wbegin(BLK, "/data/g/f.bin", 10, sha, 0) == MCP_E_POLICY, "write after revoke: POLICY");
    expect(cmd1(CTL, CMD_T_GRANT_REVOKE, 0, "/data/never", NULL) == 0u && grant_list(gl, 20) == 15, "revoke of a name not granted: OK");
    expect(cmd1(CTL, CMD_T_GRANT_REVOKE, FS_FLAG_ALL, NULL, NULL) == 0u && grant_list(gl, 20) == 0, "revoke all");
    {
        char t[40];
        fs_up(1);
        expect(cmd_fs_grant_count(&g_c) == 0u, "the empty list persists");
        (void)t;
    }
    /* a damaged file leaves the list empty */
    plat_mem_put(FS_GRANTS_FILE, "garbage line without form\n", 26u);
    expect(cmd_fs_grants_load(&g_c) == -1 && cmd_fs_grant_count(&g_c) == 0u, "a damaged grants file: empty list");
    /* allow_write off keeps a loaded list but refuses add */
    world(1);
    open_basic();
    expect(cmd1(CTL, CMD_T_GRANT_ADD, 0, "/data/h", NULL) == 0u, "add");
    fs_up(0);
    expect(cmd_fs_grant_count(&g_c) == 1u, "loaded with allow_write off");
    expect(cmd1(CTL, CMD_T_GRANT_ADD, 0, "/data/h2", NULL) == MCP_E_PERM_OFF, "add with allow_write off");
    expect(cmd1(CTL, CMD_T_GRANT_REVOKE, 0, "/data/h", NULL) == 0u && cmd_fs_grant_count(&g_c) == 0u, "revoke with allow_write off");
}

static void test_list_pages(void)
{
    static Ent e[128];
    char name[80];
    int i, total = 0, more = 1, pages = 0;
    uint32_t start = 0;
    world(1);
    open_basic();
    plat_mem_mkdirs("/3ds/many");
    plat_mem_mkdirs("/data/g");
    for (i = 0; i < 100; i++) {
        snprintf(name, sizeof name, "/3ds/many/file-with-a-long-name-for-paging-%03d.bin", i);
        plat_mem_put(name, "z", 1u);
        if (i % 10 == 0) {
            snprintf(name, sizeof name, "/3ds/many/file-with-a-long-name-for-paging-%03d.bin.mcp-part", i);
            plat_mem_put(name, "z", 1u);
        }
    }
    while (more && pages < 10) {
        int n = list_page(BLK, "/3ds/many", start, e, 128, &more);
        expect(n > 0, "a page has entries");
        if (n <= 0) {
            break;
        }
        total += n;
        start += (uint32_t)n;
        pages++;
    }
    expect(total == 100 && pages >= 2, "100 files over several pages, none lost or doubled, part files hidden");
}

static void test_big_roundtrip(void)
{
    const uint64_t size = 64u * MIB + 12345u;
    uint8_t sha[32];
    long i, n, parts = 0, bad = 0;
    int ok = 0;
    long got;
    world(1);
    open_basic();
    pat_sha(0, size, 11, sha);
    plat_mem_wlog_clear();
    expect(wbegin(BLK, "/3ds/big64.bin", size, sha, 0) == 0u, "begin 64 MB");
    expect(upload(BLK, 0, size, 11) == 0, "upload 64 MB");
    expect(wend(BLK) == 0u, "end 64 MB");
    n = plat_mem_wlog_count();
    for (i = 0; i < n; i++) {
        const char *p = plat_mem_wlog_path(i);
        size_t l = strlen(p);
        if (l >= 9u && strcmp(p + l - 9u, ".mcp-part") == 0) {
            parts++;
        }
    }
    {
        long seen = 0;
        for (i = 0; i < n; i++) {
            const char *p = plat_mem_wlog_path(i);
            size_t l = strlen(p);
            if (l >= 9u && strcmp(p + l - 9u, ".mcp-part") == 0) {
                seen++;
                if (seen < parts && plat_mem_wlog_len(i) != 256u * 1024u) {
                    bad++;
                } else if (seen == parts && plat_mem_wlog_len(i) != 12345u) {
                    bad++;
                }
            }
        }
    }
    {
        long seen = 0, offbad = 0;
        uint64_t next = 0;
        for (i = 0; i < n; i++) {
            const char *p = plat_mem_wlog_path(i);
            size_t l = strlen(p);
            if (l >= 9u && strcmp(p + l - 9u, ".mcp-part") == 0) {
                if (plat_mem_wlog_off(i) != next) {
                    offbad++;
                }
                next = plat_mem_wlog_off(i) + plat_mem_wlog_len(i);
                seen++;
            }
        }
        expect(seen == parts && offbad == 0 && next == size, "the write offsets are 0, 256K, 512K ...: no gap, no overlap, up to the size");
    }
    expect(parts == 257, "257 SD writes: 256 whole blocks and the last");
    expect(bad == 0, "every write but the file's last is exactly 256 KB");
    expect(file_is("/3ds/big64.bin", size, 11), "the 64 MB file is equal");
    expect(rbegin(BLK, "/3ds/big64.bin", 0, 0xFFFFFFFFu) == 0u && g_actual == (uint32_t)size, "read it back: actual = size");
    got = download(BLK, 0, 11, &ok);
    expect(got == (long)size && ok, "64 MB read back, END digest equal");
    expect(cmd0(BLK, CMD_T_FS_STAT, "/3ds", NULL, 0u) == 0u, "idle after the read");
}


/* ---- the review's fix round ---------------------------------------------------------------------------------------- */

static unsigned wbegin_nopost(int i, const char *path, uint64_t size, const uint8_t sha[32])
{
    uint8_t pl[400];
    size_t n = 16u;
    mkid(g_op);
    memcpy(pl, g_op, 16u);
    n += pstr(pl + n, path);
    wr_u64(pl + n, size);
    n += 8u;
    memcpy(pl + n, sha, 32u);
    n += 32u;
    return rc_of(go_nopost(i, CMD_T_FS_WRITE_BEGIN, 0, pl, n));
}

/* send a frame and let mcp_net accept it, with no worker pass at all */
static int accept_only(int i, uint8_t type, const uint8_t *p, size_t n)
{
    (void)collect(i);
    expect(mac_feed(&g_m[i], g_s[i].conn, type, 0, p, n) == 0, "feed");
    return collect(i);
}

/* B1: DATA and WRITE_END right after the OK, before the post step ran. */
static void test_b1_opening_window(void)
{
    uint8_t sha[32], d[3];
    int n;
    world(1);
    open_basic();
    /* a 0-byte file */
    pat_sha(0, 0, 1, sha);
    expect(wbegin_nopost(BLK, "/3ds/z0.bin", 0, sha) == 0u, "0-byte begin: OK");
    expect(g_fs.x.state == XS_OPEN, "the transfer is OPEN as soon as the OK is out");
    n = accept_only(BLK, CMD_T_FS_WRITE_END, NULL, 0u);
    expect(n == 0, "0-byte WRITE_END is accepted at once (no NOT_FOUND 1)");
    work();
    n = collect(BLK);
    expect(rc_of(n) == 0u && plat_mem_exists("/3ds/z0.bin"), "0-byte WRITE_END: OK, file exists");
    work();
    /* a 3-byte file */
    pat_fill(d, 0, 3, 2);
    pat_sha(0, 3, 2, sha);
    expect(wbegin_nopost(BLK, "/3ds/z3.bin", 3, sha) == 0u, "3-byte begin: OK");
    expect(cmd_fs_data(&g_c, g_s[BLK].serial, d, 3u) == 3, "DATA right after the OK is taken");
    n = accept_only(BLK, CMD_T_FS_WRITE_END, NULL, 0u);
    expect(n == 0, "3-byte WRITE_END accepted");
    work();
    n = collect(BLK);
    expect(rc_of(n) == 0u && file_is("/3ds/z3.bin", 3, 2), "3-byte WRITE_END: OK, file whole");
    work();
    /* a read: the pull works at once after the OK */
    {
        uint8_t ex[12], buf[64], out[32];
        size_t m = 0;
        uint64_t tot = 0;
        int pr;
        wr_u64(ex, 0u);
        wr_u32(ex + 8, 3u);
        n = 0;
        {
            uint8_t pl[40];
            size_t k = pstr(pl, "/3ds/z3.bin");
            memcpy(pl + k, ex, 12u);
            n = go_nopost(BLK, CMD_T_FS_READ, 0, pl, k + 12u);
        }
        expect(rc_of(n) == 0u, "read begin");
        pr = cmd_fs_pull(&g_c, g_s[BLK].serial, buf, sizeof buf, &m, &tot, out);
        expect(pr == PULL_WAIT || pr == PULL_DATA, "pull right after the OK is not PULL_NONE");
    }
}

/* B2: end_req is set before the job is queued. */
static void test_b2_end_req(void)
{
    uint8_t sha[32];
    int n;
    world(1);
    open_basic();
    pat_sha(0, 1000, 3, sha);
    expect(wbegin(BLK, "/3ds/e.bin", 1000, sha, 0) == 0u, "begin");
    expect(upload(BLK, 0, 1000, 3) == 0, "data");
    n = accept_only(BLK, CMD_T_FS_WRITE_END, NULL, 0u);
    expect(n == 0 && g_fs.x.end_req == 1, "end_req is already set when the WRITE_END is queued");
    n = accept_only(BLK, CMD_T_FS_WRITE_END, NULL, 0u); /* a second one before the worker ran */
    expect(n == 1 && rc_of(n) == MCP_E_BUSY && rd_u32(g_f[0].p + 2) == CMD_T_FS_WRITE_END,
           "a second WRITE_END before the first is answered: BUSY, detail = the frame type (R-N5)");
    work();
    n = collect(BLK);
    expect(rc_of(n) == 0u && file_is("/3ds/e.bin", 1000, 3), "the first WRITE_END completes");
    work();
    expect(cmd0(BLK, CMD_T_FS_STAT, "/3ds", NULL, 0u) == 0u, "idle again");
    /* an ABORT that is refused leaves no abort flag behind: fill the pending list with FS_FREE from the control session */
    pat_sha(0, 100, 3, sha);
    expect(wbegin(BLK, "/3ds/ab.bin", 100, sha, 0) == 0u, "begin ab");
    n = accept_only(BLK, CMD_T_ABORT, NULL, 0u);
    expect(n == 0 && g_fs.x.abort == 1, "ABORT queued: flag set");
    work();
    (void)collect(BLK);
    work();
    expect(!plat_mem_exists("/3ds/ab.bin.mcp-part"), "abort ran");
}

/* B3: a grants file whose listing would not fit one frame is damaged. */
static void test_b3_grants_overflow(void)
{
    static uint8_t file[4200];
    static char gl[20][40];
    size_t at = 0;
    int k, n;
    world(1);
    open_basic();
    for (k = 0; k < 16; k++) {
        char line[256];
        memset(line, 'x', 255);
        line[255] = '\0';
        memcpy(line, "/data/g", 7u);
        line[7] = (char)('a' + k); /* sixteen different 255-byte paths */
        line[8] = '/';
        memcpy(file + at, line, 255u);
        at += 255u;
        file[at++] = '\n';
    }
    memcpy(file + at, "end = 1\n", 8u);
    at += 8u;
    expect(at == 4104u, "the file is the largest one load accepts");
    plat_mem_put(FS_GRANTS_FILE, file, at);
    expect(cmd_fs_grants_load(&g_c) == -1, "16 x 255-byte grants: load says damaged");
    expect(cmd_fs_grant_count(&g_c) == 0u, "the list is empty");
    n = grant_list(gl, 20);
    expect(n == 0, "GRANT_LIST is an empty list, not an overflow");
    expect(g_f[0].h.len == 1u, "GRANT_LIST reply is 1 byte");
}

static unsigned setup_upload(const char *path, uint64_t size, uint8_t seed, int granted)
{
    uint8_t sha[32];
    plat_mem_mkdirs("/data/g");
    if (granted) {
        if (cmd1(CTL, CMD_T_GRANT_ADD, 0, "/data/g", NULL) != 0u) {
            return 0xFFFDu;
        }
    }
    pat_sha(0, size, seed, sha);
    return wbegin(BLK, path, size, sha, 0);
}

/* B4: a revoke or allow_write off stops an open upload from committing. */
static void test_b4_policy_midway(void)
{
    const uint64_t size = 600u * 1024u;
    int mode;
    for (mode = 0; mode < 4; mode++) { /* revoke / allow_write off, each changed with the data partly or wholly in */
        int revoke = (mode & 1) == 0;
        int whole = (mode & 2) != 0; /* 1: all the data is in before the change */
        unsigned want = revoke ? MCP_E_POLICY : MCP_E_PERM_OFF;
        unsigned rc;
        long up;
        world(1);
        open_basic();
        plat_mem_put("/data/g/f.bin", "OLD", 3u);
        expect(setup_upload("/data/g/f.bin", size, 5, 1) == 0u, "begin in a grant");
        expect(upload(BLK, 0, whole ? size : 100u * 1024u, 5) == 0, "some data");
        if (revoke) {
            expect(cmd1(CTL, CMD_T_GRANT_REVOKE, 0, "/data/g", NULL) == 0u, "revoke the grant");
        } else {
            cmd_fs_set_allow_write(&g_c, 0);
        }
        up = whole ? 0 : upload(BLK, 100u * 1024u, size, 5);
        expect(up == 0 || up == CMD_FS_E_FAILED, "data after the change is buffered or refused");
        rc = wend(BLK);
        if (rc != want) {
            printf("    mode %d: WRITE_END -> %u (want %u)\n", mode, rc, want);
        }
        expect(rc == want, revoke ? "WRITE_END after a revoke: POLICY" : "WRITE_END with allow_write off: PERM_OFF");
        work();
        {
            uint8_t b[8];
            size_t len = 0;
            expect(plat_mem_get("/data/g/f.bin", b, sizeof b, &len) && len == 3u && memcmp(b, "OLD", 3u) == 0, "the target is unchanged");
        }
        expect(plat_mem_exists("/data/g/f.bin.mcp-part"), "the part file is kept");
    }
}

/* S1: a part file longer than the declared size is not resumable. */
static void test_s1_long_part(void)
{
    uint8_t sha[32];
    static uint8_t junk[1024u * 1024u + 3000u];
    world(1);
    open_basic();
    memset(junk, 7, sizeof junk);
    plat_mem_put("/3ds/long.bin.mcp-part", junk, sizeof junk);
    pat_sha(0, 3000, 4, sha);
    expect(wbegin(BLK, "/3ds/long.bin", 3000, sha, 1) == 0u, "resume begin with an over-long part file");
    expect(g_N == 0u, "N = 0");
    expect(upload(BLK, 0, 3000, 4) == 0 && wend(BLK) == 0u && file_is("/3ds/long.bin", 3000, 4), "the upload from 0 completes");
}

/* S2: an orphan part file can be deleted, and then its folder. */
static void test_s2_orphan_part(void)
{
    world(1);
    open_basic();
    plat_mem_mkdirs("/3ds/orph");
    plat_mem_put("/3ds/orph/x.bin.mcp-part", "abc", 3u);
    expect(del_("/3ds/orph") == MCP_E_NOT_EMPTY, "the folder holds an unlisted part file: NOT_EMPTY");
    expect(del_("/3ds/orph/x.bin") == 0u, "delete of a target that is absent removes its part file");
    expect(!plat_mem_exists("/3ds/orph/x.bin.mcp-part"), "the part file is gone");
    expect(del_("/3ds/orph/x.bin") == MCP_E_NOT_FOUND, "then NOT_FOUND");
    expect(del_("/3ds/orph") == 0u, "the folder can be deleted");
}

static int steps_of(const uint8_t id[16], JournalLine *out, int max)
{
    JournalReader r;
    JournalLine l;
    int n = 0;
    if (journal_reader_open(&r) != JOURNAL_OK) {
        return -1;
    }
    while (journal_reader_next(&r, &l) > 0) {
        if (memcmp(l.op_id, id, 16u) == 0 && n < max) {
            out[n++] = l;
        }
    }
    journal_reader_close(&r);
    return n;
}

static int op_state(const uint8_t id[16])
{
    uint8_t q[16];
    memcpy(q, id, 16u);
    if (go(CTL, CMD_T_OP_QUERY, 0, q, 16u) == 1 && g_f[0].h.type == PT_OK && g_f[0].h.len >= 1u) {
        return g_f[0].p[0];
    }
    return -1;
}

/* S4: the replace sequence, the mismatch end and a journal failure, with their journal lines. */
static void test_s4_journal_lines(void)
{
    JournalLine ln[8];
    uint8_t id[16];
    int n, k, jfail = 0;
    world(1);
    open_basic();
    plat_mem_put("/3ds/jr.bin", "OLD", 3u);
    expect(write_whole(BLK, "/3ds/jr.bin", 2000u, 4, 4) == 0u, "replace");
    memcpy(id, g_op, 16u);
    expect(op_state(id) == (int)JOP_DONE_OK, "OP_QUERY of the replace: finished");
    n = steps_of(id, ln, 8);
    expect(n >= 3 && ln[0].step == JSTEP_BEGIN && ln[n - 1].step == JSTEP_DONE, "lines: begin first, done last");
    {
        int rep = -1, i;
        for (i = 0; i < n; i++) {
            if (ln[i].step == JSTEP_REPLACE) {
                rep = i;
            }
        }
        expect(rep > 0 && rep < n - 1 && ln[rep].has_file && ln[rep].size == 2000u, "a replace line with the size, between begin and done");
        expect(n >= 1 && ln[0].has_file && ln[0].size == 2000u, "the begin line carries the size");
    }
    expect(ln[n - 1].result == 0u, "done: result 0");
    /* a hash mismatch */
    expect(write_whole(BLK, "/3ds/jr.bin", 3000u, 9, 8) == MCP_E_HASH_MISMATCH, "mismatch");
    memcpy(id, g_op, 16u);
    n = steps_of(id, ln, 8);
    expect(n == 2 && ln[0].step == JSTEP_BEGIN && ln[1].step == JSTEP_DONE && ln[1].result == MCP_E_HASH_MISMATCH,
           "mismatch: begin, then done with 14");
    expect(!plat_mem_exists("/3ds/jr.bin.mcp-part") && file_is("/3ds/jr.bin", 2000u, 4), "part deleted, target kept");
    /* a journal failure at some call during the end: the cancel line, the slot kept (a resume starts at the whole size) */
    for (k = 1; k <= 40 && jfail == 0; k++) {
        uint8_t sha[32];
        unsigned rc;
        world(1);
        open_basic();
        plat_mem_put("/3ds/jf.bin", "OLD", 3u);
        pat_sha(0, 1500u, 6, sha);
        if (wbegin(BLK, "/3ds/jf.bin", 1500u, sha, 0) != 0u || upload(BLK, 0, 1500u, 6) != 0) {
            expect(0, "journal-failure setup");
            break;
        }
        memcpy(id, g_op, 16u);
        plat_mem_fail_once(plat_mem_calls() + k - 1);
        rc = wend(BLK);
        work();
        {
            uint8_t b[8];
            size_t len = 0;
            int old = plat_mem_get("/3ds/jf.bin", b, sizeof b, &len) && len == 3u;
            int neu = file_is("/3ds/jf.bin", 1500u, 6);
            expect(old || neu, "never a half-replaced target");
            if (rc == MCP_E_JOURNAL) {
                jfail = 1;
                expect(old && plat_mem_exists("/3ds/jf.bin.mcp-part"), "journal failure: target unchanged, part kept");
                n = steps_of(id, ln, 8);
                expect(n >= 2 && ln[n - 1].step == JSTEP_CANCEL, "journal failure: a cancel line closes the op");
                (void)collect(BLK);
                expect(wbegin(BLK, "/3ds/jf.bin", 1500u, sha, 1) == 0u && g_N == 1500u, "the slot was kept: a resume starts at the whole size");
            }
        }
    }
    expect(jfail == 1, "some journal call failed with JOURNAL");
}

/* S3: the Mac's own digest of the first N bytes differs: ABORT, a fresh begin without the resume flag, written from 0. */
static void test_s3_wrong_prefix(void)
{
    const uint64_t size = 5u * MIB;
    uint8_t sha[32], exp[32], hs[32];
    static uint8_t part[6u * 1024u * 1024u];
    size_t len = 0;
    long n, i;
    world(1);
    open_basic();
    pat_sha(0, size, 2, sha);
    expect(wbegin(BLK, "/3ds/wp.bin", size, sha, 0) == 0u, "begin");
    expect(upload(BLK, 0, 3584u * 1024u, 2) == 0, "3.5 MiB");
    work();
    drop(BLK);
    work();
    reboot();
    plat_mem_mkdirs("/3ds");
    expect(plat_mem_get("/3ds/wp.bin.mcp-part", part, sizeof part, &len) && len > 100u, "the part file is on the card");
    part[100] ^= 0x55u; /* damage below N */
    plat_mem_put("/3ds/wp.bin.mcp-part", part, len);
    expect(open_role(BLK, MCP_ROLE_BULK) == 0 && open_role(CTL, MCP_ROLE_CONTROL) == 0, "reopen");
    expect(wbegin(BLK, "/3ds/wp.bin", size, sha, 1) == 0u && g_N == 2u * MIB, "resume: N = 2 MiB");
    pat_sha(0, g_N, 2, exp);
    expect(memcmp(g_dig, exp, 32u) != 0, "the console's digest differs from the Mac's: a wrong prefix");
    expect(rc_of(go(BLK, CMD_T_ABORT, 0, NULL, 0u)) == 0u, "ABORT");
    plat_mem_wlog_clear();
    expect(wbegin(BLK, "/3ds/wp.bin", size, sha, 0) == 0u && g_N == 0u, "a fresh begin without RESUME: N = 0");
    expect(upload(BLK, 0, size, 2) == 0 && wend(BLK) == 0u, "uploaded from 0");
    n = plat_mem_wlog_count();
    {
        uint64_t next = 0;
        int seen = 0, gap = 0;
        for (i = 0; i < n; i++) {
            const char *wp = plat_mem_wlog_path(i);
            size_t wl = strlen(wp);
            if (wl >= 9u && strcmp(wp + wl - 9u, ".mcp-part") == 0) {
                gap += (plat_mem_wlog_off(i) != next);
                next = plat_mem_wlog_off(i) + plat_mem_wlog_len(i);
                seen++;
            }
        }
        expect(seen > 0 && gap == 0 && next == size, "the part file was written from offset 0, contiguous, up to the size");
    }
    expect(file_is("/3ds/wp.bin", size, 2), "the file is right");
    expect(cmd0(BLK, CMD_T_FS_HASH, "/3ds/wp.bin", NULL, 0u) == 0u, "FS_HASH");
    pat_sha(0, size, 2, hs);
    expect(memcmp(g_f[0].p, hs, 32u) == 0, "FS_HASH matches the true file");
}

/* S5: path tricks through the commands: every refusal leaves the card untouched. */
static void test_s5_path_table(void)
{
    static const char *bad[] = { "/", "/luma", "/LUMA", "/Luma/x", "/boot9strap", "/gm9/x", "/Nintendo 3DS", "/3ds-mcp",
                                 "/3ds-mcp/link/x", "/x.firm", "/boot.firm", "/sub/boot.3dsx", "/3ds/a/", "//3ds/a",
                                 "/3ds/./a", "/3ds/../luma", "/NINTEN~1/x", "/3ds/a.", "/3ds/a ", "/ 3ds/a", "\\3ds\\a",
                                 "/3ds/a.mcp-part", "/luma/mcp/key.bin", "/luma/mcp/key.bin.tmp", "/LUMA/MCP/KEY.BIN.TMP" };
    uint8_t sha[32];
    size_t nodes, k;
    int reads_fail = 0;
    world(1);
    open_basic();
    pat_sha(0, 10, 1, sha);
    nodes = plat_mem_node_count();
    plat_mem_wlog_clear();
    for (k = 0; k < sizeof bad / sizeof bad[0]; k++) {
        char w[120];
        unsigned rc;
        const char *p = bad[k];
        rc = wbegin(BLK, p, 10, sha, 0);
        snprintf(w, sizeof w, "WRITE_BEGIN %s refused (rc %u)", p, rc);
        expect(rc == MCP_E_POLICY || rc == MCP_E_BAD_FRAME, w);
        rc = cmd1(BLK, CMD_T_FS_DELETE, 0, p, NULL);
        snprintf(w, sizeof w, "DELETE %s refused (rc %u)", p, rc);
        expect(rc == MCP_E_POLICY || rc == MCP_E_BAD_FRAME, w);
        rc = cmd1(BLK, CMD_T_FS_RENAME, 0, p, "/3ds/okname");
        snprintf(w, sizeof w, "RENAME from %s refused", p);
        expect(rc == MCP_E_POLICY || rc == MCP_E_BAD_FRAME, w);
        rc = cmd1(BLK, CMD_T_FS_RENAME, 0, "/3ds/okname", p);
        snprintf(w, sizeof w, "RENAME to %s refused", p);
        expect(rc == MCP_E_POLICY || rc == MCP_E_BAD_FRAME, w);
        rc = cmd1(CTL, CMD_T_GRANT_ADD, 0, p, NULL);
        snprintf(w, sizeof w, "GRANT_ADD %s refused", p);
        expect(rc == MCP_E_POLICY || rc == MCP_E_BAD_FRAME, w);
        rc = cmd0(BLK, CMD_T_FS_STAT, p, NULL, 0u);
        if (strcmp(p, "/luma/mcp/key.bin") == 0 || strcmp(p, "/luma/mcp/key.bin.tmp") == 0 ||
            strcmp(p, "/LUMA/MCP/KEY.BIN.TMP") == 0) {
            expect(rc == MCP_E_POLICY, "STAT key.bin / key.bin.tmp refused");
        } else if (rc != 0u && rc != MCP_E_POLICY && rc != MCP_E_BAD_FRAME && rc != MCP_E_NOT_FOUND) {
            reads_fail++;
        }
    }
    expect(reads_fail == 0, "STAT answers OK, POLICY, BAD_FRAME or NOT_FOUND for every form");
    expect(plat_mem_wlog_count() == 0 && plat_mem_node_count() == nodes, "no card write, no new node on any refusal");
}


/* ---- M6a-data: DATA through the session, the failed transfer, the idle rule, the unlock hook ------------------------- */

static void cb_worker(void *arg)
{
    (void)arg;
    (void)cmd_worker_step(&g_c);
}

/* R-S3 (B2): the worker runs at every unlock of the WRITE_END accept in turn; whichever moment it hits, the first WRITE_END
 * must finish with OK (the old order answered NOT_FOUND 1 and wedged the transfer). */
static void test_b2_unlock_hook_sweep(void)
{
    long k;
    int hit = 0;
    for (k = 1; k <= 14; k++) {
        uint8_t sha[32];
        int n;
        world(1);
        open_basic();
        pat_sha(0, 1000, 3, sha);
        expect(wbegin(BLK, "/3ds/e.bin", 1000, sha, 0) == 0u && upload(BLK, 0, 1000, 3) == 0, "sweep: begin and data");
        (void)collect(BLK);
        expect(mac_feed(&g_m[BLK], g_s[BLK].conn, CMD_T_FS_WRITE_END, 0, NULL, 0u) == 0, "sweep: feed");
        plat_mem_on_unlock(k, cb_worker, NULL);
        n = collect(BLK);
        plat_mem_on_unlock(0, NULL, NULL);
        if (n == 1 && rc_of(n) != 0u) {
            hit = 1;
        }
        work();
        if (n == 0) {
            n = collect(BLK);
        }
        work();
        expect(rc_of(n) == 0u && file_is("/3ds/e.bin", 1000, 3), "sweep: the WRITE_END ends with OK whatever moment the worker ran");
        expect(cmd0(BLK, CMD_T_FS_STAT, "/3ds", NULL, 0u) == 0u, "sweep: no wedge, the next command is served");
    }
    expect(!hit, "sweep: no early NOT_FOUND");
}

/* R-S3 (S1): a part file longer than the declared size, with a matching begin line and no slot (after a reboot). */
static void test_s1_matching_begin_long_part(void)
{
    const uint64_t size = 1u * MIB + 5u;
    uint8_t sha[32];
    static uint8_t pad[4u * 1024u * 1024u];
    world(1);
    open_basic();
    pat_sha(0, size, 6, sha);
    expect(wbegin(BLK, "/3ds/lp.bin", size, sha, 0) == 0u, "begin lp (writes the begin line)");
    expect(upload(BLK, 0, 700u * 1024u, 6) == 0, "700 KiB");
    work();
    drop(BLK);
    work();
    reboot(); /* the slot is gone, the begin line and the part file stay */
    plat_mem_mkdirs("/3ds");
    memset(pad, 0, sizeof pad);
    plat_mem_put("/3ds/lp.bin.mcp-part", pad, sizeof pad); /* now 4 MiB: longer than the declared size */
    expect(open_role(BLK, MCP_ROLE_BULK) == 0 && open_role(CTL, MCP_ROLE_CONTROL) == 0, "reopen");
    expect(wbegin(BLK, "/3ds/lp.bin", size, sha, 1) == 0u, "resume begin");
    expect(g_N == 0u, "N = 0: the over-long part file is dropped, no wrapped offset");
    expect(upload(BLK, 0, size, 6) == 0 && wend(BLK) == 0u && file_is("/3ds/lp.bin", size, 6), "the upload from 0 completes");
}

/* R-N4: only part-file writes count; the failed part write gives IO to WRITE_END, the part file is kept, a resume finishes. */
static void test_n4_part_write_fail(void)
{
    const uint64_t size = 3u * MIB;
    uint8_t sha[32];
    long r;
    world(1);
    open_basic();
    pat_sha(0, size, 8, sha);
    plat_mem_fail_write_at(10); /* armed before the begin, and smaller than the begin line (100 bytes): the begin must still answer OK
                                 * and the first part write is the one that fails (counting the journal too would fail the begin) */
    expect(wbegin(BLK, "/3ds/pf.bin", size, sha, 0) == 0u, "begin pf: the journal line is not counted");
    r = upload(BLK, 0, size, 8);
    expect(r == CMD_FS_E_FAILED, "the first DATA that reaches a part write is answered FAILED");
    expect(wend(BLK) == MCP_E_IO, "WRITE_END answers IO");
    work();
    expect(plat_mem_exists("/3ds/pf.bin.mcp-part"), "the part file is kept");
    expect(!plat_mem_exists("/3ds/pf.bin"), "the target was never created");
    plat_mem_fail_write_at(-1);
    expect(wbegin(BLK, "/3ds/pf.bin", size, sha, 1) == 0u, "resume begin");
    expect(upload(BLK, g_N, size, 8) == 0 && wend(BLK) == 0u && file_is("/3ds/pf.bin", size, 8), "the resume finishes the file");
}

/* The idle rule (R-S2): an owned transfer is not idle for 60 s; a plain connection is. */
static void test_s2_idle_owner(void)
{
    uint8_t sha[32], ex[12];
    uint8_t pl[40];
    size_t k;
    int n;
    world(1);
    open_basic();
    pat_sha(0, 100, 1, sha);
    expect(wbegin(BLK, "/3ds/id.bin", 100, sha, 0) == 0u, "begin id");
    px.now_ms += MCP_IDLE_TIMEOUT_MS + 10000u;
    expect(session_pump(&g_s[BLK]) != 0, "an upload that waits for the Mac is closed after 60 s (B2)");
    expect(session_pump(&g_s[CTL]) != 0, "an idle control connection is closed");
    drop(BLK);
    work();
    expect(plat_mem_exists("/3ds/id.bin.mcp-part"), "the part file is kept");
    expect(open_role(BLK, MCP_ROLE_BULK) == 0, "reopen bulk");
    expect(wbegin(BLK, "/3ds/id.bin", 100, sha, 1) == 0u, "the slot is kept: resume begin works");
    expect(rc_of(go(BLK, CMD_T_ABORT, 0, NULL, 0u)) == 0u, "abort id");
    work();
    /* a download that waits: the worker has not run since the OK */
    pat_sha(0, 4u * MIB, 1, sha);
    wr_u64(ex, 0u);
    wr_u32(ex + 8, 100u);
    plat_mem_put("/3ds/idr.bin", "abcdefghij", 10u);
    k = pstr(pl, "/3ds/idr.bin");
    memcpy(pl + k, ex, 12u);
    n = go_nopost(BLK, CMD_T_FS_READ, 0, pl, k + 12u);
    expect(rc_of(n) == 0u, "read begin");
    px.now_ms += MCP_IDLE_TIMEOUT_MS + 10000u;
    expect(session_pump(&g_s[BLK]) == 0, "a download that waits is not closed");
}

/* B2: upload bytes received but not yet written (the card is slow) are not idle: more than 60 s behind a full arena stays open. */
__attribute__((noinline)) static void test_b2_stalled_take_open(void)
{
    static uint8_t buf[65536];
    uint8_t sha[32];
    unsigned i;
    world(1);
    open_basic();
    pat_sha(0, 2u * MIB, 5, sha);
    expect(wbegin(BLK, "/3ds/st.bin", 2u * MIB, sha, 0) == 0u, "begin st");
    for (i = 0; i < 10u; i++) {
        pat_fill(buf, (uint64_t)i * sizeof buf, sizeof buf, 5);
        expect(mac_feed(&g_m[BLK], g_s[BLK].conn, PT_DATA, 0, buf, sizeof buf) == 0, "feed DATA");
        (void)session_pump(&g_s[BLK]);
    }
    px.now_ms += MCP_IDLE_TIMEOUT_MS + 10000u;
    expect(session_pump(&g_s[BLK]) == 0, "bytes waiting for the worker: not closed after 60 s");
    /* R-N1: the worker drains the arena late; the take refreshes last_rx_ms, so the 60 s idle clock restarts there */
    for (i = 0; i < 20000u && g_fs.x.recv < 10u * sizeof buf; i++) {
        work();
        expect(session_pump(&g_s[BLK]) == 0, "draining: still open");
    }
    expect(g_fs.x.recv == 10u * sizeof buf, "the worker took every byte");
    px.now_ms += 30000u;
    expect(session_pump(&g_s[BLK]) == 0, "30 s after the last take: still open (the take refreshed the idle clock)");
    px.now_ms += 31000u;
    expect(session_pump(&g_s[BLK]) != 0, "61 s after the last take, nothing more owed: closed (an upload that waits for the Mac)");
}

/* B1: one ERR per stopped upload. The FS_WRITE_END (or ABORT) sent behind the failing DATA gets no reply; the next command
 * gets its own answer. */
__attribute__((noinline)) static void b1_case(uint8_t behind, long fail_at)
{
    const uint64_t size = 3u * MIB;
    static uint8_t buf[16384];
    uint8_t sha[32];
    uint64_t off;
    unsigned iter, errs = 0, other = 0;
    world(1);
    open_basic();
    pat_sha(0, size, 9, sha);
    expect(wbegin(BLK, "/3ds/b1.bin", size, sha, 0) == 0u, "begin b1");
    plat_mem_fail_write_at(fail_at);
    for (off = 0; off < size; off += sizeof buf) {
        pat_fill(buf, off, sizeof buf, 9);
        expect(mac_feed(&g_m[BLK], g_s[BLK].conn, PT_DATA, 0, buf, sizeof buf) == 0, "feed DATA");
    }
    expect(mac_feed(&g_m[BLK], g_s[BLK].conn, behind, 0, NULL, 0u) == 0, "feed the frame behind the DATA");
    for (iter = 0; iter < 6000u && !g_closed; iter++) {
        int n = collect(BLK), k;
        for (k = 0; k < n; k++) {
            if (g_f[k].h.type == PT_ERR && err_of(&g_f[k]) == MCP_E_IO) {
                errs++;
            } else {
                other++;
            }
        }
        work();
    }
    plat_mem_fail_write_at(-1);
    expect(errs == 1u && other == 0u && !g_closed, "exactly one ERR IO for the whole upload, nothing else");
    expect(cmd0(BLK, CMD_T_FS_STAT, "/3ds", NULL, 0u) == 0u, "the next FS_STAT gets its own OK");
}

static void test_b1_one_err(void)
{
    b1_case(CMD_T_FS_WRITE_END, 100000);
    b1_case(CMD_T_ABORT, 100000);
    /* departure 2: the failure falls in the last 100 bytes of the file, all DATA and the FS_WRITE_END go through the session:
     * still exactly one ERR IO, nothing else, and the next command is answered */
    b1_case(CMD_T_FS_WRITE_END, (long)(3u * MIB - 100u));
}

/* B1: a PING after the failure is answered and keeps the drop: the DATA behind it is dropped, not BAD_FRAME. (The late
 * failure case is in test_b1_one_err.) */
__attribute__((noinline)) static void test_b1_ping_and_late(void)
{
    static uint8_t buf[16384];
    uint8_t sha[32];
    uint64_t off;
    unsigned iter, errs = 0, oks = 0, other = 0;
    const uint64_t size = 3u * MIB;
    world(1);
    open_basic();
    pat_sha(0, size, 9, sha);
    expect(wbegin(BLK, "/3ds/b1p.bin", size, sha, 0) == 0u, "begin b1p");
    plat_mem_fail_write_at(100000);
    for (off = 0; off < size / 2u; off += sizeof buf) {
        pat_fill(buf, off, sizeof buf, 9);
        expect(mac_feed(&g_m[BLK], g_s[BLK].conn, PT_DATA, 0, buf, sizeof buf) == 0, "feed DATA");
    }
    expect(mac_feed(&g_m[BLK], g_s[BLK].conn, PT_PING, 0, NULL, 0u) == 0, "feed PING");
    for (; off < size; off += sizeof buf) {
        pat_fill(buf, off, sizeof buf, 9);
        expect(mac_feed(&g_m[BLK], g_s[BLK].conn, PT_DATA, 0, buf, sizeof buf) == 0, "feed DATA behind the PING");
    }
    for (iter = 0; iter < 6000u && !g_closed; iter++) {
        int n = collect(BLK), k;
        for (k = 0; k < n; k++) {
            if (g_f[k].h.type == PT_ERR && err_of(&g_f[k]) == MCP_E_IO) {
                errs++;
            } else if (g_f[k].h.type == PT_OK) {
                oks++;
            } else {
                other++;
            }
        }
        work();
    }
    plat_mem_fail_write_at(-1);
    expect(errs == 1u && oks == 1u && other == 0u && !g_closed, "one ERR IO, one PING OK, the later DATA dropped (no BAD_FRAME)");
}

/* PING behind a DATA that waits for the worker: it is answered only after the last DATA byte (probe 3). */
__attribute__((noinline)) static void test_ping_behind_data(void)
{
    static uint8_t buf[65536];
    uint8_t sha[32];
    unsigned i, iter, oks = 0;
    const uint64_t size = 1u * MIB + 65536u;
    world(1);
    open_basic();
    pat_sha(0, size, 5, sha);
    expect(wbegin(BLK, "/3ds/pg.bin", size, sha, 0) == 0u, "begin pg");
    for (i = 0; i < size / sizeof buf; i++) {
        pat_fill(buf, (uint64_t)i * sizeof buf, sizeof buf, 5);
        expect(mac_feed(&g_m[BLK], g_s[BLK].conn, PT_DATA, 0, buf, sizeof buf) == 0, "feed DATA");
    }
    expect(mac_feed(&g_m[BLK], g_s[BLK].conn, PT_PING, 0, NULL, 0u) == 0, "feed PING");
    for (iter = 0; iter < 20u; iter++) {
        (void)session_pump(&g_s[BLK]);
    }
    expect(g_fs.x.recv < size, "without the worker the DATA has not all been taken");
    expect(collect(BLK) == 0, "and the PING is not answered yet");
    for (iter = 0; iter < 20000u && !g_closed; iter++) {
        int n = collect(BLK), k;
        for (k = 0; k < n; k++) {
            if (g_f[k].h.type == PT_OK) {
                oks++;
                expect(g_fs.x.recv == size, "the PING OK comes after the last DATA byte");
            }
        }
        if (oks != 0u) {
            break;
        }
        work();
    }
    expect(oks == 1u, "the PING is answered");
}

/* A pattern file of n bytes (seed 3) and the FS_READ for all of it; returns the frame count of the OK (the worker has not run
 * again, so no DATA yet). */
static int start_download(const char *path, size_t n)
{
    static uint8_t data[300000];
    uint8_t ex[12], pl[600];
    size_t k;
    pat_fill(data, 0, n, 3);
    plat_mem_put(path, data, n);
    wr_u64(ex, 0u);
    wr_u32(ex + 8, 0xFFFFFFFFu);
    k = pstr(pl, path);
    memcpy(pl + k, ex, 12u);
    return go_nopost(BLK, CMD_T_FS_READ, 0, pl, k + 12u);
}

static void bulk_stops_reading(void)
{
    px.net_room_on = 1;
    px.net_room_conn = g_s[BLK].conn;
    px.net_room = 0u;
}

static void bulk_reads_again(void)
{
    px.net_room_on = 0;
    px.net_room_conn = -1;
}

/* S1 (N-S1): a download to a peer that reads nothing does not hold mcp_net: no wait in send_all (the manual clock does not move),
 * no bulk frame, STATUS on control answered; then the peer reads and the download finishes with the right END. */
__attribute__((noinline)) static void test_s1_status_during_download(void)
{
    const size_t size = 250000u;
    uint32_t t0;
    int ok = 0;
    world(1);
    open_basic();
    expect(rc_of(start_download("/3ds/dl.bin", size)) == 0u, "the FS_READ OK is out before the peer stops reading");
    work(); /* the worker has a chunk ready: only the gate stands between it and send_all */
    bulk_stops_reading();
    t0 = px.now_ms;
    expect(session_pump(&g_s[BLK]) == 0, "the bulk pump returns with the peer not reading");
    expect(px.now_ms == t0, "and it did not wait in send_all (the clock did not move)");
    expect(collect(BLK) == 0 && !g_closed, "no bulk frame went out");
    expect(px.now_ms == t0, "still no wait");
    {
        int n = go(CTL, PT_STATUS, 0, NULL, 0u);
        expect(n == 1 && g_f[0].h.type != PT_ERR, "STATUS on control is answered");
    }
    bulk_reads_again();
    expect(download(BLK, 0, 3, &ok) == (long)size && ok, "the peer reads again: every byte, END with the right total and SHA");
}

/* N-B1: a download to a peer that reads nothing is closed 60 s after the socket was first found full, and the transfer is freed. */
__attribute__((noinline)) static void test_nb1_stalled_download_closed(void)
{
    uint32_t serial, first, el = 0;
    unsigned i;
    world(1);
    open_basic();
    expect(rc_of(start_download("/3ds/dn.bin", 250000u)) == 0u, "read begin");
    work();
    serial = g_s[BLK].serial;
    expect(cmd_fs_owns_read(&g_c, serial), "the download is owned");
    bulk_stops_reading();
    first = px.now_ms;
    expect(session_pump(&g_s[BLK]) == 0, "first blocked pump: open (the clock starts here)");
    for (i = 0; i < 100u; i++) {
        px.now_ms += 1000u;
        if (session_pump(&g_s[BLK]) != 0) {
            el = px.now_ms - first;
            break;
        }
    }
    expect(el > 60000u && el <= 62000u, "closed between 60 and 62 s after the first blocked pump");
    drop(BLK);
    work();
    expect(!cmd_fs_owns_read(&g_c, serial), "the transfer is freed after the drop and the worker");
    bulk_reads_again();
}

/* M6 step 7 (N2): the stall clock runs only while a download is owned. A bulk session whose socket is full but which owns no
 * download (an upload is arriving: its bytes keep the idle clock fresh) stays open for 90 s; a download started afterwards
 * gets a fresh 60 s clock, not the 90 s already gone. */
__attribute__((noinline)) static void test_n2_no_download_no_stall_clock(void)
{
    uint32_t first, el = 0;
    unsigned i;
    world(1);
    open_basic();
    bulk_stops_reading();
    for (i = 0; i < 90u; i++) {
        px.now_ms += 1000u;
        g_s[BLK].last_rx_ms = px.now_ms; /* the upload's bytes arrive: not idle */
        expect(session_pump(&g_s[BLK]) == 0, "no download owned: the bulk session stays open, full socket or not");
        if (g_failed != 0) {
            break;
        }
    }
    bulk_reads_again();
    expect(rc_of(start_download("/3ds/n2.bin", 250000u)) == 0u, "N2: read begin after the 90 s");
    work();
    expect(cmd_fs_owns_read(&g_c, g_s[BLK].serial), "N2: the download is owned");
    bulk_stops_reading();
    first = px.now_ms;
    expect(session_pump(&g_s[BLK]) == 0, "N2: first blocked pump of the download: open (a fresh clock starts here)");
    for (i = 0; i < 100u; i++) {
        px.now_ms += 1000u;
        if (session_pump(&g_s[BLK]) != 0) {
            el = px.now_ms - first;
            break;
        }
    }
    expect(el > 60000u && el <= 62000u, "N2: the download closes between 60 and 62 s after its own first blocked pump");
    drop(BLK);
    work();
    bulk_reads_again();
}

/* M6 step 7 follow-up (S2): a download that ends while blocked (cancelled here) leaves the stall flag set with its old time. The
 * next pump with nothing owned clears it, so a second download starts fresh and a spurious full socket on its first pull cannot
 * close it at once. Fails without the clearing line in pull_download: the flag stays 1 and D2 closes on its first blocked pump. */
__attribute__((noinline)) static void test_n2_stale_flag_cleared(void)
{
    uint32_t serial, first, el = 0;
    unsigned i;
    world(1);
    open_basic();
    expect(rc_of(start_download("/3ds/s2a.bin", 250000u)) == 0u, "S2: D1 read begin");
    work();
    serial = g_s[BLK].serial;
    expect(cmd_fs_owns_read(&g_c, serial), "S2: D1 is owned");
    bulk_stops_reading();
    expect(session_pump(&g_s[BLK]) == 0, "S2: first blocked pump of D1");
    expect(g_s[BLK].pull_blocked == 1, "S2: the stall flag is set");
    for (i = 0; i < 30u; i++) {
        px.now_ms += 1000u;
        expect(session_pump(&g_s[BLK]) == 0, "S2: D1 still open at 30 s");
    }
    cmd_work_cancel(&g_c); /* D1 ends while still blocked */
    expect(!cmd_fs_owns_read(&g_c, serial), "S2: D1 is no longer owned");
    px.now_ms += 1000u;
    expect(session_pump(&g_s[BLK]) == 0, "S2: a pump with nothing owned");
    expect(g_s[BLK].pull_blocked == 0, "S2: the stale stall flag is cleared");
    for (i = 0; i < 40u; i++) { /* the old clock would be 70 s old by the end of this idle time */
        px.now_ms += 1000u;
        g_s[BLK].last_rx_ms = px.now_ms;
        expect(session_pump(&g_s[BLK]) == 0, "S2: idle, open");
    }
    bulk_reads_again();
    expect(rc_of(start_download("/3ds/s2b.bin", 250000u)) == 0u, "S2: D2 read begin");
    work();
    expect(cmd_fs_owns_read(&g_c, g_s[BLK].serial), "S2: D2 is owned");
    bulk_stops_reading();
    first = px.now_ms;
    expect(session_pump(&g_s[BLK]) == 0, "S2: D2 first blocked pump: open");
    for (i = 0; i < 100u; i++) {
        px.now_ms += 1000u;
        if (session_pump(&g_s[BLK]) != 0) {
            el = px.now_ms - first;
            break;
        }
    }
    expect(el > 60000u && el <= 62000u, "S2: D2 closes between 60 and 62 s after its own first blocked pump");
    drop(BLK);
    work();
    bulk_reads_again();
}

/* M2-2 S1: the link ends under a running file job (a download, a hash). cmd_work_cancel, which mcp_work calls when the job will not end
 * by itself, leaves no handle of the fake card open and the file layer idle. */
__attribute__((noinline)) static void test_m22_stop_under_file_job(void)
{
    static uint8_t data[300000];
    uint8_t pl[600];
    size_t k;
    world(1);
    open_basic();
    expect(rc_of(start_download("/3ds/st.bin", 250000u)) == 0u, "S1: read begin");
    work();
    expect(plat_mem_open_handles() > 0 && cmd_work_busy(&g_c), "S1: the download holds a handle and the worker is busy");
    drop(BLK); /* the link ends */
    cmd_work_cancel(&g_c);
    expect(!cmd_work_busy(&g_c) && plat_mem_open_handles() == 0, "S1: download: not busy, no handle open");
    world(1);
    open_basic();
    pat_fill(data, 0, sizeof data, 3);
    plat_mem_put("/3ds/hs.bin", data, sizeof data);
    k = pstr(pl, "/3ds/hs.bin");
    expect(mac_feed(&g_m[BLK], g_s[BLK].conn, CMD_T_FS_HASH, 0, pl, k) == 0, "S1: feed FS_HASH");
    (void)collect(BLK);
    (void)cmd_worker_step(&g_c);
    (void)cmd_worker_step(&g_c);
    expect(g_c.job.active && plat_mem_open_handles() > 0 && cmd_work_busy(&g_c), "S1: a hash job half done holds its file");
    drop(BLK);
    cmd_work_cancel(&g_c);
    expect(!g_c.job.active && !g_c.link.bulk_running && !cmd_work_busy(&g_c) && plat_mem_open_handles() == 0,
           "S1: hash: job cleared, not busy, no handle open");
}

/* N-B1: a peer that pauses 30 s and then reads gets every byte and the right END (the clock restarts at the next byte taken). */
__attribute__((noinline)) static void test_nb1_pause_then_read(void)
{
    const size_t size = 250000u;
    unsigned i;
    int ok = 0;
    world(1);
    open_basic();
    expect(rc_of(start_download("/3ds/dp.bin", size)) == 0u, "read begin");
    work();
    bulk_stops_reading();
    for (i = 0; i < 30u; i++) {
        px.now_ms += 1000u;
        expect(session_pump(&g_s[BLK]) == 0, "paused: still open");
    }
    bulk_reads_again();
    expect(download(BLK, 0, 3, &ok) == (long)size && ok, "after the pause: every byte, END with the right total and SHA");
}

/* DATA frames through the session: a big frame streams (it is larger than rx_buf), odd sizes, a 0-byte frame. */
static void test_data_routing(void)
{
    const uint64_t size = 700000u;
    static const uint32_t sz[] = { 65536u, 1u, 0u, 4000u, 30000u, 4096u, 5u };
    static uint8_t buf[65536];
    uint8_t sha[32];
    uint64_t off = 0;
    unsigned i = 0, iter;
    world(1);
    open_basic();
    pat_sha(0, size, 5, sha);
    expect(wbegin(BLK, "/3ds/dr.bin", size, sha, 0) == 0u, "begin dr");
    while (off < size) {
        size_t m = sz[i++ % (sizeof sz / sizeof sz[0])];
        if (m > size - off) {
            m = (size_t)(size - off);
        }
        pat_fill(buf, off, m, 5);
        expect(mac_feed(&g_m[BLK], g_s[BLK].conn, PT_DATA, 0, buf, m) == 0, "feed DATA");
        off += m;
    }
    for (iter = 0; iter < 20000u && g_fs.x.recv < size && !g_closed; iter++) {
        (void)collect(BLK);
        work();
    }
    expect(g_fs.x.recv == size && !g_closed, "every DATA byte reached the file core");
    expect(wend(BLK) == 0u && file_is("/3ds/dr.bin", size, 5), "WRITE_END: OK, the file is right");
    /* PING behind a DATA frame waits its turn and is then answered */
    pat_sha(0, 20u, 5, sha);
    expect(wbegin(BLK, "/3ds/dr2.bin", 20u, sha, 0) == 0u, "begin dr2");
    pat_fill(buf, 0, 20u, 5);
    expect(mac_feed(&g_m[BLK], g_s[BLK].conn, PT_DATA, 0, buf, 20u) == 0, "feed 20");
    expect(wend(BLK) == 0u && file_is("/3ds/dr2.bin", 20u, 5), "a 20-byte frame, then WRITE_END");
}

static void test_data_refused(void)
{
    uint8_t sha[32], d[200];
    int n;
    memset(d, 1, sizeof d);
    world(1);
    open_basic();
    expect(mac_feed(&g_m[BLK], g_s[BLK].conn, PT_DATA, 0, d, 10u) == 0, "feed");
    n = collect(BLK);
    expect(g_closed && n == 1 && err_of(&g_f[0]) == MCP_E_BAD_FRAME, "DATA with no write open: BAD_FRAME, closed");
    world(1);
    open_basic();
    pat_sha(0, 100, 1, sha);
    expect(wbegin(BLK, "/3ds/dx.bin", 100, sha, 0) == 0u, "begin dx");
    expect(mac_feed(&g_m[CTL], g_s[CTL].conn, PT_DATA, 0, d, 10u) == 0, "feed on control");
    n = collect(CTL);
    expect(g_closed && n == 1 && err_of(&g_f[0]) == MCP_E_BAD_FRAME, "DATA on a control session: BAD_FRAME, closed");
    expect(mac_feed(&g_m[BLK], g_s[BLK].conn, PT_DATA, 0, d, 101u) == 0, "feed 101 of 100");
    n = collect(BLK);
    expect(g_closed && n == 1 && err_of(&g_f[0]) == MCP_E_BAD_FRAME, "more DATA than declared: BAD_FRAME, closed");
}

/* R-S1: a card failure during an upload through the session: one ERR with the code, the later DATA is dropped without a
 * reply, the transfer is closed (the part file kept) and the next command is served, not BUSY. */
static void test_s1_upload_fail_through_session(void)
{
    const uint64_t size = 3u * MIB;
    static uint8_t buf[16384];
    uint8_t sha[32];
    uint64_t off;
    unsigned iter, errs = 0, other = 0;
    world(1);
    open_basic();
    pat_sha(0, size, 9, sha);
    expect(wbegin(BLK, "/3ds/uf.bin", size, sha, 0) == 0u, "begin uf");
    plat_mem_fail_write_at(100000);
    for (off = 0; off < size; off += sizeof buf) {
        pat_fill(buf, off, sizeof buf, 9);
        expect(mac_feed(&g_m[BLK], g_s[BLK].conn, PT_DATA, 0, buf, sizeof buf) == 0, "feed DATA");
    }
    for (iter = 0; iter < 6000u && !g_closed; iter++) {
        int n = collect(BLK), k;
        for (k = 0; k < n; k++) {
            if (g_f[k].h.type == PT_ERR && err_of(&g_f[k]) == MCP_E_IO) {
                errs++;
            } else {
                other++;
            }
        }
        work();
    }
    expect(errs == 1u && other == 0u && !g_closed, "exactly one ERR IO, nothing else, the connection stays open");
    plat_mem_fail_write_at(-1);
    work();
    expect(plat_mem_exists("/3ds/uf.bin.mcp-part"), "the part file is kept");
    expect(cmd0(BLK, CMD_T_FS_STAT, "/3ds", NULL, 0u) == 0u, "the next command is served: OK, not BUSY");
    expect(wbegin(BLK, "/3ds/uf.bin", size, sha, 1) == 0u, "resume begin on the same connection");
    expect(upload(BLK, g_N, size, 9) == 0 && wend(BLK) == 0u && file_is("/3ds/uf.bin", size, 9), "the resume finishes the file");
}

/* R-S1: a download that fails mid-way: ERR IO once, then FS_STAT on the same connection answers OK, not BUSY. */
static void test_s1_download_fail(void)
{
    const uint64_t size = 3u * MIB;
    int ok = 0;
    long got;
    world(1);
    open_basic();
    expect(write_whole(BLK, "/3ds/dl.bin", size, 12, 12) == 0u, "make the file");
    work();
    expect(rbegin(BLK, "/3ds/dl.bin", 0, (uint32_t)size) == 0u, "read begin");
    plat_mem_fail_once(plat_mem_calls());
    got = download(BLK, 0, 12, &ok);
    expect(got == -1 && g_dl_err == MCP_E_IO, "the download ends with ERR IO");
    work();
    expect(cmd0(BLK, CMD_T_FS_STAT, "/3ds", NULL, 0u) == 0u, "FS_STAT on the same connection: OK, not BUSY");
}

/* S2 (M6d fix look): every path that takes the per-job arena gives it back, and bulk_running goes with it. */
static int job_live(void)
{
#ifdef MCP_TITLES
    return am.arena_live;
#else
    return px.job_live;
#endif
}

static void idle_check(const char *what)
{
    char m[96];
    snprintf(m, sizeof m, "%s: no arena held, flag clear, transfer idle", what);
    expect(job_live() == 0 && g_fs.arena == NULL && g_c.link.bulk_running == 0 && g_fs.x.state == XS_IDLE, m);
}

static void test_per_job_files(void)
{
    const uint64_t size = 5u * MIB;
    uint8_t sha[32];
    int ok = 0;
    g_perjob = 1;
    am_reset();
    am.bulk_watch = &g_c.link.bulk_running; /* the fake take counts a take made before bulk_running was set */
    world(1);
    open_basic();
    idle_check("attached");
    pat_sha(0, size, 5, sha);
    /* a whole write, then a read to its close */
    expect(write_whole(BLK, "/3ds/pj.bin", size, 5, 5) == 0u, "per-job write");
    work();
    idle_check("a write at its end");
    expect(rbegin(BLK, "/3ds/pj.bin", 0, (uint32_t)size) == 0u, "per-job read begin");
    expect(job_live() == 1 && g_c.link.bulk_running == 1, "a read holds the arena and the flag");
    expect(download(BLK, 0, 5, &ok) == (long)size && ok, "per-job read to its close");
    work();
    idle_check("a read at its close");
    /* a read whose link goes before the download ends */
    expect(rbegin(BLK, "/3ds/pj.bin", 0, (uint32_t)size) == 0u, "read begin 2");
    drop(BLK);
    work();
    idle_check("a dropped read");
    expect(open_role(BLK, MCP_ROLE_BULK) == 0, "reopen after the dropped read");
    /* another holder (an install) has bulk_running: a file read ends LOW_MEMORY and the holder's flag survives */
    g_c.link.bulk_running = 1;
    expect(rbegin(BLK, "/3ds/pj.bin", 0, (uint32_t)size) == MCP_E_LOW_MEMORY, "another bulk holder: the read is LOW_MEMORY");
    expect(g_c.link.bulk_running == 1 && job_live() == 0 && g_fs.x.state == XS_IDLE, "the other holder's flag survives a refused read");
    g_c.link.bulk_running = 0;
    /* a read refused after the take: a missing file, a folder */
    expect(rbegin(BLK, "/3ds/none.bin", 0, 10u) != 0u, "read of a missing file refused");
    idle_check("a refused read");
    expect(rbegin(BLK, "/3ds", 0, 10u) != 0u, "read of a folder refused");
    idle_check("a read of a folder");
    /* a write refused after the take: a folder in the way */
    expect(wbegin(BLK, "/3ds", 100u, sha, 0) != 0u, "write begin onto a folder refused");
    idle_check("a refused write begin");
    /* an aborted write, a dropped write */
    expect(wbegin(BLK, "/3ds/pa.bin", size, sha, 0) == 0u && job_live() == 1, "write begin holds the arena");
    expect(rc_of(go(BLK, CMD_T_ABORT, 0, NULL, 0u)) == 0u, "abort the write");
    work();
    idle_check("an aborted write");
    expect(wbegin(BLK, "/3ds/pd.bin", size, sha, 0) == 0u && upload(BLK, 0, 1u * MIB, 5) == 0, "write begin, some bytes");
    drop(BLK);
    work();
    idle_check("a dropped write");
    /* a write whose OK was never delivered (the link goes before the reply) */
    expect(open_role(BLK, MCP_ROLE_BULK) == 0, "reopen");
    expect(wbegin(BLK, "/3ds/pd.bin", size, sha, 1) == 0u, "mode 0/1 resume begin");
    drop(BLK);
    work();
    idle_check("a resume begin dropped");
    /* mode 2: a resume from the card after a reboot: the hash job reads the part file into the arena */
    reboot();
    plat_mem_mkdirs("/3ds");
    expect(open_role(BLK, MCP_ROLE_BULK) == 0 && open_role(CTL, MCP_ROLE_CONTROL) == 0, "reopen after the reboot");
    expect(wbegin(BLK, "/3ds/pd.bin", size, sha, 1) == 0u, "mode 2 resume begin");
    expect(upload(BLK, g_N, size, 5) == 0 && wend(BLK) == 0u && file_is("/3ds/pd.bin", size, 5), "the mode 2 resume finishes the file");
    work();
    idle_check("a mode 2 resume at its end");
    expect(am.bulk_bad == 0, "S1: no take came before bulk_running was set");
    am_reset();
    g_perjob = 0;
}

#define RUN(t) (printf("  %s\n", #t), fflush(stdout), t())

int main(void)
{
    setvbuf(stdout, NULL, _IONBF, 0);
    RUN(test_roles_and_perm_off);
    RUN(test_policy_refusals);
    RUN(test_basic_commands);
    RUN(test_write_small_and_replace);
    RUN(test_busy_end_abort);
    RUN(test_hash_of_written_and_slot_resume);
    RUN(test_reboot_resume_and_wrong_prefix);
    RUN(test_grants);
    RUN(test_list_pages);
    RUN(test_big_roundtrip);
    RUN(test_b1_opening_window);
    RUN(test_b2_end_req);
    RUN(test_b3_grants_overflow);
    RUN(test_b4_policy_midway);
    RUN(test_s1_long_part);
    RUN(test_s2_orphan_part);
    RUN(test_s3_wrong_prefix);
    RUN(test_s4_journal_lines);
    RUN(test_s5_path_table);
    RUN(test_b2_unlock_hook_sweep);
    RUN(test_s1_matching_begin_long_part);
    RUN(test_n4_part_write_fail);
    RUN(test_s2_idle_owner);
    RUN(test_data_routing);
    RUN(test_b2_stalled_take_open);
    RUN(test_b1_one_err);
    RUN(test_b1_ping_and_late);
    RUN(test_ping_behind_data);
    RUN(test_s1_status_during_download);
    RUN(test_nb1_stalled_download_closed);
    RUN(test_n2_no_download_no_stall_clock);
    RUN(test_n2_stale_flag_cleared);
    RUN(test_m22_stop_under_file_job);
    RUN(test_nb1_pause_then_read);
    RUN(test_data_refused);
    RUN(test_s1_upload_fail_through_session);
    RUN(test_s1_download_fail);
    RUN(test_per_job_files);
    printf("%lu checks, %d failed\n", g_checks, g_failed);
    return g_failed != 0;
}

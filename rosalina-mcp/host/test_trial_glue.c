/* SPDX-License-Identifier: GPL-3.0-or-later
 * AU3a: the frozen card side of the update trial (src/glue/mcp_trial.c) compiled on the host against a model of libctru FS
 * (glue_stub/3ds.h). G5 missing is not a card error, G6 rename never replaces, G6b the gap flag, G6c no gap opens after stop,
 * G7 write tells the truth, G8 hash, G9 the reboot answer. Every case ends with no open handle and no open archive. The
 * stub sleep leaves by longjmp (test code only). All paths are made up. */
#include <setjmp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "3ds.h"
#include "../src/core/sha256.h"

bool preTerminationRequested;
#include "../src/glue/mcp_trial.c" /* the file under test, with its statics */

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

#define NOTFOUND ((Result)0xC8804464u)
#define OTHER_ERR ((Result)0xC8A04402u)
#define NFILES 8
typedef struct {
    char path[64];
    uint8_t *data;
    size_t size;
    int used;
} File;
static File g_f[NFILES];
static Handle g_hfile[16]; /* handle n -> file index + 1, 0 free */
static int g_open_handles, g_open_archives;
static unsigned g_rename_calls, g_sleeps, g_reset_calls, g_close_calls;
static Result g_force_open;       /* nonzero: every file open answers this */
static const char *g_force_path;  /* when set, g_force_open applies to this path only */
static int g_archive_refuse;
static int g_short_write, g_flush_fail, g_close_fail;
static unsigned g_read_calls, g_read_fail_at;
static unsigned g_stop_at_sleep;  /* set g_mcp_stop at this sleep (1-based); 0 never */
static int g_park;                /* the sleep leaves by longjmp when called with this set */
static jmp_buf g_jb;
static Result g_rename_result;
static int g_rename_moves;        /* with g_rename_result: the file moves, and the call still reports the error */
static int g_blocked;             /* what McpFrozen_ResetBlocked (mcp_early.c) answers: an app or the debugger is open */
int McpFrozen_ResetBlocked(void) { return g_blocked; }

static File *find(const char *p)
{
    int i;
    for (i = 0; i < NFILES; i++)
        if (g_f[i].used && strcmp(g_f[i].path, p) == 0) return &g_f[i];
    return NULL;
}
static File *make(const char *p, const uint8_t *d, size_t n)
{
    int i;
    File *f = find(p);
    if (!f)
        for (i = 0; i < NFILES && !f; i++)
            if (!g_f[i].used) f = &g_f[i];
    free(f->data);
    snprintf(f->path, sizeof f->path, "%s", p);
    f->data = malloc(n ? n : 1);
    if (n) memcpy(f->data, d, n);
    f->size = n;
    f->used = 1;
    return f;
}
static void reset(void)
{
    int i;
    for (i = 0; i < NFILES; i++) {
        free(g_f[i].data);
        memset(&g_f[i], 0, sizeof g_f[i]);
    }
    memset(g_hfile, 0, sizeof g_hfile);
    g_open_handles = g_open_archives = 0;
    g_rename_calls = g_sleeps = g_reset_calls = g_close_calls = 0;
    g_force_open = 0;
    g_force_path = NULL;
    g_archive_refuse = g_short_write = g_flush_fail = g_close_fail = 0;
    g_read_calls = g_read_fail_at = 0;
    g_stop_at_sleep = 0;
    g_park = 0;
    g_rename_result = 0;
    g_rename_moves = 0;
    g_blocked = 0;
    g_mcp_stop = 0;
    g_mcp_gap = 0;
    preTerminationRequested = false;
}

FS_Path fsMakePath(FS_PathType type, const void *path)
{
    FS_Path p;
    p.type = type;
    p.data = path;
    p.size = path ? (u32)strlen((const char *)path) + 1u : 0u;
    return p;
}
Result FSUSER_OpenFileDirectly(Handle *out, FS_ArchiveID id, FS_Path ap, FS_Path fp, u32 flags, u32 attr)
{
    File *f;
    int i;
    (void)id; (void)ap; (void)attr;
    if (g_force_open && (!g_force_path || strcmp(g_force_path, (const char *)fp.data) == 0)) return g_force_open;
    f = find((const char *)fp.data);
    if (!f) {
        if (!(flags & FS_OPEN_CREATE)) return NOTFOUND;
        f = make((const char *)fp.data, NULL, 0);
    }
    for (i = 1; i < 16; i++)
        if (!g_hfile[i]) {
            g_hfile[i] = (Handle)(f - g_f) + 1u;
            g_open_handles++;
            *out = (Handle)i;
            return 0;
        }
    return OTHER_ERR;
}
Result FSUSER_OpenArchive(FS_Archive *a, FS_ArchiveID id, FS_Path p)
{
    (void)id; (void)p;
    if (g_archive_refuse) return OTHER_ERR;
    *a = 1;
    g_open_archives++;
    return 0;
}
Result FSUSER_CloseArchive(FS_Archive a)
{
    (void)a;
    g_open_archives--;
    return 0;
}
Result FSUSER_RenameFile(FS_Archive sa, FS_Path sp, FS_Archive da, FS_Path dp)
{
    File *f = find((const char *)sp.data);
    (void)sa; (void)da;
    g_rename_calls++;
    if (g_rename_result) {
        if (g_rename_moves && f) snprintf(f->path, sizeof f->path, "%s", (const char *)dp.data);
        return g_rename_result;
    }
    if (!f) return NOTFOUND;
    snprintf(f->path, sizeof f->path, "%s", (const char *)dp.data);
    return 0;
}
Result FSUSER_DeleteFile(FS_Archive a, FS_Path p)
{
    File *f = find((const char *)p.data);
    (void)a;
    if (!f) return NOTFOUND;
    free(f->data);
    memset(f, 0, sizeof *f);
    return 0;
}
static File *of(Handle h) { return h < 16 && g_hfile[h] ? &g_f[g_hfile[h] - 1u] : NULL; }
Result FSFILE_GetSize(Handle h, u64 *s)
{
    *s = of(h)->size;
    return 0;
}
Result FSFILE_Read(Handle h, u32 *got, u64 off, void *buf, u32 n)
{
    File *f = of(h);
    g_read_calls++;
    if (g_read_fail_at && g_read_calls == g_read_fail_at) return OTHER_ERR;
    if (off + n > f->size) n = off < f->size ? (u32)(f->size - off) : 0u;
    memcpy(buf, f->data + off, n);
    *got = n;
    return 0;
}
Result FSFILE_Write(Handle h, u32 *wrote, u64 off, const void *buf, u32 n, u32 flags)
{
    File *f = of(h);
    (void)flags;
    if (g_short_write && n > 0) n--;
    f->data = realloc(f->data, off + n + 1);
    memcpy(f->data + off, buf, n);
    f->size = off + n;
    *wrote = n;
    return 0;
}
Result FSFILE_Flush(Handle h)
{
    (void)h;
    return g_flush_fail ? OTHER_ERR : 0;
}
Result FSFILE_Close(Handle h)
{
    g_close_calls++;
    g_hfile[h] = 0;
    g_open_handles--;
    return g_close_fail ? OTHER_ERR : 0;
}
void LightLock_Init(LightLock *l) { *l = 0; }
void LightLock_Lock(LightLock *l) { *l = 1; }
void LightLock_Unlock(LightLock *l) { *l = 0; }
u64 svcGetSystemTick(void) { return SYSCLOCK_ARM11 * 3ull; }
Result APT_HardwareResetAsync(void)
{
    g_reset_calls++;
    return 0;
}
void svcSleepThread(s64 ns)
{
    (void)ns;
    g_sleeps++;
    if (g_stop_at_sleep && g_sleeps == g_stop_at_sleep) g_mcp_stop = 1;
    if (g_park) longjmp(g_jb, 1);
}

static void closed(const char *what)
{
    expect(g_open_handles == 0 && g_open_archives == 0, what);
}

static void test_g5(void)
{
    Handle h;
    reset();
    expect(open_read("/x/none", &h) == TRIAL_FS_NOENT, "G5 not found and the card opens: NOENT");
    closed("G5a closed");
    g_archive_refuse = 1;
    expect(open_read("/x/none", &h) == TRIAL_FS_ERR, "G5 not found and the archive refuses: ERR");
    closed("G5b closed");
    g_archive_refuse = 0;
    g_force_open = OTHER_ERR;
    expect(open_read("/x/none", &h) == TRIAL_FS_ERR, "G5 another failure: ERR");
    closed("G5c closed");
    g_force_open = NOTFOUND;
    expect(TrialFs_Del("/x/none") == TRIAL_FS_NOENT, "G5 delete of a missing file: NOENT");
    closed("G5d closed");
}

static void test_g6(void)
{
    uint8_t b = 7;
    reset();
    make("/a", &b, 1);
    make("/b", &b, 1);
    expect(TrialFs_Rename("/a", "/b") == TRIAL_FS_ERR && g_rename_calls == 0, "G6 target there: ERR, no rename call");
    closed("G6a closed");
    g_force_open = OTHER_ERR;
    g_force_path = "/c";
    expect(TrialFs_Rename("/a", "/c") == TRIAL_FS_ERR && g_rename_calls == 0, "G6 target unreadable: ERR, no rename call");
    g_force_open = 0;
    expect(TrialFs_Rename("/a", "/c") == TRIAL_FS_OK && g_rename_calls == 1 && find("/c") && !find("/a"), "G6 target missing: OK");
    closed("G6c closed");
}

static void test_g6b(void)
{
    uint8_t b = 1;
    reset();
    make(TRIAL_PATH_CXI, &b, 1);
    make(TRIAL_PATH_BAK, &b, 1);
    expect(TrialFs_Rename(TRIAL_PATH_CXI, TRIAL_PATH_BAD) == TRIAL_FS_OK && g_mcp_gap == 1, "G6b the first rename sets the flag");
    expect(TrialFs_Rename(TRIAL_PATH_BAK, TRIAL_PATH_CXI) == TRIAL_FS_OK && g_mcp_gap == 0, "G6b the second clears it");
    closed("G6b-1 closed");
    reset();
    make(TRIAL_PATH_CXI, &b, 1);
    make(TRIAL_PATH_BAK, &b, 1);
    TrialFs_Rename(TRIAL_PATH_CXI, TRIAL_PATH_BAD);
    g_rename_result = OTHER_ERR;
    expect(TrialFs_Rename(TRIAL_PATH_BAK, TRIAL_PATH_CXI) == TRIAL_FS_ERR && g_mcp_gap == 1, "G6b the second fails: flag stays 1");
    reset();
    make(TRIAL_PATH_CXI, &b, 1);
    g_rename_result = OTHER_ERR;
    g_rename_moves = 1;
    expect(TrialFs_Rename(TRIAL_PATH_CXI, TRIAL_PATH_BAD) == TRIAL_FS_ERR && g_mcp_gap == 1, "G6b the first fails after it was sent and the module moved: flag 1");
    reset();
    make(TRIAL_PATH_CXI, &b, 1);
    g_rename_result = OTHER_ERR;
    expect(TrialFs_Rename(TRIAL_PATH_CXI, TRIAL_PATH_BAD) == TRIAL_FS_ERR && g_mcp_gap == 0 && find(TRIAL_PATH_CXI), "G6b m4 the first fails and the module never moved: flag back to 0");
    closed("G6b-3 closed");
    g_rename_result = 0;
    g_mcp_stop = 1;
    g_park = 1;
    if (setjmp(g_jb) == 0) {
        TrialFs_Rename(TRIAL_PATH_CXI, TRIAL_PATH_BAD);
        expect(0, "G6b m4 a second pair after a stop returned instead of parking");
    }
    expect(g_mcp_gap == 0 && find(TRIAL_PATH_CXI), "G6b m4 then stop: the second pair parks, nothing renamed, flag 0");
    reset();
    make(TRIAL_PATH_CXI, &b, 1);
    g_archive_refuse = 1;
    expect(TrialFs_Rename(TRIAL_PATH_CXI, TRIAL_PATH_BAD) == TRIAL_FS_ERR && g_mcp_gap == 0 && g_rename_calls == 0, "G6b the archive refuses: flag back to 0");
    closed("G6b-4 closed");
}

static void test_g6c(void)
{
    uint8_t b = 1;
    reset();
    make(TRIAL_PATH_CXI, &b, 1);
    g_mcp_stop = 1;
    g_park = 1;
    if (setjmp(g_jb) == 0) {
        TrialFs_Rename(TRIAL_PATH_CXI, TRIAL_PATH_BAD);
        expect(0, "G6c the call returned instead of parking");
    }
    expect(g_rename_calls == 0 && g_mcp_gap == 0 && g_sleeps == 1, "G6c stop set: parked, no rename call, flag 0");
    reset();
    make(TRIAL_PATH_CXI, &b, 1);
    g_mcp_stop = 1;
    g_mcp_gap = 1;
    expect(TrialFs_Rename(TRIAL_PATH_CXI, TRIAL_PATH_BAD) == TRIAL_FS_OK && g_rename_calls == 1, "G6c flag already 1: renamed");
    reset();
    make(TRIAL_PATH_BAK, &b, 1);
    g_mcp_stop = 1;
    g_mcp_gap = 1;
    expect(TrialFs_Rename(TRIAL_PATH_BAK, TRIAL_PATH_CXI) == TRIAL_FS_OK && g_rename_calls == 1 && g_mcp_gap == 0, "G6c stop set, back to CXI: renamed");
    closed("G6c closed");
}

static void test_g7(void)
{
    static const uint8_t d[10] = {1, 2, 3, 4, 5, 6, 7, 8, 9, 10};
    File *f;
    reset();
    g_short_write = 1;
    expect(TrialFs_Write("/w", d, 10) == TRIAL_FS_ERR, "G7 short write: ERR");
    closed("G7a closed");
    reset();
    g_flush_fail = 1;
    expect(TrialFs_Write("/w", d, 10) == TRIAL_FS_ERR, "G7 flush fails: ERR");
    reset();
    g_close_fail = 1;
    expect(TrialFs_Write("/w", d, 10) == TRIAL_FS_ERR, "G7 close fails: ERR");
    closed("G7c closed");
    reset();
    expect(TrialFs_Write("/w", d, 10) == TRIAL_FS_OK, "G7 all good: OK");
    f = find("/w");
    expect(f && f->size == 10 && memcmp(f->data, d, 10) == 0, "G7 the bytes match");
    expect(TrialFs_Write("/w", d, 10) == TRIAL_FS_ERR, "G7 a file that is there is not replaced");
    closed("G7d closed");
}

static void test_g8(void)
{
    size_t n = 200u * 1024u, i;
    uint8_t *d = malloc(n), want[32], got[32];
    Sha256Ctx c;
    for (i = 0; i < n; i++) d[i] = (uint8_t)(i * 31u + 7u);
    reset();
    make("/big", d, n);
    sha256_init(&c);
    sha256_update(&c, d, n);
    sha256_final(&c, want);
    expect(TrialFs_Hash("/big", got) == TRIAL_FS_OK && memcmp(got, want, 32) == 0, "G8 a 200 KB file hashes right");
    closed("G8a closed");
    g_read_calls = 0;
    g_read_fail_at = 20;
    expect(TrialFs_Hash("/big", got) == TRIAL_FS_ERR, "G8 a read failing in the middle: ERR");
    closed("G8b closed");
    expect(TrialFs_Hash("/none", got) == TRIAL_FS_NOENT, "G8 missing: NOENT");
    free(d);
}

static void test_g9(void)
{
    reset();
    g_stop_at_sleep = 3;
    expect(TrialFs_Reboot() == 1 && g_sleeps == 3 && g_reset_calls == 1, "G9 stop set at the third wait: 1 after 3");
    reset();
    expect(TrialFs_Reboot() == 0 && g_sleeps == 200 && g_reset_calls == 1, "G9 never set: 0 after 200");
    reset();
    g_mcp_stop = 1;
    expect(TrialFs_Reboot() == 1 && g_sleeps == 0 && g_reset_calls == 0, "G9 set before the call: 1, zero calls");
    reset();
    preTerminationRequested = true;
    expect(TrialFs_Reboot() == 1 && g_reset_calls == 0, "G9 pre-termination before the call: 1");
    reset();
    g_blocked = 1;
    expect(TrialFs_Reboot() == 0 && g_sleeps == 0 && g_reset_calls == 0, "G9 m9 an app or the debugger is open: not taken (0), no reset call, no wait");
}

int main(void)
{
    test_g5();
    test_g6();
    test_g6b();
    test_g6c();
    test_g7();
    test_g8();
    test_g9();
    expect(McpFrozen_NowMs() == 3000u, "the clock is milliseconds");
    if (g_failed) {
        printf("test_trial_glue: %d FAILED of %lu\n", g_failed, g_checks);
        return 1;
    }
    printf("test_trial_glue: %lu checks passed\n", g_checks);
    return 0;
}

/* SPDX-License-Identifier: GPL-3.0-or-later
 * AU3a: the frozen card side of the update trial (AUTO-UPDATE-PLAN 4.1): the TrialFs_* functions trial.c calls, over libctru
 * FS. Frozen (frozen.list): it never changes after release 1, so it takes no help from changing code. Whole inside
 * MCP_AUTO_UPDATE. Every handle and archive is closed on every path; one lock and one 4 KB buffer, used only under the lock. */
#include "trial.h"
#ifdef MCP_AUTO_UPDATE
#include <3ds.h>
#include <string.h>
#include "mcp_frozen.h"
#include "sha256.h"

extern bool preTerminationRequested; /* Luma menu.h: the module is told to end */

Trial g_mcp_trial;
volatile u32 g_mcp_stop;
volatile u32 g_mcp_gap;

#define IO_CHUNK 4096u
static LightLock s_lock;
static uint8_t s_buf[IO_CHUNK]; /* used only under s_lock */

void McpTrial_LockInit(void) { LightLock_Init(&s_lock); }
void TrialFs_Lock(void) { LightLock_Lock(&s_lock); }
void TrialFs_Unlock(void) { LightLock_Unlock(&s_lock); }
u64 McpFrozen_NowMs(void) { return svcGetSystemTick() / (SYSCLOCK_ARM11 / 1000ull); }

static FS_Path apath(const char *p) { return fsMakePath(PATH_ASCII, p); }

static int same_path(const char *a, const char *b)
{
    size_t n = strlen(a);
    return n == strlen(b) && memcmp(a, b, n) == 0;
}

/* One rule for a failed call: not found only when the code says so AND the card itself still opens. */
static int code_to_err(Result r)
{
    FS_Archive a;
    if (R_SUMMARY(r) != RS_NOTFOUND) return TRIAL_FS_ERR;
    if (R_FAILED(FSUSER_OpenArchive(&a, ARCHIVE_SDMC, fsMakePath(PATH_EMPTY, "")))) return TRIAL_FS_ERR;
    FSUSER_CloseArchive(a);
    return TRIAL_FS_NOENT;
}

static int open_read(const char *p, Handle *h)
{
    Result r = FSUSER_OpenFileDirectly(h, ARCHIVE_SDMC, fsMakePath(PATH_EMPTY, ""), apath(p), FS_OPEN_READ, 0);
    return R_SUCCEEDED(r) ? TRIAL_FS_OK : code_to_err(r);
}

/* Reads the open file whole. dst NULL: hashes it. Returns OK only when exactly size bytes were read. */
static int read_all(Handle h, uint8_t *dst, size_t cap, size_t *len, Sha256Ctx *sha)
{
    u64 size = 0;
    u64 done = 0;
    if (R_FAILED(FSFILE_GetSize(h, &size))) return TRIAL_FS_ERR;
    if (dst && size > cap) return TRIAL_FS_ERR;
    while (done < size) {
        u32 want = (size - done) < IO_CHUNK ? (u32)(size - done) : IO_CHUNK;
        u32 got = 0;
        u8 *to = dst ? dst + done : s_buf;
        if (R_FAILED(FSFILE_Read(h, &got, done, to, want)) || got != want) return TRIAL_FS_ERR;
        if (sha && sha256_update(sha, to, got) != 0) return TRIAL_FS_ERR;
        done += got;
    }
    if (len) *len = (size_t)done;
    return TRIAL_FS_OK;
}

int TrialFs_Hash(const char *path, uint8_t out[32])
{
    Handle h;
    Sha256Ctx c;
    int e = open_read(path, &h);
    if (e != TRIAL_FS_OK) return e;
    sha256_init(&c);
    e = read_all(h, NULL, 0, NULL, &c);
    FSFILE_Close(h);
    if (e != TRIAL_FS_OK) return e;
    return sha256_final(&c, out) == 0 ? TRIAL_FS_OK : TRIAL_FS_ERR;
}

int TrialFs_Read(const char *path, uint8_t *buf, size_t cap, size_t *len)
{
    Handle h;
    int e = open_read(path, &h);
    if (e != TRIAL_FS_OK) return e;
    e = read_all(h, buf, cap, len, NULL);
    FSFILE_Close(h);
    return e;
}

int TrialFs_Write(const char *path, const uint8_t *data, size_t len)
{
    Handle h;
    u32 wrote = 0;
    int e = open_read(path, &h);
    if (e == TRIAL_FS_OK) { /* it is there already: a new file only */
        FSFILE_Close(h);
        return TRIAL_FS_ERR;
    }
    if (e != TRIAL_FS_NOENT) return TRIAL_FS_ERR;
    if (R_FAILED(FSUSER_OpenFileDirectly(&h, ARCHIVE_SDMC, fsMakePath(PATH_EMPTY, ""), apath(path), FS_OPEN_READ | FS_OPEN_WRITE | FS_OPEN_CREATE, 0)))
        return TRIAL_FS_ERR;
    e = TRIAL_FS_OK;
    if (R_FAILED(FSFILE_Write(h, &wrote, 0, data, (u32)len, FS_WRITE_FLUSH)) || wrote != (u32)len) e = TRIAL_FS_ERR;
    if (e == TRIAL_FS_OK && R_FAILED(FSFILE_Flush(h))) e = TRIAL_FS_ERR;
    if (R_FAILED(FSFILE_Close(h))) e = TRIAL_FS_ERR;
    if (e != TRIAL_FS_OK) return e;
    /* read it back and compare, in chunks */
    e = open_read(path, &h);
    if (e != TRIAL_FS_OK) return TRIAL_FS_ERR;
    {
        u64 size = 0;
        u64 done = 0;
        e = R_FAILED(FSFILE_GetSize(h, &size)) || size != (u64)len ? TRIAL_FS_ERR : TRIAL_FS_OK;
        while (e == TRIAL_FS_OK && done < size) {
            u32 want = (size - done) < IO_CHUNK ? (u32)(size - done) : IO_CHUNK;
            u32 got = 0;
            if (R_FAILED(FSFILE_Read(h, &got, done, s_buf, want)) || got != want || memcmp(s_buf, data + done, want) != 0) e = TRIAL_FS_ERR;
            done += want;
        }
    }
    FSFILE_Close(h);
    return e;
}

/* The gap flag: set before rosalina.cxi is moved aside, cleared only after the copy is back. All accesses are sequentially
 * consistent, so the stop path reading the flag after setting its own stop word cannot miss it. */
int TrialFs_Rename(const char *from, const char *to)
{
    FS_Archive a;
    Result r;
    Handle h;
    int e;
    int src_cxi = same_path(from, TRIAL_PATH_CXI);
    int dst_cxi = same_path(to, TRIAL_PATH_CXI);
    u32 found = __atomic_load_n(&g_mcp_gap, __ATOMIC_SEQ_CST);
    e = open_read(to, &h); /* the target must be missing */
    if (e == TRIAL_FS_OK) {
        FSFILE_Close(h);
        return TRIAL_FS_ERR;
    }
    if (e != TRIAL_FS_NOENT) return TRIAL_FS_ERR;
    if (src_cxi && found == 0) {
        __atomic_store_n(&g_mcp_gap, 1, __ATOMIC_SEQ_CST);
        if (__atomic_load_n(&g_mcp_stop, __ATOMIC_SEQ_CST)) { /* a stop began first: never start the gap, wait for the end */
            __atomic_store_n(&g_mcp_gap, 0, __ATOMIC_SEQ_CST);
            for (;;) svcSleepThread(100000000LL);
        }
    }
    if (R_FAILED(FSUSER_OpenArchive(&a, ARCHIVE_SDMC, fsMakePath(PATH_EMPTY, "")))) {
        if (src_cxi && found == 0) __atomic_store_n(&g_mcp_gap, 0, __ATOMIC_SEQ_CST); /* nothing was sent: put back what was there */
        return TRIAL_FS_ERR;
    }
    r = FSUSER_RenameFile(a, apath(from), a, apath(to));
    FSUSER_CloseArchive(a);
    if (R_FAILED(r)) {
        /* a failed rename leaves the flag as it is, unless rosalina.cxi never moved: then the gap is closed again (m4) */
        if (src_cxi && found == 0 && open_read(from, &h) == TRIAL_FS_OK) {
            FSFILE_Close(h);
            __atomic_store_n(&g_mcp_gap, 0, __ATOMIC_SEQ_CST);
        }
        return TRIAL_FS_ERR;
    }
    if (dst_cxi) __atomic_store_n(&g_mcp_gap, 0, __ATOMIC_SEQ_CST);
    return TRIAL_FS_OK;
}

int TrialFs_Del(const char *path)
{
    FS_Archive a;
    Result r;
    if (R_FAILED(FSUSER_OpenArchive(&a, ARCHIVE_SDMC, fsMakePath(PATH_EMPTY, "")))) return TRIAL_FS_ERR;
    r = FSUSER_DeleteFile(a, apath(path));
    FSUSER_CloseArchive(a);
    return R_SUCCEEDED(r) ? TRIAL_FS_OK : code_to_err(r);
}

static int stopping(void) { return __atomic_load_n(&g_mcp_stop, __ATOMIC_SEQ_CST) || preTerminationRequested; }

int TrialFs_Reboot(void)
{
    int i;
    if (stopping()) return 1;
    if (McpFrozen_ResetBlocked()) return 0; /* an app or the debugger is open: not taken, the caller owes the restart (m9) */
    APT_HardwareResetAsync();
    for (i = 0; i < 200; i++) {
        svcSleepThread(100000000LL);
        if (stopping()) return 1;
    }
    return 0;
}

void TrialFs_MarkerDrop(void) { (void)TrialFs_Del(MCP_FROZEN_MARKER_PATH); }
#endif /* MCP_AUTO_UPDATE */

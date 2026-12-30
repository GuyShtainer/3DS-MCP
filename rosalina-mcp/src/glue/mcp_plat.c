/*
*   This file is part of Rosalina-MCP, a modified version of Luma3DS v13.4.
*   Copyright (C) 2026 Guy Shtainer
*
*   SPDX-License-Identifier: GPL-3.0-or-later
*
*   Additional Terms 7.b and 7.c of GPLv3 apply to the Luma3DS files this file is built with: this is a
*   modified version, marked as different from the original in the menu title.
*/

/* plat.h for the console, the part that is not screens (mcp_capture.c), memory (mcp_mem.c) or sockets (mcp_net.c):
 * the lock, the SD file calls, time, random, the key, and the services that come later (arm, release, reboot answer
 * PLAT_E_NOSYS in this build). Threading: every SD call comes from mcp_work only (PLAN 2.3: mcp_net never touches the
 * SD), so the file table and the directory cache need no lock. The key's RAM copy is read by mcp_net under the lock. */

#include "small.h"
#include <3ds.h>
#include <string.h>
#include "mcp_glue.h"
#include "plat.h"
#include "rngfb.h"
#include "netctl.h"
#include "utils.h"
#include "ntp.h"
#include "pmdbgext.h"
#include "session.h"
#ifdef MCP_AUTO_UPDATE
#include "mcp_frozen.h"
#endif

#define SD_FILES 8u
#define DIR_PATH_MAX (PLAT_PATH_MAX + 1u)
#define KEY_PATH "/luma/mcp/key.bin"
#define KEY_TMP "/luma/mcp/key.bin.tmp"
#define MS_TICKS (SYSCLOCK_ARM11 / 1000ull)
#define SECS_1900_TO_2000 3155673600ull
#define LIST_SKIP_CAP 0x100000u

#ifdef MCP_AUTO_UPDATE
#define g_lock g_mcp_plat_lock /* AU3b2: the lock is made in the frozen mcp_early.c */
#else
static LightLock g_lock;
#endif
static Handle g_file[SD_FILES]; /* 0 = free; the PlatFile is the index */
static bool g_file_used[SD_FILES];

/* the directory cache of plat_fs_list */
static struct {
    bool open;
    Handle h;
    u32 next;
    char path[DIR_PATH_MAX];
    FS_DirectoryEntry ent;
    u8 name8[3u * 0x106u + 1u];
} g_dir;

static u8 g_key[32];
static int g_key_state = PLAT_E_NOENT; /* PLAT_OK, PLAT_E_NOENT, or PLAT_E_IO */

#ifndef MCP_AUTO_UPDATE
void McpPlat_Init(void)
{
    LightLock_Init(&g_lock);
    McpMem_Init();
}
#endif

void plat_lock(void)
{
    LightLock_Lock(&g_lock);
}

void plat_unlock(void)
{
    LightLock_Unlock(&g_lock);
}

/* ---- result codes ---- */
static int map_res(Result r)
{
    if (R_SUCCEEDED(r))
        return PLAT_OK;
    if (R_DESCRIPTION(r) == 190)
        return PLAT_E_EXIST; /* 0xC82044BE */
    if (R_SUMMARY(r) == RS_NOTFOUND)
        return PLAT_E_NOENT;
    if (R_SUMMARY(r) == RS_OUTOFRESOURCE)
        return PLAT_E_NOSPC; /* 0xC86044D2: the card is full */
    return PLAT_E_IO;
}

static int path_ok(const char *path)
{
    size_t n;
    if (path == NULL || path[0] != '/')
        return 0;
    n = strlen(path);
    return n >= 1u && n <= PLAT_PATH_MAX;
}

static FS_Path sd_path(const char *p)
{
    return fsMakePath(PATH_ASCII, p);
}

static Result sd_open_archive(FS_Archive *a)
{
    return FSUSER_OpenArchive(a, ARCHIVE_SDMC, fsMakePath(PATH_EMPTY, ""));
}

/* 0 = file, 1 = folder, or a negative PLAT_E_*; *size set for a file. */
static int kind_of(const char *path, u64 *size)
{
    Handle h = 0;
    Result r = FSUSER_OpenFileDirectly(&h, ARCHIVE_SDMC, fsMakePath(PATH_EMPTY, ""), sd_path(path), FS_OPEN_READ, 0);
    if (R_SUCCEEDED(r))
    {
        u64 sz = 0;
        r = FSFILE_GetSize(h, &sz);
        (void)FSFILE_Close(h);
        if (size != NULL)
            *size = sz;
        return R_SUCCEEDED(r) ? 0 : map_res(r);
    }
    {
        FS_Archive a;
        Handle d = 0;
        Result ra = sd_open_archive(&a);
        if (R_FAILED(ra))
            return map_res(ra);
        r = FSUSER_OpenDirectory(&d, a, sd_path(path));
        (void)FSUSER_CloseArchive(a);
        if (R_SUCCEEDED(r))
        {
            (void)FSDIR_Close(d);
            return 1;
        }
    }
    return PLAT_E_NOENT; /* neither a file nor a folder */
}

/* ---- files ---- */
int plat_fs_open(const char *path, unsigned flags, PlatFile *out)
{
    u32 f;
    Handle h = 0;
    unsigned i;
    Result r;
    if (!path_ok(path) || out == NULL)
        return PLAT_E_INVAL;
    if ((flags & PLAT_O_READ) != 0u)
        f = FS_OPEN_READ;
    else if ((flags & PLAT_O_RDWR) != 0u)
        f = FS_OPEN_READ | FS_OPEN_WRITE | ((flags & PLAT_O_CREATE) != 0u ? FS_OPEN_CREATE : 0u);
    else
        return PLAT_E_INVAL;
    for (i = 0; i < SD_FILES && g_file_used[i]; i++)
    {
    }
    if (i >= SD_FILES)
        return PLAT_E_IO;
    r = FSUSER_OpenFileDirectly(&h, ARCHIVE_SDMC, fsMakePath(PATH_EMPTY, ""), sd_path(path), f, 0);
    if (R_FAILED(r))
    {
        int rc = map_res(r);
        if (rc == PLAT_E_NOENT || rc == PLAT_E_IO)
        {
            u64 sz;
            if (kind_of(path, &sz) == 1)
                return PLAT_E_ISDIR;
        }
        return rc;
    }
    g_file[i] = h;
    g_file_used[i] = true;
    *out = (PlatFile)i;
    return PLAT_OK;
}

static int file_handle(PlatFile f, Handle *h)
{
    if (f < 0 || (unsigned)f >= SD_FILES || !g_file_used[f])
        return PLAT_E_INVAL;
    *h = g_file[f];
    return PLAT_OK;
}

int plat_fs_read(PlatFile f, uint64_t off, void *buf, size_t len, size_t *got)
{
    Handle h;
    u32 n = 0;
    Result r;
    if (buf == NULL || got == NULL || len > 0x7FFFFFFFu || file_handle(f, &h) != PLAT_OK)
        return PLAT_E_INVAL;
    *got = 0;
    r = FSFILE_Read(h, &n, off, buf, (u32)len);
    if (R_FAILED(r))
        return map_res(r);
    *got = n;
    return PLAT_OK;
}

int plat_fs_write(PlatFile f, uint64_t off, const void *buf, size_t len)
{
    Handle h;
    u32 n = 0;
    Result r;
    if ((buf == NULL && len != 0u) || len > 0x7FFFFFFFu || file_handle(f, &h) != PLAT_OK)
        return PLAT_E_INVAL;
    if (len == 0u)
        return PLAT_OK;
    r = FSFILE_Write(h, &n, off, buf, (u32)len, 0);
    if (R_FAILED(r))
        return map_res(r);
    return n == (u32)len ? PLAT_OK : PLAT_E_IO; /* a short write is an error */
}

int plat_fs_flush(PlatFile f)
{
    Handle h;
    if (file_handle(f, &h) != PLAT_OK)
        return PLAT_E_INVAL;
    return map_res(FSFILE_Flush(h));
}

int plat_fs_set_size(PlatFile f, uint64_t size)
{
    Handle h;
    if (file_handle(f, &h) != PLAT_OK)
        return PLAT_E_INVAL;
    return map_res(FSFILE_SetSize(h, size));
}

int plat_fs_close(PlatFile f)
{
    Handle h;
    int rc;
    if (file_handle(f, &h) != PLAT_OK)
        return PLAT_E_INVAL;
    rc = map_res(FSFILE_Flush(h));
    {
        int rc2 = map_res(FSFILE_Close(h));
        if (rc == PLAT_OK)
            rc = rc2;
    }
    g_file[f] = 0; /* dead afterwards even on an error */
    g_file_used[f] = false;
    return rc;
}

static void dir_cache_close(void)
{
    if (g_dir.open)
        (void)FSDIR_Close(g_dir.h);
    g_dir.open = false;
    g_dir.h = 0;
    g_dir.next = 0;
}

int plat_fs_delete(const char *path)
{
    FS_Archive a;
    int kind;
    Result r;
    if (!path_ok(path))
        return PLAT_E_INVAL;
    kind = kind_of(path, NULL);
    if (kind < 0)
        return kind;
    dir_cache_close(); /* a folder that changes under an open listing must be listed again */
    if (kind == 1)
    {
        PlatDirEnt *none = NULL;
        (void)none;
        {
            int has = plat_fs_list(path, 0, NULL);
            if (has == 1)
                return PLAT_E_NOTEMPTY;
            if (has < 0)
                return has;
        }
    }
    r = sd_open_archive(&a);
    if (R_FAILED(r))
        return map_res(r);
    r = (kind == 1) ? FSUSER_DeleteDirectory(a, sd_path(path)) : FSUSER_DeleteFile(a, sd_path(path));
    (void)FSUSER_CloseArchive(a);
    return map_res(r);
}

int plat_fs_rename(const char *from, const char *to)
{
    FS_Archive a;
    int kind;
    Result r;
    if (!path_ok(from) || !path_ok(to))
        return PLAT_E_INVAL;
    if (kind_of(to, NULL) >= 0)
        return PLAT_E_EXIST; /* never replaces */
    kind = kind_of(from, NULL);
    if (kind < 0)
        return kind;
    dir_cache_close();
    r = sd_open_archive(&a);
    if (R_FAILED(r))
        return map_res(r);
    r = (kind == 1) ? FSUSER_RenameDirectory(a, sd_path(from), a, sd_path(to))
                    : FSUSER_RenameFile(a, sd_path(from), a, sd_path(to));
    (void)FSUSER_CloseArchive(a);
    return map_res(r);
}

int plat_fs_stat(const char *path, PlatStat *out)
{
    u64 size = 0;
    int kind;
    if (!path_ok(path) || out == NULL)
        return PLAT_E_INVAL;
    kind = kind_of(path, &size);
    if (kind < 0)
        return kind;
    out->is_dir = kind;
    out->size = (kind == 1) ? 0u : size;
    out->mtime = 0; /* unknown: FSUSER_ControlArchive(GET_TIMESTAMP) is not proven on the SD archive (M6 FS_STAT) */
    return PLAT_OK;
}

int plat_fs_mkdir(const char *path)
{
    FS_Archive a;
    Result r;
    if (!path_ok(path))
        return PLAT_E_INVAL;
    r = sd_open_archive(&a);
    if (R_FAILED(r))
        return map_res(r);
    r = FSUSER_CreateDirectory(a, sd_path(path), 0);
    (void)FSUSER_CloseArchive(a);
    return map_res(r);
}

/* Reads entry number index, keeping one open directory for sequential indexes (PLAN: O(n^2) otherwise). With out NULL it
 * only tells whether entry index exists (plat_fs_delete uses it to find a folder with entries). */
int plat_fs_list(const char *dir, uint32_t index, PlatDirEnt *out)
{
    u32 got = 0;
    if (!path_ok(dir))
        return PLAT_E_INVAL;
    if (!g_dir.open || index < g_dir.next || strcmp(g_dir.path, dir) != 0)
    {
        FS_Archive a;
        Result r;
        dir_cache_close();
        r = sd_open_archive(&a);
        if (R_FAILED(r))
            return map_res(r);
        r = FSUSER_OpenDirectory(&g_dir.h, a, sd_path(dir));
        (void)FSUSER_CloseArchive(a);
        if (R_FAILED(r))
        {
            int rc = map_res(r);
            return rc == PLAT_E_IO ? PLAT_E_NOENT : rc;
        }
        g_dir.open = true;
        g_dir.next = 0;
        strcpy(g_dir.path, dir); /* length checked by path_ok */
    }
    for (u32 n = 0; n < LIST_SKIP_CAP; n++)
    {
        Result r = FSDIR_Read(g_dir.h, &got, 1, &g_dir.ent);
        if (R_FAILED(r))
        {
            dir_cache_close();
            return map_res(r);
        }
        if (got == 0u)
        {
            dir_cache_close();
            return 0; /* past the last entry */
        }
        g_dir.next++;
        if (g_dir.next - 1u == index)
        {
            if (out == NULL)
            {
                dir_cache_close(); /* the caller only asked whether it exists */
                return 1;
            }
            {
                int len = utf16_to_utf8(g_dir.name8, g_dir.ent.name, sizeof g_dir.name8 - 1u);
                if (len < 0 || (size_t)len > PLAT_NAME_MAX)
                    return PLAT_E_IO;
                memcpy(out->name, g_dir.name8, (size_t)len);
                out->name[len] = '\0';
            }
            out->is_dir = (g_dir.ent.attributes & FS_ATTRIBUTE_DIRECTORY) != 0u ? 1 : 0;
            out->size = out->is_dir ? 0u : g_dir.ent.fileSize;
            out->mtime = 0;
            return 1;
        }
    }
    dir_cache_close();
    return PLAT_E_IO;
}

int plat_fs_free_space(uint64_t *free_bytes, uint64_t *total_bytes)
{
    FS_ArchiveResource res;
    Result r;
    if (free_bytes == NULL || total_bytes == NULL)
        return PLAT_E_INVAL;
    r = FSUSER_GetSdmcArchiveResource(&res);
    if (R_FAILED(r))
        return map_res(r);
    *free_bytes = (u64)res.freeClusters * res.clusterSize;
    *total_bytes = (u64)res.totalClusters * res.clusterSize;
    return PLAT_OK;
}

/* ---- time and random ---- */
uint32_t plat_now_ms(void)
{
    return (uint32_t)(svcGetSystemTick() / MS_TICKS);
}

uint64_t plat_ticks(void)
{
    return svcGetSystemTick();
}

uint32_t plat_clock_secs2000(void)
{
    u64 s1900 = osGetTime() / 1000ull;
    return s1900 > SECS_1900_TO_2000 ? (uint32_t)(s1900 - SECS_1900_TO_2000) : 0u;
}

int plat_clock_get(uint64_t *user_ms, uint64_t *rtc_ms)
{
    u64 ms1900 = osGetTime();
    s64 rtc = 0;
    *user_ms = ms1900 > SECS_1900_TO_2000 * 1000ull ? ms1900 - SECS_1900_TO_2000 * 1000ull : 0u;
    if (R_SUCCEEDED(ptmSysmInit())) {
        if (R_FAILED(PTMSYSM_GetRtcTime(&rtc)) || rtc < 0) {
            rtc = 0;
        }
        ptmSysmExit();
    }
    *rtc_ms = (uint64_t)rtc;
    return PLAT_OK;
}

int plat_clock_set(uint64_t user_ms)
{
    Result r = ntpSetTimeDate(user_ms + SECS_1900_TO_2000 * 1000ull, svcGetSystemTick());
    if (R_FAILED(r)) {
        McpBoot_Log("clock_set_failed", (u32)r, true);
        return PLAT_E_IO;
    }
    return PLAT_OK;
}

void plat_sleep_ms(uint32_t ms)
{
    svcSleepThread((s64)ms * 1000000ll);
}

/* PLAN 9.1 fallback, used only when the PS service cannot be opened. The seed is made once per boot by McpPlat_RandomPrime (on
 * mcp_work, before the link starts: it sleeps 64 x 15 ms for the jitter readings); plat_random then draws counter-mode blocks
 * from it under plat_lock. The page feeds button events into a small ring. */
#define RNG_FEED_N 16u
static uint32_t g_feed[RNG_FEED_N][2];
static volatile uint32_t g_feed_n;
static uint8_t g_fb_seed[SHA256_DIGEST_LEN];
static uint32_t g_fb_ctr;
static volatile uint32_t g_fb_ready;
static volatile uint32_t g_fb_used; /* the last PS attempt failed */

void McpPlat_RandomFeed(uint32_t keys)
{
    uint32_t i = g_feed_n;
    g_feed[i % RNG_FEED_N][0] = keys;
    g_feed[i % RNG_FEED_N][1] = (uint32_t)svcGetSystemTick();
    g_feed_n = i + 1u;
    if (g_fb_used != 0u && g_fb_ready != 0u) /* N3: a later press changes the seed in use, not only the next boot's */
    {
        uint32_t w[2] = {keys, (uint32_t)svcGetSystemTick()};
        plat_lock();
        if (rng_rekey(g_fb_seed, 8, w, sizeof w) == 0)
            g_fb_ctr = 0;
        plat_unlock();
    }
}

static int ps_random(void *buf, size_t n)
{
    Result r = psInit();
    if (R_FAILED(r))
        return PLAT_E_IO;
    r = PS_GenerateRandomBytes(buf, n);
    psExit();
    return R_SUCCEEDED(r) ? PLAT_OK : PLAT_E_IO;
}

#ifdef MCP_SELFTEST_BOOT
static volatile uint32_t g_force_fb; /* SELFTEST 3: skip the ps:ps probe at this start */

void McpPlat_ForceFallback(int on)
{
    g_force_fb = on != 0 ? 1u : 0u;
}
#endif

int McpPlat_RandomPrime(const uint8_t pool[RNG_POOL_LEN], int *jitter_ok)
{
    uint8_t probe[4];
    uint32_t ticks[RNG_JITTER_N];
    uint32_t w[4];
    RngMix m;
    s64 mem = 0;
    if (jitter_ok != NULL)
        *jitter_ok = 0;
#ifdef MCP_SELFTEST_BOOT
    if (g_force_fb == 0u)
#endif
    {
        if (ps_random(probe, sizeof probe) == PLAT_OK)
        {
            g_fb_used = 0u;
            return 0;
        }
    }
    g_fb_used = 1u;
    for (uint32_t i = 0; i < RNG_JITTER_N; i++)
    {
        svcSleepThread(15000000ll);
        ticks[i] = (uint32_t)svcGetSystemTick();
    }
    if (jitter_ok != NULL)
        *jitter_ok = rng_jitter_plausible(ticks, RNG_JITTER_N);
    if (rng_begin(&m, pool) != 0)
        return PLAT_E_IO;
    w[0] = (uint32_t)(osGetTime() & 0xFFFFFFFFu);
    w[1] = (uint32_t)(osGetTime() >> 32);
    w[2] = (uint32_t)svcGetSystemTick();
    w[3] = (uint32_t)(svcGetSystemTick() >> 32);
    (void)rng_add(&m, 1, w, sizeof w);
    for (u32 k = 0; k < 3u; k++)
    {
        uint32_t v = 0;
        if (R_SUCCEEDED(svcGetSystemInfo(&mem, 0, (s32)(k + 1u))))
            v = (uint32_t)mem;
        (void)rng_add(&m, (uint8_t)(2u + k), &v, sizeof v);
    }
    (void)rng_add(&m, 5, ticks, sizeof ticks);
    (void)rng_add(&m, 6, g_feed, sizeof g_feed);
    plat_lock();
    if (rng_seed(&m, g_fb_seed) != 0)
    {
        plat_unlock();
        return PLAT_E_IO;
    }
    g_fb_ctr = 0;
    g_fb_ready = 1u;
    plat_unlock();
    memset(&m, 0, sizeof m);
    return 1;
}

int plat_random(void *buf, size_t n)
{
    int rc;
    if (buf == NULL || n == 0u)
        return PLAT_E_INVAL;
    if (g_fb_used == 0u)
    {
        rc = ps_random(buf, n);
        if (rc == PLAT_OK)
            return PLAT_OK;
    }
    if (g_fb_ready == 0u)
        return PLAT_E_IO;
    plat_lock();
    rc = rng_expand(g_fb_seed, &g_fb_ctr, (uint8_t *)buf, n);
    plat_unlock();
    return rc == 0 ? PLAT_OK : PLAT_E_IO;
}

uint8_t plat_random_source(void)
{
    return g_fb_used != 0u ? 1 : 0; /* 0 = the console's PS service, 1 = the fallback of PLAN 9.1 */
}

/* ---- the key ---- */
/* key.bin is missing: a cut between delete and rename (plat_key_write) leaves the key only in key.bin.tmp. A temp of exactly
 * 32 bytes finishes the rename (PLAN 6.2 rule); any other temp is deleted (it is never readable by a file command either way).
 * Returns the open result of key.bin after the recovery, or PLAT_E_NOENT when nothing was recovered. */
static int recover_key_tmp(PlatFile *out)
{
    PlatFile t;
    uint8_t b[33];
    size_t got = 0;
    int ok = 0;
    if (plat_fs_open(KEY_TMP, PLAT_O_READ, &t) != PLAT_OK)
        return PLAT_E_NOENT;
    if (plat_fs_read(t, 0, b, sizeof b, &got) == PLAT_OK && got == 32u)
        ok = 1;
    (void)plat_fs_close(t);
    memset(b, 0, sizeof b);
    if (ok && plat_fs_rename(KEY_TMP, KEY_PATH) == PLAT_OK)
        return plat_fs_open(KEY_PATH, PLAT_O_READ, out);
    if (!ok)
        (void)plat_fs_delete(KEY_TMP);
    return ok ? PLAT_E_IO : PLAT_E_NOENT;
}

int McpPlat_LoadKey(void)
{
    PlatFile f;
    uint8_t tmp[33];
    size_t got = 0;
    int rc = plat_fs_open(KEY_PATH, PLAT_O_READ, &f);
    int state;
    if (rc == PLAT_E_NOENT)
        rc = recover_key_tmp(&f);
    else if (rc == PLAT_OK)
        (void)plat_fs_delete(KEY_TMP); /* key.bin exists: a temp left by a cut is a stale copy of a key, drop it */
    if (rc == PLAT_E_NOENT)
        state = PLAT_E_NOENT;
    else if (rc != PLAT_OK)
        state = PLAT_E_IO;
    else
    {
        rc = plat_fs_read(f, 0, tmp, sizeof tmp, &got);
        (void)plat_fs_close(f);
        state = (rc == PLAT_OK && got == 32u) ? PLAT_OK : PLAT_E_IO;
    }
    plat_lock();
    if (state == PLAT_OK)
        memcpy(g_key, tmp, 32);
    g_key_state = state;
    plat_unlock();
    memset(tmp, 0, sizeof tmp);
    return state;
}

int plat_key_read(uint8_t key[32])
{
    int state;
    if (key == NULL)
        return PLAT_E_INVAL;
    plat_lock();
    state = g_key_state;
    if (state == PLAT_OK)
        memcpy(key, g_key, 32);
    plat_unlock();
    return state;
}

/* A job of mcp_work (PLAN 2.3). Whole file to a .tmp, flushed, then delete and rename (never a rename onto a name); the RAM
 * copy changes only after the SD copy is durable. */
int plat_key_write(const uint8_t key[32])
{
    PlatFile f;
    int rc;
    if (key == NULL)
        return PLAT_E_INVAL;
    (void)plat_fs_mkdir("/luma");
    (void)plat_fs_mkdir("/luma/mcp");
    (void)plat_fs_delete(KEY_TMP);
    rc = plat_fs_open(KEY_TMP, PLAT_O_RDWR | PLAT_O_CREATE, &f);
    if (rc != PLAT_OK)
        return PLAT_E_IO;
    rc = plat_fs_write(f, 0, key, 32);
    if (rc == PLAT_OK)
        rc = plat_fs_flush(f);
    {
        int rc2 = plat_fs_close(f);
        if (rc == PLAT_OK)
            rc = rc2;
    }
    if (rc == PLAT_OK)
    {
        (void)plat_fs_delete(KEY_PATH); /* missing is fine */
        rc = plat_fs_rename(KEY_TMP, KEY_PATH);
    }
    if (rc != PLAT_OK)
        return PLAT_E_IO;
    plat_lock();
    memcpy(g_key, key, 32);
    g_key_state = PLAT_OK;
    plat_unlock();
    return PLAT_OK;
}

/* ---- services that come later: answered as not built ---- */
int plat_quiet(uint32_t ms)
{
    (void)ms; /* the core keeps the deadline; no stream exists to stop in this build */
    return PLAT_OK;
}

int plat_keep_awake(uint32_t minutes)
{
    (void)minutes; /* the sleep handshake (P4) comes with M2 */
    return PLAT_OK;
}

/* NET_RELEASE (PLAN 4.7): the core has sent OK. mcp_net closes everything, calls miniSocExit and starts again by itself at
 * the time. No wait: the reply is already out, and the core writes the release time into LinkState after this returns. */
int plat_net_release(uint32_t minutes)
{
    if (minutes < NETCTL_RELEASE_MIN_MIN || minutes > NETCTL_RELEASE_MAX_MIN)
        return PLAT_E_INVAL;
    {
        uint8_t st[2];
        /* N2: the core has just disarmed and threw the result away; the words after it say whether a service stayed on (2 = the
         * menu was open, so the release goes on with it armed). Value: byte 110's state, plus byte 111's shifted left 4. */
        if (plat_arm_state(st) == PLAT_OK)
            McpBoot_Log("release_arm_state", (u32)st[0] | ((u32)st[1] << 4), false);
    }
    McpNet_Suspend(NCR_RELEASE, minutes);
    return PLAT_OK;
}

/* plat_has_arm, plat_arm, plat_disarm and plat_arm_state: mcp_arm.c (M5-1; its stubs when MCP_ARM is off) */

/* PLAN 4.8. PM tells which application runs. Only PM's own "no application" code (Luma pm/source/info.c) means tid 0 (HOME or
 * nothing); any other failure is PLAT_E_IO, so a REBOOT never resets over an app on a guess (M2-2 S4). UNVERIFIED on hardware:
 * the code with no app running (row H1b-2). */
int plat_running_title(uint64_t *tid)
{
    static bool g_pm_logged;
    FS_ProgramInfo info;
    u32 pid = 0, flags = 0;
    Result r;
    if (tid == NULL)
        return PLAT_E_INVAL;
    memset(&info, 0, sizeof info);
    r = PMDBG_GetCurrentAppInfo(&info, &pid, &flags);
    if (R_SUCCEEDED(r))
    {
        *tid = (uint64_t)info.programId;
        return PLAT_OK;
    }
    if (r == MAKERESULT(RL_TEMPORARY, RS_NOTFOUND, RM_PM, 0x100)) /* Luma's PM answers exactly this when no application runs (pm/source/info.c) */
    {
        *tid = 0u;
        return PLAT_OK;
    }
    if (!g_pm_logged)
    {
        g_pm_logged = true; /* once: the result is a code, not a title */
        McpBoot_Log("running_title_failed", (u32)r, true);
    }
    return PLAT_E_IO;
}

/* PLAN 4.4 for a REBOOT: mcp_net does the stop path (stream, job, sockets, miniSocExit, arenas) as for a release without a
 * time. When it does not answer in 3 s the reason is taken back, so the link is never left stopped. */
int plat_stop_link(void)
{
    McpNet_Suspend(NCR_STOP, 0u);
    if (McpNet_WaitParked(3000u))
        return PLAT_OK;
    McpNet_Resume(NCR_STOP);
    return PLAT_E_IO;
}

/* PLAN 4.8: the call the Rosalina menu's own item makes. It is asynchronous: when the console is still running 20 s later the
 * call failed, and the link is started again exactly as for SLA_START_LINK. */
int plat_reboot(int off)
{
    if (off)
        (void)srvPublishToSubscriber(0x203, 0); /* what Luma's "Power off" item does; a failure shows as still running */
    else
        APT_HardwareResetAsync();
    return McpPlat_AwaitReset(true);
}

/* The console should be gone within 20 s of a reset that was asked for. Still running: the reset failed, and the link starts again. */
int McpPlat_AwaitReset(bool asked)
{
    u32 t0 = plat_now_ms();
    for (u32 i = 0; asked && i < 200u; i++) /* S3: 20 s, with the link still parked; an app may take long to close */
        svcSleepThread(100000000ll);
    McpBoot_Log("reset_not_taken", plat_now_ms() - t0, false); /* elapsed ms; the Mac settles UNKNOWN */
    McpNet_Resume(NCR_STOP);
    return PLAT_E_IO;
}

bool McpPlat_Paired(void)
{
    int state;
    plat_lock();
    state = g_key_state;
    plat_unlock();
    return state == PLAT_OK;
}

/* The page's Y (PLAN 8.1), on mcp_work: delete key.bin and any temp, clear the RAM key, and end every session made under it
 * (the key generation, as pairing a second Mac does). 0 or a PLAT_E_*. A file that was not there counts. */
int McpPlat_KeyForget(void)
{
    int a = plat_fs_delete(KEY_PATH);
    int b = plat_fs_delete(KEY_TMP);
    CmdCtx *c = McpWork_Cmd();
    int rc = (a == PLAT_OK || a == PLAT_E_NOENT) && (b == PLAT_OK || b == PLAT_E_NOENT) ? PLAT_OK : PLAT_E_IO;
    plat_lock();
    if (rc == PLAT_OK)
    {
        memset(g_key, 0, sizeof g_key);
        g_key_state = PLAT_E_NOENT;
        c->link.key_gen++;
    }
    plat_unlock();
    return rc;
}

#if defined(MCP_RADIO) || defined(MCP_SELFTEST_RADIO)
/* The two radio calls both the wireless off (MCP_RADIO) and the debug SELFTEST 4 make. The call is the one the stock menu item
 * uses (NWMEXT_ControlWirelessEnabled); the byte is read the way sysconfig.c does it, from the hardware config page. */
#define RADIO_NOSVC ((Result)-1)
#ifdef MCP_SELFTEST_RADIO
static uint32_t g_radio_call_ms; /* plat_now_ms() of the last off call: the 0x206 log line's clock (WIRELESS-OFF.md 26.2.6) */
#endif
static Result McpPlat_RadioSet(int on)
{
    Result r;
    if (!isServiceUsable("nwm::EXT"))
        return RADIO_NOSVC;
#ifdef MCP_SELFTEST_RADIO
    if (on == 0)
        __atomic_store_n(&g_radio_call_ms, plat_now_ms(), __ATOMIC_SEQ_CST);
#endif
    r = nwmExtInit();
    if (R_SUCCEEDED(r))
    {
        r = NWMEXT_ControlWirelessEnabled(on != 0);
        nwmExtExit();
    }
    return r;
}

#ifdef MCP_RADIO
static uint8_t McpPlat_RadioByte(void)
{
    return *(vu8 *)((0x10140000 | (1u << 31)) + 0x180);
}
#endif
#endif

#ifdef MCP_SELFTEST_RADIO
const char mcp_tag_selftest_radio[] = "T5c"; /* read by McpPlat_RunSelftestGlue, selector 4: in the ELF exactly when T5c is linked */

/* SELFTEST 4 wireless_off N (PLAN 4.6, row H1b-5): the console turns its own radio off with the call the stock menu item uses
 * (NWMEXT_ControlWirelessEnabled) about 300 ms after the OK, so the OK is out first, and on again after N seconds. The calls
 * run on mcp_work (McpPlat_WorkTick). That the call works while minisoc holds NDM's lock is UNVERIFIED (the plan names the
 * fallback). */
#define RADIO_DELAY_MS 300u
#define RADIO_MAX_S 60u
typedef enum { RADIO_IDLE = 0, RADIO_WAIT_OFF, RADIO_IS_OFF } RadioPhase;
static RadioPhase g_radio_phase;
static uint32_t g_radio_at_ms;
static uint32_t g_radio_secs;

void McpPlat_Radio(int on)
{
    Result r = McpPlat_RadioSet(on);
    if (r == RADIO_NOSVC)
    {
        McpBoot_Log("radio_no_service", (u32)on, false);
        return;
    }
    McpBoot_Log(on ? "radio_on" : "radio_off", (u32)r, true);
}

static int radio_request(uint32_t arg)
{
    if (arg < 1u || arg > RADIO_MAX_S)
        return PLAT_E_INVAL;
    plat_lock();
    if (g_radio_phase != RADIO_IDLE)
    {
        plat_unlock();
        return PLAT_E_IO; /* one at a time */
    }
    g_radio_secs = arg;
    g_radio_at_ms = plat_now_ms() + RADIO_DELAY_MS;
    g_radio_phase = RADIO_WAIT_OFF;
    plat_unlock();
    return PLAT_OK;
}

/* NWM's notification 0x206 (the wireless switch), subscribed by patch P12 in this build only. It runs on the service manager's
 * thread, which may run with no plat lock set up (an inert boot): atomics only, no SD; radio_tick (mcp_work) writes the line. */
#define N206_MAX 4u
static uint32_t g_n206[N206_MAX];
static uint32_t g_n206_n;
static uint32_t g_n206_done;
static uint32_t g_n206_drop_done;

void McpPlat_Note206(u32 notificationId)
{
    uint32_t i = __atomic_load_n(&g_n206_n, __ATOMIC_SEQ_CST); /* the one writer is the service manager's thread */
    (void)notificationId;
    if (i < N206_MAX) /* the slot is stored before the count that publishes it */
        __atomic_store_n(&g_n206[i], plat_now_ms() - __atomic_load_n(&g_radio_call_ms, __ATOMIC_SEQ_CST), __ATOMIC_SEQ_CST);
    __atomic_store_n(&g_n206_n, i + 1u, __ATOMIC_SEQ_CST); /* the count goes past N206_MAX: the drop is read from it */
}

static void radio_tick(void)
{
    uint32_t n = __atomic_load_n(&g_n206_n, __ATOMIC_SEQ_CST);
    while (g_n206_done < n && g_n206_done < N206_MAX)
        McpBoot_Log("radio_note_206", __atomic_load_n(&g_n206[g_n206_done++], __ATOMIC_SEQ_CST), false); /* ms since the off call */
    if (n > N206_MAX && n - N206_MAX != g_n206_drop_done) /* notes past the 4 slots: counted, not timed */
    {
        g_n206_drop_done = n - N206_MAX;
        McpBoot_Log("radio_note_206_dropped", g_n206_drop_done, false);
    }
    uint32_t now = plat_now_ms();
    RadioPhase ph;
    uint32_t at;
    plat_lock();
    ph = g_radio_phase;
    at = g_radio_at_ms;
    plat_unlock();
    if (ph == RADIO_IDLE || (int32_t)(now - at) < 0)
        return;
    if (ph == RADIO_WAIT_OFF)
    {
        McpPlat_Radio(0);
        plat_lock();
        g_radio_phase = RADIO_IS_OFF;
        g_radio_at_ms = plat_now_ms() + g_radio_secs * 1000u;
        plat_unlock();
        return;
    }
    McpPlat_Radio(1);
    plat_lock();
    g_radio_phase = RADIO_IDLE;
    plat_unlock();
}
#else
void McpPlat_Radio(int on)
{
    (void)on;
}
#endif

#ifdef MCP_RADIO
/* ---- WO-2: wireless off on request (WIRELESS-OFF.md 26.2.1; plat.h). The state machine mirrors the fake in host/plat_posix.c.
 * Threads: everything that changes g_rad runs on mcp_work (the post, the tick, the boot check); mcp_net and the page only read
 * it (plat_radio_state) or set page_req, so the tick works on a copy and writes it back under plat_lock. No radio plat call
 * holds plat_lock (the lock is not recursive, and McpNet_Suspend/Resume take it). ---- */
#include "minisoc.h"
#include "input_redirection.h"
#include "gdb/server.h"
#include "menus/sysconfig.h"

extern GDBServer gdbServer; /* menus/debugger.c */

#define RAD_CONFIRM_MS 5000u  /* menu-closed time the off call has to show in the byte */
#define RAD_ON_MS 10000u      /* ... the on call */
#define RAD_RETRY_MS 5000u
#define RAD_ASSOC_MS 20000u   /* the association wait is capped */
#define RAD_SETTLE_MS 10000u
#define RAD_WATCH_MS 60000u   /* the boot's watch for a late off */
#define RAD_PARK_MS 3000u

typedef struct {
    uint8_t phase, stage, end, pend_end, done, seen_off, latched, late, page_req, boot_line, usable, usable_known, off_pub, boot;
    uint32_t done_detail, off_len, count, t_tick, win_ms, t_phase, t_retry, t_seen, t_watch, t_call, t_oncall, off_res, on_res;
    uint64_t until_tick, until_rtc;
} Rad;
static Rad g_rad; /* guarded by plat_lock */

static int rad_usable_now(void)
{
    return isServiceUsable("nwm::EXT") ? 1 : 0;
}

static void rad_set_usable(int u)
{
    plat_lock();
    g_rad.usable = (uint8_t)u;
    g_rad.usable_known = 1u;
    plat_unlock();
}

int plat_radio_hand_on(void)
{
    uint8_t st[2] = { 0u, 0u };
    int on0 = inputRedirectionEnabled ? 1 : 0;
    int on1 = gdbServer.super.running ? 1 : 0;
    if (!on0 && !on1)
        return 0;
    if (plat_arm_state(st) != PLAT_OK)
        return 1; /* NOSYS: the link cannot have armed it */
    return ((on0 && st[0] != 2u) || (on1 && st[1] != 2u)) ? 1 : 0;
}

int plat_radio_forced(void)
{
    return isConnectionForced ? 1 : 0;
}

int plat_radio_note_write(const uint8_t note[RADIO_NOTE_LEN])
{
    PlatFile f;
    PlatStat st;
    int rc;
    int c;
    if (note == NULL)
        return PLAT_E_INVAL;
    rc = plat_fs_open(RADIO_NOTE_PATH, PLAT_O_RDWR | PLAT_O_CREATE, &f);
    if (rc != PLAT_OK)
        return rc;
    rc = plat_fs_write(f, 0, note, RADIO_NOTE_LEN);
    if (rc == PLAT_OK)
        rc = plat_fs_set_size(f, RADIO_NOTE_LEN);
    c = plat_fs_close(f);
    if (rc == PLAT_OK)
        rc = c;
    if (rc == PLAT_OK)
    {
        rc = plat_fs_stat(RADIO_NOTE_PATH, &st);
        if (rc == PLAT_OK && st.size != RADIO_NOTE_LEN)
            rc = PLAT_E_IO;
    }
    return rc;
}

int plat_radio_note_delete(void)
{
    int rc = plat_fs_delete(RADIO_NOTE_PATH);
    if (rc == PLAT_E_NOENT)
        return PLAT_OK;
    if (rc != PLAT_OK)
        McpBoot_Log("radio_note_del_failed", (u32)rc, true);
    return rc;
}

/* A post failure: nothing was turned off, so the end is now. */
static void rad_fail(uint8_t end, uint32_t detail)
{
    plat_lock();
    g_rad.phase = RADIO_PH_IDLE;
    g_rad.end = end;
    g_rad.done = RADIO_DONE_FAILED;
    g_rad.done_detail = detail;
    plat_unlock();
}

/* Steps 3a to 3d (plat.h). */
int plat_radio_off(uint32_t seconds, unsigned *disarm)
{
    uint8_t st[2] = { 0u, 0u };
    PlatArmResult ar;
    unsigned bits = 0u;
    Result r;
    plat_lock();
    g_rad.phase = RADIO_PH_OFF_PENDING; /* from the first step on, a second off is BUSY */
    g_rad.done = RADIO_DONE_PENDING;
    g_rad.done_detail = 0u;
    g_rad.page_req = 0u;
    g_rad.seen_off = g_rad.latched = g_rad.late = g_rad.boot = g_rad.stage = g_rad.boot_line = 0u;
    g_rad.t_oncall = 0u;
    g_rad.off_pub = 0u; /* N6: a new off starts with no published end */
    g_rad.end = 0u;
    plat_unlock();
    if (plat_arm_state(st) == PLAT_OK)
        bits = (st[0] == 2u ? PLAT_ARM_INPUT : 0u) | (st[1] == 2u ? PLAT_ARM_DEBUGGER : 0u);
    if (disarm != NULL)
        *disarm = bits;
    if (bits != 0u) /* 3a */
    {
        memset(&ar, 0, sizeof ar);
        (void)plat_disarm(bits, &ar);
        if (plat_arm_state(st) != PLAT_OK || st[0] == 2u || st[1] == 2u)
        {
            McpBoot_Log("radio_net_held", 1u, false);
            rad_fail(RADIO_END_HELD, RADIO_IO_HELD);
            return 0;
        }
    }
    McpNet_Suspend(NCR_RADIO, 0u); /* 3b */
    if (!McpNet_WaitParked(RAD_PARK_MS))
    {
        McpNet_Resume(NCR_RADIO);
        McpBoot_Log("radio_park_timeout", 0u, false);
        rad_fail(RADIO_END_PARK, RADIO_IO_PARK);
        return 0;
    }
#ifndef MCP_RADIO_UNDER_LOCK
    if (miniSocEnabled) /* 3c */
    {
        McpNet_Resume(NCR_RADIO);
        McpBoot_Log("radio_net_held", 2u, false);
        rad_fail(RADIO_END_HELD, RADIO_IO_HELD);
        return 0;
    }
#endif
    r = McpPlat_RadioSet(0); /* 3d: from here OFF_PENDING whatever the call returned */
    McpBoot_Log("radio_off_req", (u32)r, true);
    plat_lock();
    g_rad.t_tick = g_rad.t_call = plat_now_ms();
    g_rad.off_res = (uint32_t)r;
    g_rad.win_ms = 0u;
    g_rad.until_tick = svcGetSystemTick() + (u64)seconds * SYSCLOCK_ARM11;
    g_rad.until_rtc = osGetTime() + (u64)seconds * 1000ull;
    plat_unlock();
    return 1;
}

static int rad_due(const Rad *r)
{
    return svcGetSystemTick() >= r->until_tick || osGetTime() >= r->until_rtc;
}

static void rad_to_on_confirm(Rad *r, uint8_t end)
{
    if (end != 0u)
        r->pend_end = end;
    r->on_res = (uint32_t)McpPlat_RadioSet(1);
    if (!r->t_oncall)
        r->t_oncall = plat_now_ms() | 1u; /* the first on call of this off (never 0) */
    r->phase = RADIO_PH_ON_CONFIRM;
    r->win_ms = 0u;
}

/* The first on reading: the off's own length (STATUS 132) is latched here, once; the association time after it is not part of it. */
static void rad_to_assoc(Rad *r, uint32_t now)
{
    if (!r->latched)
    {
        r->latched = 1u;
        r->off_len = r->seen_off ? (uint32_t)(now - r->t_seen) : 0u;
        McpBoot_Log("radio_on_ms", r->t_oncall ? (uint32_t)(now - (r->t_oncall & ~1u)) : 0u, false); /* 0 for a hand-on */
    }
    r->phase = RADIO_PH_ASSOC;
    r->t_phase = now;
}

/* Bytes 130 and 132 go out together here (R7). A boot's watch keeps the note until it is over. */
static void rad_end(Rad *r)
{
    r->end = r->pend_end;
    r->off_pub = 1u;
    r->boot_line = 0u;
    McpNet_Resume(NCR_RADIO);
    McpBoot_Log("radio_end", r->end, false);
    McpBoot_Log("radio_end_ms", r->off_len, false);
    if (r->boot)
    {
        r->phase = RADIO_PH_BOOT_ON;
        r->stage = 2u;
        return;
    }
    (void)plat_radio_note_delete();
    r->phase = RADIO_PH_IDLE;
}

static int rad_wifi_up(void)
{
    u32 st = 0u;
    u32 ws = 0u;
    int up;
    if (R_FAILED(acInit()))
        return 0;
    up = R_SUCCEEDED(ACU_GetWifiStatus(&ws)) && ws > 0u && R_SUCCEEDED(ACU_GetStatus(&st)) && st != 1u;
    acExit();
    return up;
}

static void rad_not_seen(Rad *r, uint8_t end)
{
    r->done = RADIO_DONE_FAILED;
    r->done_detail = RADIO_IO_NOT_SEEN;
    McpBoot_Log("radio_off_failed", r->off_res, true);
    rad_to_on_confirm(r, end);
}

/* One pass of the machine on a copy. `used` = the page's request was acted on. */
static void rad_step(Rad *r, uint32_t now, uint32_t dt, uint8_t b, int *used)
{
    int open = plat_menu_is_open();
    switch (r->phase)
    {
    case RADIO_PH_OFF_PENDING:
        if (r->page_req)
        {
            *used = 1;
            rad_not_seen(r, RADIO_END_PAGE);
        }
        else if (b == 0u)
        {
            r->seen_off = 1u;
            r->phase = RADIO_PH_OFF;
            r->count++;
            r->t_seen = now;
            r->done = RADIO_DONE_OK;
            McpBoot_Log("radio_off_ms", (uint32_t)(now - r->t_call), false);
        }
        else if (rad_due(r))
            rad_not_seen(r, RADIO_END_NOT_CONFIRMED);
        else
        {
            if (!open)
                r->win_ms += dt;
            if (r->win_ms >= RAD_CONFIRM_MS)
                rad_not_seen(r, RADIO_END_NOT_CONFIRMED);
        }
        break;
    case RADIO_PH_OFF:
        if (r->page_req)
        {
            *used = 1;
            rad_to_on_confirm(r, RADIO_END_PAGE);
        }
        else if (rad_due(r))
            rad_to_on_confirm(r, RADIO_END_TIMER);
        else if (b != 0u) /* the edge: on by hand, no on call, straight to ASSOC */
        {
            r->pend_end = RADIO_END_HAND;
            rad_to_assoc(r, now);
        }
        break;
    case RADIO_PH_ON_CONFIRM:
        if (b != 0u)
            rad_to_assoc(r, now);
        else
        {
            if (!open)
                r->win_ms += dt;
            if (r->win_ms >= RAD_ON_MS)
            {
                r->phase = RADIO_PH_ON_RETRY;
                r->t_retry = now;
                McpBoot_Log("radio_on_failed", r->on_res, true);
            }
        }
        break;
    case RADIO_PH_ON_RETRY:
        if (b != 0u)
            rad_to_assoc(r, now);
        else if ((uint32_t)(now - r->t_retry) >= RAD_RETRY_MS)
        {
            r->t_retry = now;
            (void)McpPlat_RadioSet(1);
        }
        break;
    case RADIO_PH_ASSOC:
        if ((uint32_t)(now - r->t_phase) < RAD_ASSOC_MS && !rad_wifi_up())
            break;
        McpBoot_Log("radio_assoc", (uint32_t)(now - r->t_phase), false);
        if (r->seen_off || r->boot)
            rad_end(r);
        else
        {
            r->phase = RADIO_PH_SETTLE;
            r->win_ms = 0u;
        }
        break;
    case RADIO_PH_SETTLE:
        if (b == 0u) /* our own off landing late: one more on call, on every fall (the line is once) */
        {
            if (!r->late)
                McpBoot_Log("radio_late_off", 0u, false);
            r->late = 1u;
            rad_to_on_confirm(r, 0u);
            break;
        }
        if (!open)
            r->win_ms += dt;
        if (r->win_ms >= RAD_SETTLE_MS)
            rad_end(r);
        break;
    default:
        break;
    }
}

/* A boot that found the note (stage 0: wait for the service and read the byte; stage 2: the watch for an off that lands late). */
static void rad_boot_step(Rad *r, uint32_t now, uint8_t b)
{
    if (r->stage == 0u)
    {
        if ((uint32_t)(now - r->t_phase) < 1000u && r->t_phase != 0u)
            return;
        r->t_phase = now ? now : 1u;
        if (!rad_usable_now())
        {
            if ((uint32_t)(now - r->t_watch) >= RAD_WATCH_MS) /* the service never came: give the network back */
            {
                McpBoot_Log("radio_boot_byte", 0xFFu, true);
                McpNet_Resume(NCR_RADIO);
                (void)plat_radio_note_delete();
                r->phase = RADIO_PH_IDLE;
                r->boot = 0u;
                r->boot_line = 0u;
            }
            return;
        }
        r->usable = 1u;
        r->usable_known = 1u;
        McpBoot_Log("radio_boot_byte", b, true);
        r->t_watch = now;
        r->stage = 1u;
        r->pend_end = RADIO_END_REBOOT;
        if (b != 0u)
            rad_to_assoc(r, now);
        else
            rad_to_on_confirm(r, RADIO_END_REBOOT);
        return;
    }
    if (b == 0u) /* stage 2: the byte fell: park first, then turn it on again */
    {
        McpBoot_Log("radio_late_off", 1u, false);
        McpNet_Suspend(NCR_RADIO, 0u);
        (void)McpNet_WaitParked(RAD_PARK_MS);
        r->stage = 1u;
        rad_to_on_confirm(r, 0u);
    }
    else if ((uint32_t)(now - r->t_watch) >= RAD_WATCH_MS)
    {
        McpBoot_Log("radio_boot_byte", (u32)b | 0x100u, true);
        McpNet_Resume(NCR_RADIO); /* S1: a link that restarted inside the watch started parked (RadioBoot); resume is idempotent */
        (void)plat_radio_note_delete();
        r->phase = RADIO_PH_IDLE;
        r->boot = 0u;
    }
}

void plat_radio_tick(void)
{
    Rad r;
    uint32_t now;
    uint32_t dt;
    uint8_t b;
    int used = 0;
    plat_lock();
    r = g_rad;
    plat_unlock();
    now = plat_now_ms();
    if (r.phase == RADIO_PH_IDLE)
    {
        if (!r.usable && (uint32_t)(now - r.t_tick) >= 5000u) /* the service may come up late (the capability is read at link start) */
        {
            int u = rad_usable_now();
            plat_lock();
            g_rad.t_tick = now;
            g_rad.usable = (uint8_t)u;
            g_rad.usable_known = 1u;
            plat_unlock();
        }
        return;
    }
    dt = now - r.t_tick;
    r.t_tick = now;
    b = McpPlat_RadioByte();
    if (r.phase == RADIO_PH_BOOT_ON)
        rad_boot_step(&r, now, b);
    else
        rad_step(&r, now, dt, b, &used);
    plat_lock();
    {
        uint8_t keep = (used || r.phase == RADIO_PH_IDLE) ? 0u : g_rad.page_req;
        g_rad = r;
        g_rad.page_req = keep;
    }
    plat_unlock();
}

int plat_radio_state(PlatRadioState *st)
{
    if (st == NULL)
        return PLAT_E_INVAL;
    if (!g_rad.usable_known)
        rad_set_usable(rad_usable_now());
    memset(st, 0, sizeof *st);
    plat_lock();
    st->usable = g_rad.usable;
    st->phase = g_rad.phase;
    st->end = g_rad.end;
    st->done = g_rad.done;
    st->settle = (g_rad.phase == RADIO_PH_ASSOC || g_rad.phase == RADIO_PH_SETTLE) ? 1u : 0u;
    st->boot_line = g_rad.boot_line;
    st->done_detail = g_rad.done_detail;
    st->off_ms = g_rad.off_pub ? g_rad.off_len : 0xFFFFFFFFu;
    st->count = g_rad.count;
    if (g_rad.phase == RADIO_PH_OFF_PENDING || g_rad.phase == RADIO_PH_OFF)
    {
        u64 t = svcGetSystemTick();
        if (g_rad.until_tick > t)
            st->left_s = (uint32_t)((g_rad.until_tick - t + SYSCLOCK_ARM11 - 1ull) / SYSCLOCK_ARM11);
    }
    plat_unlock();
#ifdef MCP_SELFTEST_RADIO
    if (st->phase == RADIO_PH_IDLE && g_radio_phase != RADIO_IDLE)
        st->phase = RADIO_PH_SELFTEST4;
#endif
    return PLAT_OK;
}

void plat_radio_page_on(void)
{
    plat_lock();
    g_rad.page_req = 1u;
    plat_unlock();
}

/* start_link, after the boot count is known and before the network starts: what the radio needs the network held for. A note from
 * an earlier boot means the console went down in an off: the radio comes back on (stage 0 of the tick), the network waits for it.
 * Returns the netctl reasons McpNet_Start applies (netctl_init clears them all). */
uint32_t McpPlat_RadioBoot(uint32_t boot)
{
    uint8_t buf[RADIO_NOTE_LEN];
    PlatFile f;
    size_t got = 0;
    uint32_t nb;
    int rc;
    uint32_t held = 0u;
    plat_lock();
    held = (g_rad.phase != RADIO_PH_IDLE) ? 1u : 0u;
    plat_unlock();
    if (held)
        return NCR_RADIO; /* a link restart inside an off (or a boot's recovery): the radio is still ours */
    rc = plat_fs_open(RADIO_NOTE_PATH, PLAT_O_READ, &f);
    if (rc != PLAT_OK)
        return 0u;
    rc = plat_fs_read(f, 0, buf, sizeof buf, &got);
    (void)plat_fs_close(f);
    if (rc != PLAT_OK || got != RADIO_NOTE_LEN || rd_u32(buf) != RADIO_NOTE_MAGIC)
    {
        McpBoot_Log("radio_note_bad", (u32)got, false);
        (void)plat_radio_note_delete();
        return 0u;
    }
    nb = rd_u32(buf + 4);
    if (nb >= boot) /* not from an earlier boot: nothing to recover */
    {
        (void)plat_radio_note_delete();
        return 0u;
    }
    McpBoot_Log("radio_reboot_cut", nb, false);
    plat_lock();
    g_rad.phase = RADIO_PH_BOOT_ON;
    g_rad.boot = 1u;
    g_rad.stage = 0u;
    g_rad.end = RADIO_END_REBOOT;
    g_rad.boot_line = 1u;
    g_rad.t_watch = plat_now_ms();
    g_rad.t_phase = 0u;
    g_rad.t_tick = g_rad.t_watch;
    plat_unlock();
    return NCR_RADIO;
}
#endif

/* CmdCtx.selftest_glue: wired (mcp_work.c) when the radio or the boot selectors are built; the other builds have no glue. */
#if defined(MCP_SELFTEST_RADIO) || defined(MCP_SELFTEST_BOOT)
#ifdef MCP_SELFTEST_BOOT
const char mcp_tag_selftest_boot[] = "B"; /* read by McpPlat_RunSelftestGlue, selector 5: in the ELF exactly when MCP_SELFTEST_BOOT is linked */
#define PARK_DELAY_MAX_MS 5000u
static uint32_t g_park_delay_ms; /* SELFTEST 5: guarded by plat_lock */

u32 McpPlat_TakeParkDelay(void)
{
    u32 d;
    plat_lock();
    d = g_park_delay_ms;
    g_park_delay_ms = 0u;
    plat_unlock();
    return d;
}

/* SELFTEST 1 and 3 (M2-1 step 2): mcp_net does no SD call, so a selector only sets a request bit under plat_lock; mcp_work's tick
 * (McpPlat_WorkTick) does the SD work and logs it. */
#define BOOT_REQ_MARKER 1u
#define BOOT_REQ_FB_ON 2u
#define BOOT_REQ_FB_OFF 4u
static uint32_t g_boot_req; /* guarded by plat_lock */

static int boot_request(uint32_t bit)
{
    plat_lock();
    g_boot_req |= bit;
    plat_unlock();
    return PLAT_OK;
}

static void boot_tick(void)
{
    uint32_t req;
    plat_lock();
    req = g_boot_req;
    g_boot_req = 0u;
    plat_unlock();
    if ((req & BOOT_REQ_MARKER) != 0u) /* the marker is left to this boot's end unwatched: disowned first, so even an autostarted boot never deletes it; the next boot is PAUSED */
    {
        PlatFile f;
        int rc;
        McpMain_MarkerDisown();
        rc = plat_fs_open(MARKER_PATH, PLAT_O_RDWR | PLAT_O_CREATE, &f);
        if (rc == PLAT_OK)
            rc = plat_fs_close(f);
        McpBoot_Log("selftest_marker", (u32)rc, true);
    }
    if ((req & BOOT_REQ_FB_ON) != 0u)
    {
        PlatFile f;
        int rc = plat_fs_open(MCP_RNG_FB_PATH, PLAT_O_RDWR | PLAT_O_CREATE, &f);
        if (rc == PLAT_OK)
            rc = plat_fs_close(f);
        McpBoot_Log("selftest_rngfb_on", (u32)rc, true);
    }
    if ((req & BOOT_REQ_FB_OFF) != 0u)
    {
        int rc = plat_fs_delete(MCP_RNG_FB_PATH);
        McpBoot_Log("selftest_rngfb_off", (u32)rc, true);
    }
}
#endif

int McpPlat_RunSelftestGlue(unsigned selector, uint32_t arg)
{
#ifdef MCP_SELFTEST_BOOT
    if (selector == 5u) /* M2-2 step 7: a fake teardown delay, 1 to 5,000 ms, used once by the next park (mcp_net.c) */
    {
        (void)*(const volatile char *)mcp_tag_selftest_boot;
        if (arg < 1u || arg > PARK_DELAY_MAX_MS)
            return PLAT_E_INVAL;
        plat_lock();
        g_park_delay_ms = arg;
        plat_unlock();
        return PLAT_OK;
    }
    if (selector == 1u) /* create the boot marker; the next boot is PAUSED */
    {
        (void)*(const volatile char *)mcp_tag_selftest_boot;
        return arg == 0u ? boot_request(BOOT_REQ_MARKER) : PLAT_E_INVAL;
    }
    if (selector == 3u) /* 1 = the fallback from the next start on, 0 = back to ps:ps */
    {
        (void)*(const volatile char *)mcp_tag_selftest_boot;
        return arg <= 1u ? boot_request(arg == 1u ? BOOT_REQ_FB_ON : BOOT_REQ_FB_OFF) : PLAT_E_INVAL;
    }
#endif
#ifdef MCP_SELFTEST_RADIO
    if (selector == 4u)
    {
        (void)*(const volatile char *)mcp_tag_selftest_radio;
        return radio_request(arg);
    }
#endif
    (void)selector;
    (void)arg;
    return PLAT_E_NOSYS; /* any selector this build does not hold answers as the stub does */
}
#else
int McpPlat_RunSelftestGlue(unsigned selector, uint32_t arg)
{
    (void)selector;
    (void)arg;
    return PLAT_E_NOSYS; /* this build has no SELFTEST glue */
}
#endif

/* mcp_work, every pass: the radio timer (MCP_SELFTEST_RADIO) and the boot selectors' SD work (MCP_SELFTEST_BOOT). */
void McpPlat_WorkTick(void)
{
#ifdef MCP_RADIO
    plat_radio_tick(); /* every pass, the link started or not: the radio must come back whatever happens to the service (W8) */
#endif
#ifdef MCP_SELFTEST_RADIO
    radio_tick();
#endif
#ifdef MCP_SELFTEST_BOOT
    boot_tick();
#endif
}

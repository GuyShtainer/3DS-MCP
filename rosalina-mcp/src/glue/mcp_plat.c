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

#include <3ds.h>
#include <string.h>
#include "mcp_glue.h"
#include "plat.h"
#include "rngfb.h"
#include "netctl.h"
#include "utils.h"
#include "pmdbgext.h"
#include "session.h"

#define SD_FILES 8u
#define DIR_PATH_MAX (PLAT_PATH_MAX + 1u)
#define KEY_PATH "/luma/mcp/key.bin"
#define KEY_TMP "/luma/mcp/key.bin.tmp"
#define MS_TICKS (SYSCLOCK_ARM11 / 1000ull)
#define SECS_1900_TO_2000 3155673600ull
#define LIST_SKIP_CAP 0x100000u

static LightLock g_lock;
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

void McpPlat_Init(void)
{
    LightLock_Init(&g_lock);
    McpMem_Init();
}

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
int plat_reboot(void)
{
    u32 t0 = plat_now_ms();
    APT_HardwareResetAsync();
    for (u32 i = 0; i < 200u; i++) /* S3: 20 s, with the link still parked; an app may take long to close */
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
    Result r = 0;
    if (!isServiceUsable("nwm::EXT"))
    {
        McpBoot_Log("radio_no_service", (u32)on, false);
        return;
    }
    r = nwmExtInit();
    if (R_SUCCEEDED(r))
    {
        r = NWMEXT_ControlWirelessEnabled(on != 0);
        nwmExtExit();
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

static void radio_tick(void)
{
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
#ifdef MCP_SELFTEST_RADIO
    radio_tick();
#endif
#ifdef MCP_SELFTEST_BOOT
    boot_tick();
#endif
}

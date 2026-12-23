/* SPDX-License-Identifier: GPL-3.0-or-later
 * The TrialFs_* functions over plat_mem (see plat_trial.h). Only with MCP_AUTO_UPDATE, like trial.c. */
#ifdef MCP_AUTO_UPDATE
#include "plat_trial.h"

#include <string.h>
#ifdef MCP_HOST_THREADS
#include <pthread.h>
#endif

#include "../src/core/plat.h"
#include "../src/core/sha256.h"
#include "../src/core/trial.h"
#include "plat_mem.h"

#ifdef MCP_HOST_THREADS
static pthread_mutex_t g_tlock = PTHREAD_MUTEX_INITIALIZER;
#endif
static int g_depth;
static long g_takes;
static int g_reboots;
static int g_reboot_ret = 1;
static int g_marker;
static int g_hook_n;
static void (*g_hook_cb)(void *);
static void *g_hook_arg;

void plat_trial_reset(void)
{
    plat_trial_refuse_writes(0);
    g_takes = 0;
    g_reboots = 0;
    g_reboot_ret = 1;
    g_marker = 0;
    g_hook_n = 0;
    g_hook_cb = NULL;
    g_hook_arg = NULL;
}

int plat_trial_reboots(void) { return g_reboots; }
void plat_trial_set_reboot(int ret) { g_reboot_ret = ret; }
long plat_trial_lock_takes(void) { return g_takes; }
int plat_trial_lock_held(void) { return g_depth != 0; }
int plat_trial_marker_drops(void) { return g_marker; }

void plat_trial_on_hash(int n, void (*cb)(void *), void *arg)
{
    g_hook_n = n;
    g_hook_cb = cb;
    g_hook_arg = arg;
}

int TrialFs_Hash(const char *path, uint8_t out[32])
{
    PlatFile f;
    Sha256Ctx s;
    uint8_t buf[256];
    uint64_t off = 0;
    size_t got = 0;
    int rc;
    plat_mem_nolock("TrialFs_Hash");
    rc = plat_fs_open(path, PLAT_O_READ, &f);
    if (rc != PLAT_OK) {
        return rc == PLAT_E_NOENT ? TRIAL_FS_NOENT : TRIAL_FS_ERR;
    }
    sha256_init(&s);
    do {
        rc = plat_fs_read(f, off, buf, sizeof buf, &got);
        if (rc != PLAT_OK) {
            (void)plat_fs_close(f);
            return TRIAL_FS_ERR;
        }
        (void)sha256_update(&s, buf, got);
        off += got;
        if (g_hook_n > 0 && --g_hook_n == 0 && g_hook_cb != NULL) { /* once, in the middle of the file */
            void (*cb)(void *) = g_hook_cb;
            g_hook_cb = NULL;
            cb(g_hook_arg);
        }
    } while (got != 0);
    (void)plat_fs_close(f);
    (void)sha256_final(&s, out);
    return TRIAL_FS_OK;
}

int TrialFs_Read(const char *path, uint8_t *buf, size_t cap, size_t *len)
{
    uint8_t tmp[1024];
    size_t n = 0;
    plat_mem_nolock("TrialFs_Read");
    if (!plat_mem_exists(path)) {
        return TRIAL_FS_NOENT;
    }
    if (!plat_mem_get(path, tmp, sizeof tmp, &n) || n > cap) {
        return TRIAL_FS_ERR;
    }
    memcpy(buf, tmp, n);
    *len = n;
    return TRIAL_FS_OK;
}

static int g_refuse_writes;
void plat_trial_refuse_writes(int on)
{
    g_refuse_writes = on;
}

int TrialFs_Write(const char *path, const uint8_t *data, size_t len)
{
    PlatFile f;
    if (g_refuse_writes) {
        return TRIAL_FS_ERR;
    }
    if (plat_fs_open(path, PLAT_O_RDWR | PLAT_O_CREATE, &f) != PLAT_OK) {
        return TRIAL_FS_ERR;
    }
    if (plat_fs_write(f, 0, data, len) != PLAT_OK) {
        (void)plat_fs_close(f);
        return TRIAL_FS_ERR;
    }
    return plat_fs_close(f) == PLAT_OK ? TRIAL_FS_OK : TRIAL_FS_ERR;
}

int TrialFs_Rename(const char *from, const char *to)
{
    return plat_fs_rename(from, to) == PLAT_OK ? TRIAL_FS_OK : TRIAL_FS_ERR;
}

int TrialFs_Del(const char *path)
{
    int rc = plat_fs_delete(path);
    return rc == PLAT_OK ? TRIAL_FS_OK : (rc == PLAT_E_NOENT ? TRIAL_FS_NOENT : TRIAL_FS_ERR);
}

int TrialFs_Reboot(void)
{
    g_reboots++;
    return g_reboot_ret;
}

void TrialFs_MarkerDrop(void) { g_marker++; }

void TrialFs_Lock(void)
{
#ifdef MCP_HOST_THREADS
    (void)pthread_mutex_lock(&g_tlock);
#endif
    g_depth++;
    g_takes++;
}

void TrialFs_Unlock(void)
{
    g_depth--;
#ifdef MCP_HOST_THREADS
    (void)pthread_mutex_unlock(&g_tlock);
#endif
}
#endif /* MCP_AUTO_UPDATE */

/* SPDX-License-Identifier: GPL-3.0-or-later
 * In-memory implementation of src/core/plat.h for the host tests. Host only: uses malloc. */
#include "plat_mem.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef MCP_HOST_THREADS
#include <pthread.h>
#endif

#include "../src/core/plat.h"

/* ---- plat_lock (B1): one non-recursive process-wide lock. A real mutex only in the threaded build (make tsan); in the
 * normal build the tests run both "threads" in one, so it is a depth counter. Either way a thread that calls any other
 * plat_* function while holding it (except plat_now_ms) is a contract break and ends the test run. ---- */
#ifdef MCP_HOST_THREADS
static pthread_mutex_t g_lock = PTHREAD_MUTEX_INITIALIZER;
#endif
static _Thread_local int t_lock_depth;
static long g_lock_takes;

void plat_lock(void)
{
    if (t_lock_depth != 0) {
        fprintf(stderr, "plat_lock: taken twice by one thread (the lock is not recursive)\n");
        abort();
    }
#ifdef MCP_HOST_THREADS
    (void)pthread_mutex_lock(&g_lock);
#endif
    t_lock_depth = 1;
    g_lock_takes++;
}

static long g_uhook_n;
static void (*g_uhook_cb)(void *);
static void *g_uhook_arg;

void plat_mem_on_unlock(long n, void (*cb)(void *), void *arg)
{
    g_uhook_n = n;
    g_uhook_cb = cb;
    g_uhook_arg = arg;
}

void plat_unlock(void)
{
    if (t_lock_depth != 1) {
        fprintf(stderr, "plat_unlock: not held by this thread\n");
        abort();
    }
    t_lock_depth = 0;
#ifdef MCP_HOST_THREADS
    (void)pthread_mutex_unlock(&g_lock);
#endif
    if (g_uhook_cb != NULL && --g_uhook_n <= 0) { /* R-S3: the other thread's moment, right after the lock was released */
        void (*cb)(void *) = g_uhook_cb;
        g_uhook_cb = NULL;
        cb(g_uhook_arg);
    }
}

int plat_mem_lock_held(void) { return t_lock_depth; }
long plat_mem_lock_takes(void) { return g_lock_takes; }

/* Called at the top of every plat_* call except plat_now_ms: holding the lock across it is a contract break. */
void plat_mem_nolock(const char *what)
{
    if (t_lock_depth != 0) {
        fprintf(stderr, "plat_lock held across %s (plat.h contract)\n", what);
        abort();
    }
}

/* ---- the FS-write hook (B1 test): runs a callback inside the Nth plat_fs_write from now ---- */
static long g_hook_n;
static PlatMemHook g_hook_cb;
static void *g_hook_arg;

void plat_mem_on_write(long n, PlatMemHook cb, void *arg)
{
    g_hook_n = n;
    g_hook_cb = cb;
    g_hook_arg = arg;
}

#define MAX_NODES 400
#define MAX_HANDLES 8
#define MAX_FILE (96u * 1024u * 1024u)

typedef struct {
    int used;
    int is_dir;
    char path[PLAT_PATH_MAX + 1u];
    uint8_t *data; /* durable bytes */
    size_t len;
    uint64_t mtime;
} Node;

typedef struct {
    int used;
    int node;
    int writable;
    uint8_t *vol; /* the handle's view: durable bytes plus unflushed writes */
    size_t len;
    size_t cap; /* allocated bytes of vol (geometric growth) */
} Handle;

static Node g_nodes[MAX_NODES];
static Handle g_handles[MAX_HANDLES];
static long g_calls;
static long g_fail_after = -1;
static long g_fail_once = -1;
static long g_tear = -1;      /* the next write persists only this many bytes, then fails */
static uint64_t g_clock = 1000; /* each durable change stamps the node with the next tick */
static uint64_t g_free_bytes = 1024ull * 1024ull * 1024ull;
static uint64_t g_total_bytes = 4ull * 1024ull * 1024ull * 1024ull;

static unsigned char fold(unsigned char c) { return (c >= 'A' && c <= 'Z') ? (unsigned char)(c + 32) : c; }

static int eq(const char *a, const char *b)
{
    size_t i = 0;
    for (; a[i] != '\0' && b[i] != '\0'; i++) {
        if (fold((unsigned char)a[i]) != fold((unsigned char)b[i])) {
            return 0;
        }
    }
    return a[i] == b[i];
}

static int find(const char *path)
{
    for (int i = 0; i < MAX_NODES; i++) {
        if (g_nodes[i].used && eq(g_nodes[i].path, path)) {
            return i;
        }
    }
    return -1;
}

static int valid_path(const char *p) { return p != NULL && p[0] == '/' && strlen(p) <= PLAT_PATH_MAX; }

/* 1 when the folder holding path exists (the root always does). */
static int parent_exists(const char *path)
{
    char buf[PLAT_PATH_MAX + 1u];
    strcpy(buf, path);
    char *slash = strrchr(buf, '/');
    if (slash == buf) {
        return 1;
    }
    *slash = '\0';
    int n = find(buf);
    return n >= 0 && g_nodes[n].is_dir;
}

static int has_children(const char *dir)
{
    size_t n = strlen(dir);
    for (int i = 0; i < MAX_NODES; i++) {
        if (g_nodes[i].used && strlen(g_nodes[i].path) > n && g_nodes[i].path[n] == '/') {
            size_t j = 0;
            while (j < n && fold((unsigned char)g_nodes[i].path[j]) == fold((unsigned char)dir[j])) {
                j++;
            }
            if (j == n) {
                return 1;
            }
        }
    }
    return 0;
}

static int new_node(const char *path, int is_dir)
{
    for (int i = 0; i < MAX_NODES; i++) {
        if (!g_nodes[i].used) {
            memset(&g_nodes[i], 0, sizeof g_nodes[i]);
            g_nodes[i].used = 1;
            g_nodes[i].is_dir = is_dir;
            g_nodes[i].mtime = ++g_clock;
            strcpy(g_nodes[i].path, path);
            return i;
        }
    }
    return -1;
}

static void free_node(int i)
{
    free(g_nodes[i].data);
    memset(&g_nodes[i], 0, sizeof g_nodes[i]);
}

/* Counts the call and says whether it must fail now. */
static int fails(void)
{
    plat_mem_nolock("an FS call");
    g_calls++;
    return (g_fail_after >= 0 && g_calls > g_fail_after) || (g_fail_once >= 0 && g_calls == g_fail_once + 1);
}

static Handle *handle_of(PlatFile f)
{
    return (f >= 0 && f < MAX_HANDLES && g_handles[f].used) ? &g_handles[f] : NULL;
}

static void drop_handle(Handle *h)
{
    free(h->vol);
    memset(h, 0, sizeof *h);
}

static int store(Handle *h)
{
    Node *n = &g_nodes[h->node];
    if (!n->used) {
        return PLAT_E_IO;
    }
    uint8_t *copy = malloc(h->len + 1u);
    if (copy == NULL) {
        return PLAT_E_IO;
    }
    memcpy(copy, h->vol, h->len);
    free(n->data);
    n->data = copy;
    n->len = h->len;
    n->mtime = ++g_clock;
    return PLAT_OK;
}

int plat_fs_open(const char *path, unsigned flags, PlatFile *out)
{
    if (fails()) {
        return PLAT_E_IO;
    }
    if (!valid_path(path) || out == NULL || (flags & (PLAT_O_READ | PLAT_O_RDWR)) == 0) {
        return PLAT_E_INVAL;
    }
    int n = find(path);
    if (n < 0) {
        if ((flags & PLAT_O_RDWR) == 0 || (flags & PLAT_O_CREATE) == 0 || !parent_exists(path)) {
            return PLAT_E_NOENT;
        }
        n = new_node(path, 0);
        if (n < 0) {
            return PLAT_E_NOSPC;
        }
    }
    if (g_nodes[n].is_dir) {
        return PLAT_E_ISDIR;
    }
    for (int i = 0; i < MAX_HANDLES; i++) {
        if (!g_handles[i].used) {
            g_handles[i].vol = malloc(g_nodes[n].len + 1u);
            if (g_handles[i].vol == NULL) {
                return PLAT_E_IO;
            }
            memcpy(g_handles[i].vol, g_nodes[n].data, g_nodes[n].len);
            g_handles[i].used = 1;
            g_handles[i].node = n;
            g_handles[i].writable = (flags & PLAT_O_RDWR) != 0;
            g_handles[i].len = g_nodes[n].len;
            *out = i;
            return PLAT_OK;
        }
    }
    return PLAT_E_NOSPC;
}

int plat_fs_read(PlatFile f, uint64_t off, void *buf, size_t len, size_t *got)
{
    if (fails()) {
        return PLAT_E_IO;
    }
    Handle *h = handle_of(f);
    if (h == NULL || (buf == NULL && len > 0) || got == NULL) {
        return PLAT_E_INVAL;
    }
    size_t n = 0;
    if (off < h->len) {
        n = ((uint64_t)(h->len - (size_t)off) < len) ? h->len - (size_t)off : len;
        memcpy(buf, h->vol + off, n);
    }
    *got = n;
    return PLAT_OK;
}

static int grow(Handle *h, size_t want)
{
    if (want > MAX_FILE) {
        return PLAT_E_NOSPC;
    }
    if (want > h->len) {
        if (want + 1u > h->cap) {
            size_t nc = h->cap < 4096u ? 4096u : h->cap;
            uint8_t *p;
            while (nc < want + 1u) {
                nc *= 2u;
            }
            p = realloc(h->vol, nc);
            if (p == NULL) {
                return PLAT_E_IO;
            }
            h->vol = p;
            h->cap = nc;
        }
        memset(h->vol + h->len, 0, want - h->len);
        h->len = want;
    }
    return PLAT_OK;
}

#define WLOG_MAX 4096
static struct {
    char path[PLAT_PATH_MAX + 1u];
    size_t len;
    uint64_t off;
} g_wlog[WLOG_MAX];
static long long g_fw_at = -1;   /* the write to a *.mcp-part file that crosses this many part-file bytes (counted since arming) fails */
static uint64_t g_fw_total;
static long g_wlog_n;

void plat_mem_wlog_clear(void) { g_wlog_n = 0; }
long plat_mem_wlog_count(void) { return g_wlog_n; }
size_t plat_mem_wlog_len(long i) { return (i >= 0 && i < g_wlog_n && i < WLOG_MAX) ? g_wlog[i].len : 0u; }
uint64_t plat_mem_wlog_off(long i) { return (i >= 0 && i < g_wlog_n && i < WLOG_MAX) ? g_wlog[i].off : 0u; }
void plat_mem_fail_write_at(long long byte)
{
    g_fw_at = byte;
    g_fw_total = 0u;
}
const char *plat_mem_wlog_path(long i) { return (i >= 0 && i < g_wlog_n && i < WLOG_MAX) ? g_wlog[i].path : ""; }

static int is_part_path(const char *p)
{
    size_t n = strlen(p);
    return n >= 9u && strcmp(p + n - 9u, ".mcp-part") == 0;
}

int plat_fs_write(PlatFile f, uint64_t off, const void *buf, size_t len)
{
    if (g_hook_cb != NULL && --g_hook_n <= 0) {
        PlatMemHook cb = g_hook_cb;
        g_hook_cb = NULL;
        cb(g_hook_arg); /* the other thread's moment: no lock is held here */
    }
    if (fails()) {
        return PLAT_E_IO;
    }
    Handle *h = handle_of(f);
    if (g_fw_at >= 0 && h != NULL && is_part_path(g_nodes[h->node].path)) { /* R-N4: only writes to *.mcp-part count */
        if ((uint64_t)g_fw_at >= g_fw_total && (uint64_t)g_fw_at < g_fw_total + len) {
            return PLAT_E_IO; /* the write that crosses the chosen byte fails and has no effect */
        }
        g_fw_total += len;
    }
    if (h == NULL || !h->writable || (buf == NULL && len > 0) || off > MAX_FILE) {
        return PLAT_E_INVAL;
    }
    if (g_tear >= 0 && (size_t)g_tear < len) { /* a torn write: k bytes reach the card, then the call fails */
        size_t k = (size_t)g_tear;
        g_tear = -1;
        int trc = grow(h, (size_t)off + k);
        if (trc == PLAT_OK) {
            memcpy(h->vol + off, buf, k);
            trc = store(h);
        }
        return (trc == PLAT_OK) ? PLAT_E_IO : trc;
    }
    int rc = grow(h, (size_t)off + len);
    if (rc == PLAT_OK && len > 0) {
        memcpy(h->vol + off, buf, len);
    }
    if (rc == PLAT_OK && g_wlog_n < WLOG_MAX) {
        strncpy(g_wlog[g_wlog_n].path, g_nodes[h->node].path, PLAT_PATH_MAX);
        g_wlog[g_wlog_n].path[PLAT_PATH_MAX] = '\0';
        g_wlog[g_wlog_n].len = len;
        g_wlog[g_wlog_n].off = off;
        g_wlog_n++;
    }
    return rc;
}

int plat_fs_flush(PlatFile f)
{
    if (fails()) {
        return PLAT_E_IO;
    }
    Handle *h = handle_of(f);
    if (h == NULL) {
        return PLAT_E_INVAL;
    }
    return h->writable ? store(h) : PLAT_OK;
}

int plat_fs_set_size(PlatFile f, uint64_t size)
{
    if (fails()) {
        return PLAT_E_IO;
    }
    Handle *h = handle_of(f);
    if (h == NULL || !h->writable || size > MAX_FILE) {
        return PLAT_E_INVAL;
    }
    if (size < h->len) {
        h->len = (size_t)size;
        return PLAT_OK;
    }
    return grow(h, (size_t)size);
}

int plat_fs_close(PlatFile f)
{
    if (fails()) {
        Handle *dead = handle_of(f);
        if (dead != NULL) {
            drop_handle(dead); /* the handle is dead; unflushed bytes are lost */
        }
        return PLAT_E_IO;
    }
    Handle *h = handle_of(f);
    if (h == NULL) {
        return PLAT_E_INVAL;
    }
    int rc = h->writable ? store(h) : PLAT_OK;
    drop_handle(h);
    return rc;
}

int plat_fs_delete(const char *path)
{
    if (fails()) {
        return PLAT_E_IO;
    }
    if (!valid_path(path)) {
        return PLAT_E_INVAL;
    }
    int n = find(path);
    if (n < 0) {
        return PLAT_E_NOENT;
    }
    if (g_nodes[n].is_dir && has_children(g_nodes[n].path)) {
        return PLAT_E_NOTEMPTY;
    }
    free_node(n);
    return PLAT_OK;
}

int plat_fs_rename(const char *from, const char *to)
{
    if (fails()) {
        return PLAT_E_IO;
    }
    if (!valid_path(from) || !valid_path(to)) {
        return PLAT_E_INVAL;
    }
    int n = find(from);
    if (n < 0) {
        return PLAT_E_NOENT;
    }
    if (find(to) >= 0) {
        return PLAT_E_EXIST; /* never replaces */
    }
    if (!parent_exists(to)) {
        return PLAT_E_NOENT;
    }
    if (g_nodes[n].is_dir && has_children(g_nodes[n].path)) {
        return PLAT_E_INVAL;
    }
    strcpy(g_nodes[n].path, to);
    return PLAT_OK;
}

int plat_fs_stat(const char *path, PlatStat *out)
{
    if (fails()) {
        return PLAT_E_IO;
    }
    if (!valid_path(path) || out == NULL) {
        return PLAT_E_INVAL;
    }
    if (path[1] == '\0') {
        out->is_dir = 1;
        out->size = 0;
        out->mtime = 0;
        return PLAT_OK;
    }
    int n = find(path);
    if (n < 0) {
        return PLAT_E_NOENT;
    }
    out->is_dir = g_nodes[n].is_dir;
    out->size = g_nodes[n].is_dir ? 0u : g_nodes[n].len;
    out->mtime = g_nodes[n].mtime;
    return PLAT_OK;
}

int plat_fs_mkdir(const char *path)
{
    if (fails()) {
        return PLAT_E_IO;
    }
    if (!valid_path(path) || path[1] == '\0') {
        return PLAT_E_INVAL;
    }
    if (find(path) >= 0) {
        return PLAT_E_EXIST;
    }
    if (!parent_exists(path)) {
        return PLAT_E_NOENT;
    }
    return (new_node(path, 1) < 0) ? PLAT_E_NOSPC : PLAT_OK;
}

int plat_fs_list(const char *dir, uint32_t index, PlatDirEnt *out)
{
    if (fails()) {
        return PLAT_E_IO;
    }
    if (!valid_path(dir) || out == NULL) {
        return PLAT_E_INVAL;
    }
    size_t dn = (dir[1] == '\0') ? 0u : strlen(dir);
    uint32_t seen = 0;
    for (int i = 0; i < MAX_NODES; i++) {
        const char *p = g_nodes[i].path;
        if (!g_nodes[i].used || strlen(p) <= dn + 1u || p[dn] != '/' || strchr(p + dn + 1u, '/') != NULL) {
            continue;
        }
        char head[PLAT_PATH_MAX + 1u];
        memcpy(head, p, dn);
        head[dn] = '\0';
        if (dn > 0 && !eq(head, dir)) {
            continue;
        }
        if (seen++ == index) {
            strcpy(out->name, p + dn + 1u);
            out->is_dir = g_nodes[i].is_dir;
            out->size = g_nodes[i].len;
            out->mtime = g_nodes[i].mtime;
            return 1;
        }
    }
    return 0;
}

int plat_fs_free_space(uint64_t *free_bytes, uint64_t *total_bytes)
{
    if (fails()) {
        return PLAT_E_IO;
    }
    if (free_bytes == NULL || total_bytes == NULL) {
        return PLAT_E_INVAL;
    }
    *free_bytes = g_free_bytes;
    *total_bytes = g_total_bytes;
    return PLAT_OK;
}

/* ---- test controls ---- */

void plat_mem_reset(void)
{
    for (int i = 0; i < MAX_HANDLES; i++) {
        drop_handle(&g_handles[i]);
    }
    for (int i = 0; i < MAX_NODES; i++) {
        if (g_nodes[i].used) {
            free_node(i);
        }
    }
    g_calls = 0;
    g_wlog_n = 0;
    g_fw_at = -1;
    g_fw_total = 0u;
    g_hook_cb = NULL;
    g_uhook_cb = NULL;
    g_fail_after = -1;
    g_fail_once = -1;
    g_tear = -1;
    g_clock = 1000;
    g_free_bytes = 1024ull * 1024ull * 1024ull;
    g_total_bytes = 4ull * 1024ull * 1024ull * 1024ull;
}

void plat_mem_mkdirs(const char *path)
{
    char buf[PLAT_PATH_MAX + 1u];
    strcpy(buf, path);
    for (char *p = buf + 1; ; p++) {
        if (*p == '/' || *p == '\0') {
            char keep = *p;
            *p = '\0';
            if (find(buf) < 0) {
                (void)new_node(buf, 1);
            }
            *p = keep;
            if (keep == '\0') {
                break;
            }
        }
    }
}

void plat_mem_put(const char *path, const void *data, size_t len)
{
    char dir[PLAT_PATH_MAX + 1u];
    strcpy(dir, path);
    char *slash = strrchr(dir, '/');
    if (slash != dir) {
        *slash = '\0';
        plat_mem_mkdirs(dir);
    }
    int n = find(path);
    if (n < 0) {
        n = new_node(path, 0);
    }
    free(g_nodes[n].data);
    g_nodes[n].data = malloc(len + 1u);
    memcpy(g_nodes[n].data, data, len);
    g_nodes[n].len = len;
}

int plat_mem_get(const char *path, uint8_t *buf, size_t cap, size_t *len)
{
    int n = find(path);
    if (n < 0 || g_nodes[n].is_dir) {
        return 0;
    }
    *len = g_nodes[n].len;
    memcpy(buf, g_nodes[n].data, (g_nodes[n].len < cap) ? g_nodes[n].len : cap);
    return 1;
}

int plat_mem_exists(const char *path) { return find(path) >= 0; }

size_t plat_mem_node_count(void)
{
    size_t c = 0;
    for (int i = 0; i < MAX_NODES; i++) {
        c += (size_t)g_nodes[i].used;
    }
    return c;
}

static int g_stop_word; /* m2: the host's "console going off" word, answered to fsseq_stop_now */
void plat_mem_set_stop(int on) { g_stop_word = on; }
int fsseq_stop_now(void) { return g_stop_word; }

void plat_mem_fail_after(long n) { g_fail_after = n; }
void plat_mem_fail_once(long n) { g_fail_once = n; }
void plat_mem_tear_next_write(long k) { g_tear = k; }
void plat_mem_set_space(uint64_t free_bytes, uint64_t total_bytes)
{
    g_free_bytes = free_bytes;
    g_total_bytes = total_bytes;
}
int plat_mem_set_mtime(const char *path, uint64_t t)
{
    int n = find(path);
    if (n < 0) {
        return 0;
    }
    g_nodes[n].mtime = t;
    return 1;
}
long plat_mem_calls(void) { return g_calls; }

void plat_mem_power_back(void)
{
    for (int i = 0; i < MAX_HANDLES; i++) {
        drop_handle(&g_handles[i]);
    }
    g_calls = 0;
    g_fail_after = -1;
    g_fail_once = -1;
    g_tear = -1;
}

int plat_mem_open_handles(void)
{
    int c = 0;
    for (int i = 0; i < MAX_HANDLES; i++) {
        c += g_handles[i].used;
    }
    return c;
}

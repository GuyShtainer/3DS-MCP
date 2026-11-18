/*
*   This file is part of Rosalina-MCP, a modified version of Luma3DS v13.4.
*   Copyright (C) 2026 Guy Shtainer
*
*   SPDX-License-Identifier: GPL-3.0-or-later
*
*   Additional Terms 7.b and 7.c of GPLv3 apply to the Luma3DS files this file is built with: this is a
*   modified version, marked as different from the original in the menu title.
*/

/* Debug-only hardware probes (PLAN section 14, rows H0-6 to H0-9 and H0-11). Built only with -DMCP_DEBUG.
 *
 * The page starts a probe on a background thread and closes the menu; the probe waits until the menu is shut, runs,
 * appends its lines to /3ds-mcp/link/probe.log and keeps the same text in memory. Port 4961 serves that text and the
 * network tests to tools/rosalina_probe.py on the Mac (one command byte per connection):
 *   H hello   L log   S console sends 4 MB   R console receives 4 MB   F console receives 16 MB into probe.bin,
 *   reads it back, hashes it and sends "sha256=<hex> bytes=<n>" back on the F connection
 *   T <1|2|3> send to a peer that stopped reading, by line 1, 2 or 3 of PLAN section 2.5 (line 1 is socFcntl, patch
 *   P10: O_NONBLOCK, then unguarded sends)
 *   U unguarded MSG_DONTWAIT sends to that stalled peer (a call may block; it logs before the first call)
 *
 * Rules kept: no heap (static buffers and stacks); every socket call is preceded by a zero-timeout socPoll and the
 * waiting is a sleep outside soc (PLAN section 2.5); every loop has a cap; every service call runs in its own
 * thread with a one second join limit, so a hanging service shows as "timeout" and never stops the probe. */

#include <3ds.h>

#ifdef MCP_DEBUG

#include <string.h>
#include <stdarg.h>
#include <sys/socket.h>
#include <netinet/in.h>
#include <arpa/inet.h>
#include <poll.h>
#include "csvc.h"
#include "fmt.h"
#include "ifile.h"
#include "menu.h"
#include "minisoc.h"
#include "MyThread.h"
#include "sha256.h"

#define PROBE_PORT 4961
#define PROBE_DIR_A "/3ds-mcp"
#define PROBE_DIR_B "/3ds-mcp/link"
#define PROBE_LOG_PATH "/3ds-mcp/link/probe.log"
#define PROBE_BIN_PATH "/3ds-mcp/link/probe.bin"

#define LOG_SIZE 0x2000u
#define LINE_SIZE 256u
#define IO_SIZE 0x4000u
#define SEND_CHUNK 0x2000u
#define SUB_STACK 0x1000u
#define SUB_SLOTS 11u
#define PROBE_STACK 0x4000u
#define SERVER_STACK 0x3000u
#define PROBE_PRIO 0x30
#define CORE_SYS 1
#define MB4 (4u * 1024u * 1024u)
#define MB16 (16u * 1024u * 1024u)
#define STALL_MS 5000u
#define MS_TICKS (SYSCLOCK_ARM11 / 1000ull)
#define SLEEP_SHORT_NS 500000ll
#define LOOP_CAP 0x01000000u
#define UNGUARDED_MS 20000u
#define HOLD_FLOOR 0x100000u /* PLAN section 2.4: keep 1 MB of SYSTEM free */
/* PLAN section 2.3: the debug build adds about 112 KB of .bss. The probe's own statics come first; the dummy is what
 * is left of the 112 KB. build.sh --debug records the real .bss in MANIFEST-debug.json. */
#define PROBE_STATICS (LOG_SIZE + IO_SIZE + PROBE_STACK + SERVER_STACK + SUB_SLOTS * SUB_STACK)
#define DUMMY_SIZE (112u * 1024u - PROBE_STATICS)
_Static_assert(DUMMY_SIZE >= 4096u && DUMMY_SIZE <= 112u * 1024u, "the dummy must fill the rest of 112 KB");
_Static_assert(LOG_SIZE + 64u <= IO_SIZE, "the log is copied into g_io to be sent");

typedef struct {
    const char *name;
    const char *row;
    void (*run)(void);
} ProbeDef;

/* ---- static memory: the 112 KB dummy of PLAN section 2.3, the log, the stacks, one I/O buffer ---- */
static volatile u8 g_dummy[DUMMY_SIZE];
static char g_log[LOG_SIZE];
static volatile u32 g_log_len;
static bool g_log_truncated; /* the oldest lines were dropped */
static LightLock g_log_lock;
static bool g_first_write_done;
static bool g_inited;
static u8 CTR_ALIGN(8) g_io[IO_SIZE];
static u8 CTR_ALIGN(8) g_probe_stack[PROBE_STACK];
static u8 CTR_ALIGN(8) g_server_stack[SERVER_STACK];
static u8 CTR_ALIGN(8) g_sub_stack[SUB_SLOTS][SUB_STACK];
static bool g_slot_leaked[SUB_SLOTS];
static bool g_soc_ref; /* this probe holds one miniSocInit reference */
static MyThread g_probe_thread;
static MyThread g_server_thread;
static MyThread g_sub_thread[SUB_SLOTS];
static volatile u32 g_busy;
static volatile u32 g_current;
static bool g_server_up;

/* ---- time ---- */
static u32 elapsed_ms(u64 since)
{
    return (u32)((svcGetSystemTick() - since) / MS_TICKS);
}

static u32 elapsed_us(u64 since)
{
    return (u32)(((svcGetSystemTick() - since) * 1000ull) / MS_TICKS);
}

static u32 kbps(u32 bytes, u32 ms)
{
    return ms == 0 ? 0 : (u32)(((u64)bytes * 1000ull) / ((u64)ms * 1024ull));
}

/* ---- SD ---- */
static Result sd_open(IFile *file, const char *path, u32 flags)
{
    return IFile_Open(file, ARCHIVE_SDMC, fsMakePath(PATH_EMPTY, ""), fsMakePath(PATH_ASCII, path), flags);
}

static void sd_make_dirs(void)
{
    static const char *const dirs[2] = {PROBE_DIR_A, PROBE_DIR_B};
    FS_Archive archive;
    if (R_FAILED(FSUSER_OpenArchive(&archive, ARCHIVE_SDMC, fsMakePath(PATH_EMPTY, ""))))
        return;
    for (u32 i = 0; i < 2; i++)
        (void)FSUSER_CreateDirectory(archive, fsMakePath(PATH_ASCII, dirs[i]), 0); /* "exists" is fine */
    (void)FSUSER_CloseArchive(archive);
}

static Result sd_append(const char *path, const char *data, u32 len)
{
    IFile file = {0};
    u64 size = 0;
    u64 total = 0;
    Result res = sd_open(&file, path, FS_OPEN_WRITE | FS_OPEN_CREATE);
    if (R_FAILED(res))
        return res;
    res = IFile_GetSize(&file, &size);
    if (R_SUCCEEDED(res))
    {
        file.pos = size;
        res = IFile_Write(&file, &total, data, len, FS_WRITE_FLUSH);
    }
    Result closed = IFile_Close(&file);
    return R_FAILED(res) ? res : closed;
}

/* ---- the log: memory first, then the SD card; the first SD write after a boot is timed (H0-9) ---- */
/* Called with g_log_lock held. When the memory log is full the oldest whole lines go, never the newest ones; the L
 * command then starts with "truncated=1". The SD file keeps everything. */
static void log_store(const char *line, u32 len)
{
    u32 used = g_log_len;
    if (len > LOG_SIZE)
        return;
    if (used + len > LOG_SIZE)
    {
        u32 need = used + len - LOG_SIZE;
        u32 cut = 0;
        while (cut < need && cut < used)
        {
            while (cut < used && g_log[cut] != '\n')
                cut++;
            if (cut < used)
                cut++; /* the newline belongs to the dropped line */
        }
        memmove(g_log, g_log + cut, used - cut);
        used -= cut;
        g_log_truncated = true;
    }
    memcpy(g_log + used, line, len);
    g_log_len = used + len;
}

static void log_to_sd(const char *line, u32 len)
{
    char note[96];
    u64 t0 = svcGetSystemTick();
    if (!g_first_write_done)
        sd_make_dirs();
    Result res = sd_append(PROBE_LOG_PATH, line, len);
    if (!g_first_write_done)
    {
        g_first_write_done = true;
        u32 n = (u32)sprintf(note, "H0-9 sd first_write_ms=%lu res=0x%08lx\n", (unsigned long)elapsed_ms(t0), (unsigned long)res);
        log_store(note, n);
        (void)sd_append(PROBE_LOG_PATH, note, n);
    }
}

static void plog(const char *fmt, ...)
{
    char line[LINE_SIZE];
    va_list args;
    if (fmt == NULL)
        return;
    va_start(args, fmt);
    int n = vsprintf(line, fmt, args);
    va_end(args);
    if (n < 0 || (u32)n > LINE_SIZE - 2u)
        return; /* a line that long would already have overrun the buffer; the formats below are all short */
    line[n++] = '\n';
    line[n] = '\0';
    LightLock_Lock(&g_log_lock);
    log_store(line, (u32)n);
    log_to_sd(line, (u32)n);
    LightLock_Unlock(&g_log_lock);
}

/* ---- sub-threads: one slot per thread; a slot whose thread did not finish is never reused ---- */
static s32 slot_take(void)
{
    for (u32 i = 0; i < SUB_SLOTS; i++)
        if (!g_slot_leaked[i] && g_sub_thread[i].handle == 0)
            return (s32)i;
    return -1;
}

/* Run body on its own thread and wait up to limit_ms. Returns 0 finished, -1 not created, -2 timed out.
 * Only a wait result of exactly 0 means the thread ended (0x09401BFE, the kernel's timeout code, is not negative, so
 * R_FAILED would call it success): then the handle is closed and the slot is free again. On any other result the
 * thread may still be running on its stack, so the slot is marked leaked, never reused, and its handle is kept. */
static int run_limited(void (*body)(void), u32 limit_ms, u32 *took_ms, Result *create_res, Result *wait_res)
{
    s32 slot = slot_take();
    u64 t0 = svcGetSystemTick();
    if (body == NULL || slot < 0)
        return -1;
    Result res = MyThread_Create(&g_sub_thread[slot], body, g_sub_stack[slot], SUB_STACK, PROBE_PRIO, CORE_SYS);
    if (create_res != NULL)
        *create_res = res;
    if (R_FAILED(res))
        return -1;
    res = svcWaitSynchronization(g_sub_thread[slot].handle, (s64)limit_ms * 1000000ll);
    if (took_ms != NULL)
        *took_ms = elapsed_ms(t0);
    if (wait_res != NULL)
        *wait_res = res;
    if (res != 0)
    {
        g_slot_leaked[slot] = true;
        return -2;
    }
    (void)svcCloseHandle(g_sub_thread[slot].handle);
    g_sub_thread[slot].handle = 0;
    return 0;
}

static const char *run_word(int rc)
{
    return rc == 0 ? "ok" : (rc == -2 ? "timeout" : "not_started");
}

/* ---- row H0-6: free bytes of the three regions, with and without the 384 KB socket block ---- */
static void log_regions(const char *when)
{
    plog("H0-6 mem when=%s net=%d APP free=%lu used=%lu size=%lu SYS free=%lu used=%lu size=%lu BASE free=%lu used=%lu size=%lu",
         when, miniSocEnabled ? 1 : 0,
         (unsigned long)osGetMemRegionFree(MEMREGION_APPLICATION), (unsigned long)osGetMemRegionUsed(MEMREGION_APPLICATION),
         (unsigned long)osGetMemRegionSize(MEMREGION_APPLICATION),
         (unsigned long)osGetMemRegionFree(MEMREGION_SYSTEM), (unsigned long)osGetMemRegionUsed(MEMREGION_SYSTEM),
         (unsigned long)osGetMemRegionSize(MEMREGION_SYSTEM),
         (unsigned long)osGetMemRegionFree(MEMREGION_BASE), (unsigned long)osGetMemRegionUsed(MEMREGION_BASE),
         (unsigned long)osGetMemRegionSize(MEMREGION_BASE));
}

static u32 dummy_touch(void)
{
    u32 sum = 0;
    for (u32 i = 0; i < DUMMY_SIZE; i += 4096u)
    {
        g_dummy[i] = (u8)(i >> 12);
        sum += g_dummy[i];
    }
    return sum;
}

/* The probe always takes its own reference: miniSocInit is refcounted and returns 0 when the soc is already up for
 * input redirection or the debugger. Without it, stopping those by hand would shut the soc under the 4961 server. */
static bool net_up(void)
{
    if (!g_soc_ref)
    {
        bool was_enabled = miniSocEnabled;
        Result res = miniSocInit();
        g_soc_ref = R_SUCCEEDED(res);
        plog("H0-9 net miniSocInit res=0x%08lx was_enabled=%d enabled=%d", (unsigned long)res, was_enabled ? 1 : 0,
             miniSocEnabled ? 1 : 0);
    }
    return g_soc_ref && miniSocEnabled;
}

/* Gives back the reference net_up took, once. Only the server thread calls it, after its sockets are closed. */
static void net_down(void)
{
    if (g_soc_ref)
    {
        g_soc_ref = false;
        (void)miniSocExit();
    }
}

/* ---- the 4961 server ---- */
static int poll_one(int fd, short events)
{
    struct pollfd p;
    p.fd = fd;
    p.events = events;
    p.revents = 0;
    int r = socPoll(&p, 1, 0); /* zero timeout only: the wait is a sleep outside soc */
    if (r < 0)
        return -1;
    return r == 0 ? 0 : (int)p.revents;
}

/* Send len bytes of buf. 0 done, -1 error, -2 no progress for STALL_MS. Line 2 and 3 of PLAN section 2.5 together:
 * POLLOUT first, MSG_DONTWAIT on the send, at most SEND_CHUNK bytes per call. */
static int send_all(int fd, const u8 *buf, u32 len)
{
    u32 off = 0;
    u64 progress = svcGetSystemTick();
    for (u32 i = 0; i < LOOP_CAP && off < len; i++)
    {
        if (preTerminationRequested)
            return -1;
        int ev = poll_one(fd, POLLOUT);
        if (ev < 0 || (ev & (POLLERR | POLLHUP)))
            return -1;
        if (ev & POLLOUT)
        {
            u32 n = (len - off < SEND_CHUNK) ? (len - off) : SEND_CHUNK;
            int r = socSend(fd, buf + off, n, MSG_DONTWAIT);
            if (r > 0)
            {
                off += (u32)r;
                progress = svcGetSystemTick();
                continue;
            }
        }
        if (elapsed_ms(progress) > STALL_MS)
            return -2;
        svcSleepThread(SLEEP_SHORT_NS);
    }
    return off == len ? 0 : -2;
}

/* >0 bytes read, 0 nothing there yet, -1 error, -2 the peer closed. */
static int recv_some(int fd, u8 *buf, u32 len)
{
    int ev = poll_one(fd, POLLIN);
    if (ev < 0)
        return -1;
    if (!(ev & (POLLIN | POLLHUP | POLLERR)))
        return 0;
    int r = socRecv(fd, buf, len, 0);
    return r > 0 ? r : (r == 0 ? -2 : -1);
}

static void fill_pattern(void)
{
    for (u32 i = 0; i < IO_SIZE; i++)
        g_io[i] = (u8)(i * 31u + 7u);
}

static void cmd_send(int fd)
{
    u64 t0 = svcGetSystemTick();
    u32 sent = 0;
    int rc = 0;
    fill_pattern();
    while (rc == 0 && sent < MB4)
    {
        rc = send_all(fd, g_io, IO_SIZE);
        if (rc == 0)
            sent += IO_SIZE;
    }
    u32 ms = elapsed_ms(t0);
    plog("H0-9 net send4MB bytes=%lu ms=%lu kBps=%lu rc=%d", (unsigned long)sent, (unsigned long)ms, (unsigned long)kbps(sent, ms), rc);
}

/* Receive want bytes; if out is not NULL write them to it. Returns 0, or a negative code as recv_some. */
static int recv_total(int fd, u32 want, IFile *out, u32 *got, u32 *first_write_ms)
{
    u64 progress = svcGetSystemTick();
    bool first = true;
    *got = 0;
    for (u32 i = 0; i < LOOP_CAP && *got < want; i++)
    {
        if (preTerminationRequested)
            return -5;
        u32 room = (want - *got < IO_SIZE) ? (want - *got) : IO_SIZE;
        int r = recv_some(fd, g_io, room);
        if (r > 0)
        {
            u64 total = 0;
            u64 w0 = svcGetSystemTick();
            if (out != NULL && R_FAILED(IFile_Write(out, &total, g_io, (u32)r, 0)))
                return -3;
            if (out != NULL && first && first_write_ms != NULL)
                *first_write_ms = elapsed_ms(w0);
            first = false;
            *got += (u32)r;
            progress = svcGetSystemTick();
            continue;
        }
        if (r < 0)
            return r;
        if (elapsed_ms(progress) > STALL_MS)
            return -4;
        svcSleepThread(SLEEP_SHORT_NS);
    }
    return 0;
}

static void cmd_recv(int fd)
{
    u64 t0 = svcGetSystemTick();
    u32 got = 0;
    int rc = recv_total(fd, MB4, NULL, &got, NULL);
    u32 ms = elapsed_ms(t0);
    plog("H0-9 net recv4MB bytes=%lu ms=%lu kBps=%lu rc=%d", (unsigned long)got, (unsigned long)ms, (unsigned long)kbps(got, ms), rc);
}

static void hex_digest(const u8 *d, char out[65])
{
    static const char digits[] = "0123456789abcdef";
    for (u32 i = 0; i < SHA256_DIGEST_LEN; i++)
    {
        out[i * 2u] = digits[d[i] >> 4];
        out[i * 2u + 1u] = digits[d[i] & 15u];
    }
    out[64] = '\0';
}

/* Read probe.bin back in IO_SIZE blocks and hash it. Returns the file size read, or 0 on a failure. */
static u32 readback_hash(char hex[65], u32 *ms)
{
    IFile file = {0};
    Sha256Ctx ctx;
    u8 digest[SHA256_DIGEST_LEN];
    u64 t0 = svcGetSystemTick();
    u32 total = 0;
    hex[0] = '\0';
    if (R_FAILED(sd_open(&file, PROBE_BIN_PATH, FS_OPEN_READ)))
        return 0;
    sha256_init(&ctx);
    for (u32 i = 0; i < LOOP_CAP; i++)
    {
        u64 got = 0;
        if (R_FAILED(IFile_Read(&file, &got, g_io, IO_SIZE)) || got == 0)
            break;
        (void)sha256_update(&ctx, g_io, (size_t)got);
        total += (u32)got;
    }
    (void)IFile_Close(&file);
    (void)sha256_final(&ctx, digest);
    hex_digest(digest, hex);
    *ms = elapsed_ms(t0);
    return total;
}

/* Reply on the F connection: the Mac compares this hash, not the log (which can be full or stale). */
static void file_reply(int fd, const char *hex, u32 bytes, const char *note)
{
    char reply[128];
    int n = sprintf(reply, "sha256=%s bytes=%lu%s\n", hex, (unsigned long)bytes, note);
    if (n > 0)
        (void)send_all(fd, (const u8 *)reply, (u32)n);
}

static void cmd_file(int fd)
{
    IFile file = {0};
    char hex[65];
    u32 got = 0;
    u32 first_ms = 0;
    u32 rb_ms = 0;
    u64 t0 = svcGetSystemTick();
    hex[0] = '\0';
    Result res = sd_open(&file, PROBE_BIN_PATH, FS_OPEN_WRITE | FS_OPEN_CREATE);
    Result sized = R_SUCCEEDED(res) ? IFile_SetSize(&file, 0) : res;
    if (R_FAILED(res) || R_FAILED(sized))
    {
        plog("H0-9 net file16MB open_failed open=0x%08lx setsize=0x%08lx", (unsigned long)res, (unsigned long)sized);
        if (R_SUCCEEDED(res))
            (void)IFile_Close(&file); /* only a file that did open is closed */
        file_reply(fd, hex, 0, " error=open_failed");
        return;
    }
    plog("H0-9 net file16MB opened setsize=0x%08lx", (unsigned long)sized);
    int rc = recv_total(fd, MB16, &file, &got, &first_ms);
    Result flushed = IFile_Flush(&file);
    (void)IFile_Close(&file);
    u32 ms = elapsed_ms(t0);
    plog("H0-9 net file16MB bytes=%lu ms=%lu kBps=%lu first_write_ms=%lu flush=0x%08lx rc=%d",
         (unsigned long)got, (unsigned long)ms, (unsigned long)kbps(got, ms), (unsigned long)first_ms, (unsigned long)flushed, rc);
    u32 size = readback_hash(hex, &rb_ms);
    plog("H0-9 net readback bytes=%lu ms=%lu kBps=%lu sha256=%s", (unsigned long)size, (unsigned long)rb_ms,
         (unsigned long)kbps(size, rb_ms), hex);
    file_reply(fd, hex, size, "");
}

/* A send to a peer that stopped reading. line 2: POLLOUT then MSG_DONTWAIT; line 3: POLLOUT then 8 KB, no flag. */
static void cmd_stall(int fd, char line)
{
    u32 sent = 0, calls = 0, not_ready = 0, max_us = 0;
    u64 begin = svcGetSystemTick();
    const char *ended = "cap";
    fill_pattern();
    for (u32 i = 0; i < LOOP_CAP && elapsed_ms(begin) < UNGUARDED_MS; i++)
    {
        if (preTerminationRequested)
        {
            ended = "power_off";
            break;
        }
        int ev = poll_one(fd, POLLOUT);
        if (ev < 0 || (ev & (POLLERR | POLLHUP)))
        {
            ended = "error";
            break;
        }
        if (!(ev & POLLOUT))
        {
            not_ready++;
            if (not_ready > 6000u) /* about 3 s of "not writable" */
            {
                ended = "stalled";
                break;
            }
            svcSleepThread(SLEEP_SHORT_NS);
            continue;
        }
        u64 c0 = svcGetSystemTick();
        int r = socSend(fd, g_io, line == '2' ? IO_SIZE : SEND_CHUNK, line == '2' ? MSG_DONTWAIT : 0);
        u32 us = elapsed_us(c0);
        calls++;
        max_us = us > max_us ? us : max_us;
        if (r > 0)
            sent += (u32)r;
        else
            svcSleepThread(SLEEP_SHORT_NS); /* POLLOUT set but the send failed: do not spin on soc IPC */
    }
    plog("H0-9 net stall line=%c sent=%lu calls=%lu not_writable_polls=%lu max_send_call_us=%lu ended=%s", line,
         (unsigned long)sent, (unsigned long)calls, (unsigned long)not_ready, (unsigned long)max_us, ended);
}

/* Sends of IO_SIZE with no POLLOUT guard, to a peer that is not reading, until a call returns -1, UNGUARDED_MS pass,
 * the loop cap, or the power-off request. The first calls fill the empty send buffer; a call that then returns -1 at
 * once is the non-blocking behaviour (line 1: O_NONBLOCK was set, flags 0; the U command: MSG_DONTWAIT). A call that
 * blocks ends when the Mac closes or drains, and shows in max_send_call_us. It logs before the first call. */
static void unguarded_sends(int fd, const char *name, int flags)
{
    u32 sent = 0, calls = 0, max_us = 0;
    int last = 0;
    const char *ended = "cap";
    u64 begin = svcGetSystemTick();
    fill_pattern();
    plog("H0-9 net %s sends starting, no POLLOUT guard (no later %s line means the first call blocked)", name, name);
    for (u32 i = 0; i < LOOP_CAP && elapsed_ms(begin) < UNGUARDED_MS; i++)
    {
        if (preTerminationRequested)
        {
            ended = "power_off";
            break;
        }
        u64 c0 = svcGetSystemTick();
        int r = socSend(fd, g_io, IO_SIZE, flags);
        u32 us = elapsed_us(c0);
        calls++;
        last = r;
        max_us = us > max_us ? us : max_us;
        if (r < 0)
        {
            ended = "send_minus1";
            break;
        }
        if (r == 0)
            svcSleepThread(SLEEP_SHORT_NS);
        sent += (u32)r;
    }
    if (ended[0] == 'c' && elapsed_ms(begin) >= UNGUARDED_MS)
        ended = "time";
    plog("H0-9 net %s sent=%lu calls=%lu max_send_call_us=%lu last_r=%d ended=%s", name, (unsigned long)sent,
         (unsigned long)calls, (unsigned long)max_us, last, ended);
}

/* Line 1 of PLAN section 2.5: set O_NONBLOCK with socFcntl (read-modify-write), then send with no guard. */
static void cmd_nonblock(int fd)
{
    int before = socFcntl(fd, MINISOC_F_GETFL, 0);
    int set = socFcntl(fd, MINISOC_F_SETFL, (before >= 0 ? before : 0) | MINISOC_O_NONBLOCK);
    int after = socFcntl(fd, MINISOC_F_GETFL, 0);
    plog("H0-9 net fcntl line=1 getfl=0x%x setfl=%d getfl_after=0x%x nonblock_bit_set=%d", (unsigned)before, set,
         (unsigned)after, (after >= 0 && (after & MINISOC_O_NONBLOCK)) ? 1 : 0);
    unguarded_sends(fd, "stall1", 0);
}

static void cmd_log(int fd)
{
    static const char mark[] = "truncated=1\n";
    u32 n = 0;
    /* copy under the lock: plog may drop old lines (memmove) while this is sent. g_io is the server thread's. */
    LightLock_Lock(&g_log_lock);
    if (g_log_truncated)
    {
        memcpy(g_io, mark, sizeof mark - 1u);
        n = (u32)sizeof mark - 1u;
    }
    memcpy(g_io + n, g_log, g_log_len);
    n += g_log_len;
    LightLock_Unlock(&g_log_lock);
    int rc = send_all(fd, g_io, n);
    if (rc != 0)
        plog("H0-9 net logdump rc=%d", rc);
}

static void serve_client(int fd)
{
    u8 cmd[2] = {0, 0};
    u32 got = 0;
    u64 t0 = svcGetSystemTick();
    while (got < 1 && elapsed_ms(t0) < STALL_MS)
    {
        int r = recv_some(fd, &cmd[0], 1);
        if (r > 0)
            got = 1;
        else if (r < 0)
            return;
        else
            svcSleepThread(SLEEP_SHORT_NS);
    }
    if (got == 0)
        return;
    if (cmd[0] == 'T')
        while (recv_some(fd, &cmd[1], 1) == 0 && elapsed_ms(t0) < STALL_MS)
            svcSleepThread(SLEEP_SHORT_NS);
    if (cmd[0] == 'T' && cmd[1] != '1' && cmd[1] != '2' && cmd[1] != '3')
    {
        plog("H0-9 net stall needs line 1, 2 or 3, got 0x%02x", (unsigned)cmd[1]);
        return;
    }
    switch (cmd[0])
    {
        case 'H': (void)send_all(fd, (const u8 *)"mcp-probe 1\n", 12); break;
        case 'L': cmd_log(fd); break;
        case 'S': cmd_send(fd); break;
        case 'R': cmd_recv(fd); break;
        case 'F': cmd_file(fd); break;
        case 'T':
            if (cmd[1] == '1')
                cmd_nonblock(fd);
            else
                cmd_stall(fd, (char)cmd[1]);
            break;
        case 'U': unguarded_sends(fd, "unguarded", MSG_DONTWAIT); break;
        default: plog("H0-9 net unknown command 0x%02x", (unsigned)cmd[0]); break;
    }
}

void McpProbe_ServerMain(void)
{
    struct sockaddr_in addr;
    int one = 1;
    int listener = socSocket(AF_INET, SOCK_STREAM, 0);
    if (listener < 0)
    {
        plog("H0-9 net server socket failed %d", listener);
        net_down();
        return;
    }
    (void)socSetsockopt(listener, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    memset(&addr, 0, sizeof addr);
    addr.sin_family = AF_INET;
    addr.sin_port = htons(PROBE_PORT);
    addr.sin_addr.s_addr = INADDR_ANY; /* like the link (PLAN section 2.5): a DHCP change must not kill the port */
    if (socBind(listener, (struct sockaddr *)&addr, sizeof addr) != 0 || socListen(listener, 2) != 0)
    {
        plog("H0-9 net server bind/listen failed");
        (void)socClose(listener);
        net_down();
        return;
    }
    plog("H0-9 net server listening port %d", PROBE_PORT);
    for (u32 i = 0; i < LOOP_CAP * 16u; i++) /* a daemon: the cap is about 60 days of 20 ms sleeps */
    {
        if (preTerminationRequested)
            break;
        if (poll_one(listener, POLLIN) > 0)
        {
            int client = socAccept(listener, NULL, NULL);
            if (client >= 0)
            {
                serve_client(client);
                (void)socClose(client);
            }
        }
        svcSleepThread(20ll * 1000000ll);
    }
    /* power-off (or the cap): close the listener and give the soc reference back, once */
    (void)socClose(listener);
    net_down(); /* g_server_up stays set: a server that ended is not started again before the next boot */
}

static void server_start(void)
{
    if (g_server_up || preTerminationRequested)
        return;
    if (!net_up())
    {
        plog("H0-9 net server not started: network not available");
        return;
    }

    Result res = MyThread_Create(&g_server_thread, McpProbe_ServerMain, g_server_stack, SERVER_STACK, PROBE_PRIO, CORE_SYS);
    plog("H0-9 net server thread res=0x%08lx", (unsigned long)res);
    g_server_up = R_SUCCEEDED(res);
    if (!g_server_up)
        net_down(); /* no server thread will ever give the soc reference back */
}

/* ---- H0-6 ---- */
void McpProbe_Mem(void)
{
    log_regions("start");
    u32 sum = dummy_touch();
    plog("H0-6 mem dummy_bytes=%lu touched_sum=%lu", (unsigned long)DUMMY_SIZE, (unsigned long)sum);
    if (!miniSocEnabled)
    {
        (void)net_up();
        log_regions("after_socket_block");
    }
}

/* ---- H0-7: 11 threads at once, the last one asked for core 3 ---- */
static volatile u32 g_thr_started;
static volatile u32 g_thr_ran;
static volatile s32 g_thr_core[SUB_SLOTS];
static u32 g_thr_expected;

void McpProbe_ThreadBody(void)
{
    u32 index = AtomicPostIncrement(&g_thr_started);
    if (index < SUB_SLOTS)
        g_thr_core[index] = svcGetProcessorID();
    for (u32 i = 0; i < 80u && g_thr_started < g_thr_expected; i++) /* stay alive until all have started */
        svcSleepThread(25ll * 1000000ll);
    AtomicIncrement(&g_thr_ran);
}

void McpProbe_Threads(void)
{
    u32 created = 0, skipped = 0;
    u32 slots[SUB_SLOTS];
    u32 usable = 0;
    g_thr_started = 0;
    g_thr_ran = 0;
    /* a leaked slot (a hung service step) or one with a live handle still has a thread on its stack: never reuse it */
    for (u32 i = 0; i < SUB_SLOTS; i++)
    {
        if (g_slot_leaked[i] || g_sub_thread[i].handle != 0)
            skipped++;
        else
            slots[usable++] = i;
    }
    g_thr_expected = usable;
    if (skipped != 0)
        plog("H0-7 threads skipped_slots=%lu usable=%lu", (unsigned long)skipped, (unsigned long)usable);
    for (u32 k = 0; k < usable; k++)
    {
        u32 i = slots[k];
        int core = (k == usable - 1u) ? 3 : CORE_SYS; /* the last one asks for core 3 */
        Result res = MyThread_Create(&g_sub_thread[i], McpProbe_ThreadBody, g_sub_stack[i], SUB_STACK, 0x3F, core);
        plog("H0-7 threads index=%lu slot=%lu core_asked=%d res=0x%08lx", (unsigned long)k, (unsigned long)i, core, (unsigned long)res);
        if (R_FAILED(res))
        {
            g_thr_expected = created;
            break;
        }
        created++;
    }
    for (u32 i = 0; i < 300u && g_thr_ran < created; i++)
        svcSleepThread(10ll * 1000000ll);
    u32 cores[4] = {0, 0, 0, 0};
    for (u32 i = 0; i < SUB_SLOTS && i < g_thr_started; i++)
        if (g_thr_core[i] >= 0 && g_thr_core[i] < 4)
            cores[g_thr_core[i]]++;
    plog("H0-7 threads created=%lu started=%lu ran=%lu on_core0=%lu core1=%lu core2=%lu core3=%lu", (unsigned long)created,
         (unsigned long)g_thr_started, (unsigned long)g_thr_ran, (unsigned long)cores[0], (unsigned long)cores[1],
         (unsigned long)cores[2], (unsigned long)cores[3]);
    /* free a slot only after a wait that returned exactly 0; any other result leaves a thread on the stack: leaked */
    for (u32 k = 0; k < created; k++)
    {
        u32 i = slots[k];
        if (svcWaitSynchronization(g_sub_thread[i].handle, 0) == 0)
        {
            (void)svcCloseHandle(g_sub_thread[i].handle);
            g_sub_thread[i].handle = 0;
        }
        else
        {
            g_slot_leaked[i] = true;
            plog("H0-7 threads slot=%lu still running: marked leaked", (unsigned long)i);
        }
    }
}

/* ---- H0-8: services, each step on its own thread with a one second limit ---- */
static Result g_svc_init, g_svc_a, g_svc_b;
static u32 g_svc_x, g_svc_y;

void McpProbe_StepPs(void)
{
    u8 bytes[16];
    memset(bytes, 0, sizeof bytes);
    g_svc_init = psInit();
    g_svc_a = R_SUCCEEDED(g_svc_init) ? PS_GenerateRandomBytes(bytes, sizeof bytes) : g_svc_init;
    for (u32 i = 0; i < sizeof bytes; i++)
        g_svc_x += bytes[i] != 0;
    if (R_SUCCEEDED(g_svc_init))
        psExit();
}

void McpProbe_StepPtm(void)
{
    u8 level = 0xFF, charge = 0xFF;
    g_svc_init = ptmuInit();
    g_svc_a = R_SUCCEEDED(g_svc_init) ? PTMU_GetBatteryLevel(&level) : g_svc_init;
    g_svc_b = R_SUCCEEDED(g_svc_init) ? PTMU_GetBatteryChargeState(&charge) : g_svc_init;
    g_svc_x = level;
    g_svc_y = charge;
    if (R_SUCCEEDED(g_svc_init))
        ptmuExit();
}

void McpProbe_StepMcu(void)
{
    u8 level = 0xFF, reg = 0xFF;
    g_svc_init = mcuHwcInit();
    g_svc_a = R_SUCCEEDED(g_svc_init) ? MCUHWC_GetBatteryLevel(&level) : g_svc_init;
    g_svc_b = R_SUCCEEDED(g_svc_init) ? MCUHWC_ReadRegister(0x0F, &reg, 1) : g_svc_init;
    g_svc_x = level;
    g_svc_y = reg;
    if (R_SUCCEEDED(g_svc_init))
        mcuHwcExit();
}

void McpProbe_StepAm(void)
{
    u32 sd = 0xFFFFFFFFu, nand = 0xFFFFFFFFu;
    g_svc_init = amInit();
    g_svc_a = R_SUCCEEDED(g_svc_init) ? AM_GetTitleCount(MEDIATYPE_SD, &sd) : g_svc_init;
    g_svc_b = R_SUCCEEDED(g_svc_init) ? AM_GetTitleCount(MEDIATYPE_NAND, &nand) : g_svc_init;
    g_svc_x = sd;
    g_svc_y = nand;
    if (R_SUCCEEDED(g_svc_init))
        amExit();
}

static void service_step(const char *name, void (*body)(void), const char *x_name, const char *y_name)
{
    u32 ms = 0;
    Result create = 0;
    Result waited = 0;
    g_svc_init = g_svc_a = g_svc_b = 0;
    g_svc_x = g_svc_y = 0;
    int rc = run_limited(body, 1000, &ms, &create, &waited);
    plog("H0-8 services step=%s status=%s nonblocking_srv=1 ms=%lu create=0x%08lx wait=0x%08lx init=0x%08lx call_a=0x%08lx call_b=0x%08lx %s=%lu %s=%lu",
         name, run_word(rc), (unsigned long)ms, (unsigned long)create, (unsigned long)waited, (unsigned long)g_svc_init,
         (unsigned long)g_svc_a, (unsigned long)g_svc_b, x_name, (unsigned long)g_svc_x, y_name, (unsigned long)g_svc_y);
}

void McpProbe_Services(void)
{
    service_step("ps:ps", McpProbe_StepPs, "nonzero_bytes", "unused");
    service_step("ptm", McpProbe_StepPtm, "battery_level", "charge_state");
    service_step("mcu", McpProbe_StepMcu, "battery_level", "reg0F");
    service_step("am:net", McpProbe_StepAm, "titles_sd", "titles_nand");
}

/* ---- H0-8b: start an SD install and cancel it at once, no byte written ---- */
void McpProbe_StepAmCancel(void)
{
    u64 ids[16];
    u32 before = 0xFFFFFFFFu, after = 0xFFFFFFFFu;
    Handle cia = 0;
    g_svc_init = amInit();
    if (R_FAILED(g_svc_init))
    {
        g_svc_a = g_svc_b = g_svc_init;
        return;
    }
    (void)AM_GetPendingTitleList(&before, ids, 16, MEDIATYPE_SD);
    g_svc_a = AM_StartCiaInstall(MEDIATYPE_SD, &cia);
    g_svc_b = R_SUCCEEDED(g_svc_a) ? AM_CancelCIAInstall(cia) : g_svc_a; /* the call takes the handle */
    Result listed = AM_GetPendingTitleList(&after, ids, 16, MEDIATYPE_SD);
    g_svc_x = before;
    g_svc_y = R_SUCCEEDED(listed) ? after : 0xFFFFFFFFu;
    amExit();
}

void McpProbe_AmCancel(void)
{
    service_step("am-cancel(start,cancel)", McpProbe_StepAmCancel, "pending_before", "pending_after");
}

/* ---- H0-9: sockets, then the server for the Mac's script ---- */
void McpProbe_Net(void)
{
    int fds[11];
    u32 opened = 0;
    if (!net_up())
        return;
    for (u32 i = 0; i < 11u; i++)
    {
        fds[i] = socSocket(AF_INET, SOCK_STREAM, 0);
        if (fds[i] < 0)
        {
            plog("H0-9 net socket %lu failed r=%d", (unsigned long)i, fds[i]);
            break;
        }
        opened++;
    }
    for (u32 i = 0; i < opened; i++)
        (void)socClose(fds[i]);
    plog("H0-9 net sockets_opened=%lu of 11 (lines tried by the stall commands: T 1, T 2, T 3)", (unsigned long)opened);
}

/* ---- H0-11: map and hold the three arena ranges; a second press gives them back ---- */
static const u32 k_hold_addr[3] = {0x0E000000u, 0x0E100000u, 0x0E180000u};
static const u32 k_hold_size[3] = {0x40000u, 0x10000u, 0x60000u};
static bool g_hold_mapped[3];

static void hold_map(void)
{
    for (u32 i = 0; i < 3; i++)
    {
        u32 out = 0;
        u32 free_sys = osGetMemRegionFree(MEMREGION_SYSTEM);
        if (free_sys < k_hold_size[i] || free_sys - k_hold_size[i] < HOLD_FLOOR)
        {
            /* the plan's start floor (PLAN section 2.4): the menu needs its cache, so SYSTEM must not run lower */
            g_hold_mapped[i] = false;
            plog("H0-11 hold addr=0x%08lx size=0x%lx refused_by_floor free=%lu floor=%lu", (unsigned long)k_hold_addr[i],
                 (unsigned long)k_hold_size[i], (unsigned long)free_sys, (unsigned long)HOLD_FLOOR);
            continue;
        }
        Result res = svcControlMemoryEx(&out, k_hold_addr[i], 0, k_hold_size[i], MEMOP_ALLOC | MEMOP_REGION_SYSTEM,
                                        MEMPERM_READ | MEMPERM_WRITE, true);
        g_hold_mapped[i] = R_SUCCEEDED(res) && out == k_hold_addr[i];
        if (g_hold_mapped[i])
        {
            *(volatile u8 *)out = 0xA5;
            *(volatile u8 *)(out + k_hold_size[i] - 1u) = 0x5A;
        }
        plog("H0-11 hold map addr=0x%08lx size=0x%lx res=0x%08lx got=0x%08lx mapped=%d", (unsigned long)k_hold_addr[i],
             (unsigned long)k_hold_size[i], (unsigned long)res, (unsigned long)out, g_hold_mapped[i] ? 1 : 0);
    }
}

static void hold_release(void)
{
    for (u32 i = 0; i < 3; i++)
    {
        u32 out = 0;
        if (!g_hold_mapped[i])
            continue;
        Result res = svcControlMemoryEx(&out, k_hold_addr[i], 0, k_hold_size[i], MEMOP_FREE, MEMPERM_DONTCARE, false);
        plog("H0-11 hold free addr=0x%08lx res=0x%08lx", (unsigned long)k_hold_addr[i], (unsigned long)res);
        if (R_SUCCEEDED(res))
            g_hold_mapped[i] = false;
    }
}

void McpProbe_Hold(void)
{
    bool any = g_hold_mapped[0] || g_hold_mapped[1] || g_hold_mapped[2];
    log_regions(any ? "before_release" : "before_hold");
    if (any)
        hold_release();
    else
        hold_map();
    log_regions(any ? "after_release" : "after_hold");
}

/* ---- the table, the probe thread, the page's entry points ---- */
static const ProbeDef k_probes[] = {
    {"mem", "H0-6", McpProbe_Mem},
    {"threads", "H0-7", McpProbe_Threads},
    {"services", "H0-8", McpProbe_Services},
    {"am-cancel", "H0-8b", McpProbe_AmCancel},
    {"net", "H0-9", McpProbe_Net},
    {"hold", "H0-11", McpProbe_Hold},
};
#define PROBE_COUNT ((u32)(sizeof k_probes / sizeof k_probes[0]))

u32 McpProbe_Count(void)
{
    return PROBE_COUNT;
}

const char *McpProbe_Name(u32 index)
{
    return index < PROBE_COUNT ? k_probes[index].name : "";
}

const char *McpProbe_Row(u32 index)
{
    return index < PROBE_COUNT ? k_probes[index].row : "";
}

static bool wait_menu_shut(void)
{
    for (u32 i = 0; i < 200u; i++) /* up to 10 s */
    {
        if (!menuIsOpen())
        {
            svcSleepThread(300ll * 1000000ll); /* let the menu give its framebuffer cache back */
            return !menuIsOpen();
        }
        svcSleepThread(50ll * 1000000ll);
    }
    return false;
}

void McpProbe_ThreadMain(void)
{
    u32 index = g_current;
    if (index >= PROBE_COUNT)
    {
        g_busy = 0;
        return;
    }
    if (!wait_menu_shut())
        plog("%s menu still open after 10 s: probe not run", k_probes[index].row);
    else
    {
        plog("%s probe %s start", k_probes[index].row, k_probes[index].name);
        k_probes[index].run();
        server_start();
        plog("%s probe %s done", k_probes[index].row, k_probes[index].name);
    }
    g_busy = 0;
}

void McpProbe_Start(u32 index)
{
    if (!g_inited)
    {
        LightLock_Init(&g_log_lock);
        g_inited = true;
    }
    if (index >= PROBE_COUNT)
        return;
    if (__atomic_exchange_n(&g_busy, 1u, __ATOMIC_SEQ_CST) != 0)
    {
        plog("probe %s refused: another probe is still running", k_probes[index].name);
        return;
    }
    g_current = index;
    if (g_probe_thread.handle != 0)
    {
        (void)svcCloseHandle(g_probe_thread.handle);
        g_probe_thread.handle = 0;
    }
    Result res = MyThread_Create(&g_probe_thread, McpProbe_ThreadMain, g_probe_stack, PROBE_STACK, PROBE_PRIO, CORE_SYS);
    if (R_FAILED(res))
    {
        plog("probe %s: thread create failed 0x%08lx", k_probes[index].name, (unsigned long)res);
        g_busy = 0;
    }
}

#else
typedef int McpProbe_ReleaseBuildHasNoProbes; /* keeps this file a non-empty translation unit */
#endif

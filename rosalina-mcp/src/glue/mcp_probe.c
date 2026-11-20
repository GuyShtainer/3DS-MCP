/*
*   This file is part of Rosalina-MCP, a modified version of Luma3DS v13.4.
*   Copyright (C) 2026 Guy Shtainer
*
*   SPDX-License-Identifier: GPL-3.0-or-later
*
*   Additional Terms 7.b and 7.c of GPLv3 apply to the Luma3DS files this file is built with: this is a
*   modified version, marked as different from the original in the menu title.
*/

/* Debug-only hardware probes (PLAN section 14, rows H0-6 to H0-9, H0-11, H1a-11 and H1a-12). Built only with -DMCP_TOOL_PROBE (T1;
 * the network commands S R F T U are T2, MCP_PROBE_NETCMDS, and the speed levers are T3, MCP_PROBE_NETLEVERS: PLAN 3.5).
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

#ifdef MCP_TOOL_PROBE

#include <string.h>
#include <stdarg.h>
#include <errno.h>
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
#include "mcp_glue.h"

/* Build switches, one per finished probe (PLAN section 3.5, the first of the order of cuts; S1-2). A probe whose row has
 * been read is off by default: -DMCP_PROBE_<NAME>=1 brings it back when a row needs it. HOLD here is the old H0-11
 * probe and stays off (the page's hold row is the tool T4, MCP_TOOL_HOLD). NETLEVERS (H1a-12) is no longer defaulted
 * here: build.sh's debug sets say whether it is built (the guard is #ifdef MCP_PROBE_NETLEVERS). */
#ifndef MCP_PROBE_MEM
#define MCP_PROBE_MEM 0 /* H0-6 */
#endif
#ifndef MCP_PROBE_THREADS
#define MCP_PROBE_THREADS 0 /* H0-7 */
#endif
#ifndef MCP_PROBE_SERVICES
#define MCP_PROBE_SERVICES 0 /* H0-8 and H0-8b */
#endif
#ifndef MCP_PROBE_NET
#define MCP_PROBE_NET 0 /* H0-9 */
#endif
#ifndef MCP_PROBE_HOLD
#define MCP_PROBE_HOLD 0 /* H0-11, the 704 KB hold; -DMCP_PROBE_HOLD=1 brings it back */
#endif
#ifndef MCP_PROBE_AM
#define MCP_PROBE_AM 0 /* H1a-11 */
#endif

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
#define HOLD_FLOOR 0x800000u /* PLAN section 2.4 (G0 2026-11-18): keep 8 MB of SYSTEM free, the sys_floor build constant */
/* PLAN section 2.3: the debug build adds about 112 KB of .bss. The probe's own statics come first; the dummy is what
 * is left of the 112 KB. build.sh --debug records the real .bss in MANIFEST-debug.json. */
#define PROBE_MISC 512u /* the H1a probes' small statics (g_am, g_nl, g_nlst), checked below */
#define PROBE_STATICS (LOG_SIZE + IO_SIZE + PROBE_STACK + SERVER_STACK + SUB_SLOTS * SUB_STACK + PROBE_MISC)
#define DUMMY_SIZE (112u * 1024u - PROBE_STATICS)
_Static_assert(DUMMY_SIZE >= 4096u && DUMMY_SIZE <= 112u * 1024u, "the dummy must fill the rest of 112 KB");
_Static_assert(LOG_SIZE + 64u <= IO_SIZE, "the log is copied into g_io to be sent");

typedef struct {
    const char *name;
    const char *row;
    void (*run)(void);
} ProbeDef;

static bool wait_menu_shut(void); /* defined with the probe thread, below */

/* ---- static memory: the 112 KB dummy of PLAN section 2.3, the log, the stacks, one I/O buffer ---- */
/* The dummy is also the H1a probes' scratch (the AM chunk, id lists): one probe runs at a time (g_busy) and the dummy is
 * only touched by the mem probe, so the two never overlap. The 4961 server uses g_io, never this. */
static union {
    volatile u8 dummy[DUMMY_SIZE];
    u8 buf[DUMMY_SIZE];
} CTR_ALIGN(8) g_scr __attribute__((used)); /* the 112 KB of PLAN section 2.3 stays when every probe using it is off */
static char g_log[LOG_SIZE];
static volatile u32 g_log_len;
static bool g_log_truncated; /* the oldest lines were dropped */
static LightLock g_log_lock;
static bool g_first_write_done;
static bool g_inited;
static u8 CTR_ALIGN(8) g_io[IO_SIZE];
static u8 CTR_ALIGN(8) g_probe_stack[PROBE_STACK];
static u8 CTR_ALIGN(8) g_server_stack[SERVER_STACK];
/* the sub-thread slots exist only where a probe that starts sub-threads is built (the old services and threads probes, T3) */
#if MCP_PROBE_SERVICES || MCP_PROBE_THREADS || defined(MCP_PROBE_NETLEVERS)
#define PROBE_SLOTS 1
static u8 CTR_ALIGN(8) g_sub_stack[SUB_SLOTS][SUB_STACK];
static bool g_slot_leaked[SUB_SLOTS];
static MyThread g_sub_thread[SUB_SLOTS];
#endif
static bool g_soc_ref; /* this probe holds one miniSocInit reference */
static MyThread g_probe_thread;
static MyThread g_server_thread;
static volatile u32 g_busy;
static volatile u32 g_current;
static bool g_server_up;
static volatile u32 g_server_hold; /* net-levers sets it: the server stops polling so the rates are not disturbed */

/* ---- time ---- */
static u32 elapsed_ms(u64 since)
{
    return (u32)((svcGetSystemTick() - since) / MS_TICKS);
}

#if defined(MCP_PROBE_NETCMDS) || defined(MCP_PROBE_NETLEVERS)
static u32 kbps(u32 bytes, u32 ms)
{
    return ms == 0 ? 0 : (u32)(((u64)bytes * 1000ull) / ((u64)ms * 1024ull));
}
#endif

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
#ifdef PROBE_SLOTS
static s32 slot_take(void)
{
    for (u32 i = 0; i < SUB_SLOTS; i++)
        if (!g_slot_leaked[i] && g_sub_thread[i].handle == 0)
            return (s32)i;
    return -1;
}
#endif

#if MCP_PROBE_SERVICES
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

#endif

#if MCP_PROBE_MEM || MCP_PROBE_HOLD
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

#endif

#if MCP_PROBE_MEM
static u32 dummy_touch(void)
{
    u32 sum = 0;
    for (u32 i = 0; i < DUMMY_SIZE; i += 4096u)
    {
        g_scr.dummy[i] = (u8)(i >> 12);
        sum += g_scr.dummy[i];
    }
    return sum;
}

#endif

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

#ifdef MCP_PROBE_NETCMDS
const char mcp_tag_probe_netcmds[] = "T2"; /* read by cmd_send: in the ELF exactly when T2 is linked */

static u32 elapsed_us(u64 since)
{
    return (u32)(((svcGetSystemTick() - since) * 1000ull) / MS_TICKS);
}

static void fill_pattern(void)
{
    for (u32 i = 0; i < IO_SIZE; i++)
        g_io[i] = (u8)(i * 31u + 7u);
}

static void cmd_send(int fd)
{
    (void)*(const volatile char *)mcp_tag_probe_netcmds;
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
#endif /* MCP_PROBE_NETCMDS */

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
#ifdef MCP_PROBE_NETCMDS
    if (cmd[0] == 'T')
        while (recv_some(fd, &cmd[1], 1) == 0 && elapsed_ms(t0) < STALL_MS)
            svcSleepThread(SLEEP_SHORT_NS);
    if (cmd[0] == 'T' && cmd[1] != '1' && cmd[1] != '2' && cmd[1] != '3')
    {
        plog("H0-9 net stall needs line 1, 2 or 3, got 0x%02x", (unsigned)cmd[1]);
        return;
    }
#endif
    switch (cmd[0])
    {
        case 'H': (void)send_all(fd, (const u8 *)"mcp-probe 1\n", 12); break;
        case 'L': cmd_log(fd); break;
#ifdef MCP_PROBE_NETCMDS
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
#endif
        default: plog("H0-9 net unknown command 0x%02x", (unsigned)cmd[0]); break;
    }
}

const char mcp_tag_tool_probe[] = "T1"; /* read by McpProbe_Start (the page calls it whatever the table holds): in the ELF exactly when T1 is built */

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
        if (g_server_hold != 0)
        {
            svcSleepThread(20ll * 1000000ll);
            continue;
        }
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
    net_down(); /* g_server_up stays set; the next probe's server_start sees the ended thread and tries once more */
}

/* G0 rev3 2026-11-18: a server thread that has ended (a failed listen, or the power-off request) is cleaned up, so the
 * next probe that finishes can try to start it again. Only a wait result of exactly 0 means the thread ended. */
static void server_reap(void)
{
    if (!g_server_up || g_server_thread.handle == 0)
        return;
    if (svcWaitSynchronization(g_server_thread.handle, 0) != 0)
        return; /* still running */
    (void)svcCloseHandle(g_server_thread.handle);
    g_server_thread.handle = 0;
    g_server_up = false;
    plog("H0-9 net server thread had ended: starting it again");
}

static void server_start(void)
{
    server_reap();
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

#if MCP_PROBE_MEM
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

#endif /* MCP_PROBE_MEM */

#if MCP_PROBE_THREADS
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

#endif /* MCP_PROBE_THREADS */

#if MCP_PROBE_SERVICES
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

#endif /* MCP_PROBE_SERVICES */

#if MCP_PROBE_NET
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

#endif /* MCP_PROBE_NET */

#if MCP_PROBE_HOLD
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

#endif /* MCP_PROBE_HOLD */

#if MCP_PROBE_AM
/* ---- H1a-11: the AM re-test (PLAN section 7.1 and row H1a-11; G0 2026-11-18, rev3) ----
 * The calls run on the probe thread. Every AM call is preceded by its own log line (or is the first of a line pair), so
 * a call that hangs leaves "step=... start" as the last line of the SD log. The scratch is g_scr: the CIA chunk at 0, a
 * 64-entry id page at AM_OFF_IDS, the title list at AM_OFF_LIST. */
#define AM_CIA_PATH "/3ds-mcp/link/probe-am.cia"
#define AM_CHUNK 0x2000u
#define AM_HEAD_BYTES 0x4000u /* part 1 writes the first 16 KB */
#define AM_IDS 64u
#define AM_OFF_IDS 0x2000u
#define AM_OFF_LIST 0x2200u
#define AM_LIST_MAX 896u
#define AM_PAGES 256u
#define AM_ERR_SCAN 0xFFFF0004u /* not an AM code: the ticket scan ended before the whole list was read */
#define AM_ERR_LONG 0xFFFF0002u /* not an AM code: more titles than the scratch can list */
#define AM_ERR_BAD_CIA 0xFFFF0003u /* not an AM code: the CIA's header does not parse */
_Static_assert(AM_OFF_LIST + AM_LIST_MAX * 8u <= DUMMY_SIZE, "the AM scratch layout must fit in the dummy");
_Static_assert(AM_OFF_IDS >= AM_CHUNK && AM_OFF_IDS + AM_IDS * 8u <= AM_OFF_LIST, "the id page sits between chunk and list");

typedef struct {
    u32 pending;
    u32 tickets;
    Result pend_res;
    Result tk_res;
    Result tkl_res;
    Result tl_res;
    int title_pending; /* 1, 0, or -1 when the read failed */
    int title_ticket;
    int installed;
} AmReads;

static struct {
    u64 tid;
    u64 cia_size;
    bool open; /* amInit succeeded and amExit is still owed */
} g_am;

static u64 *am_ids(void)
{
    return (u64 *)(void *)(g_scr.buf + AM_OFF_IDS);
}

static u64 *am_list(void)
{
    return (u64 *)(void *)(g_scr.buf + AM_OFF_LIST);
}

static u32 le32(const u8 *p)
{
    return (u32)p[0] | ((u32)p[1] << 8) | ((u32)p[2] << 16) | ((u32)p[3] << 24);
}

static u32 be32(const u8 *p)
{
    return ((u32)p[0] << 24) | ((u32)p[1] << 16) | ((u32)p[2] << 8) | (u32)p[3];
}

static bool am_invalid_state(Result res)
{
    return R_FAILED(res) && R_SUMMARY(res) == RS_INVALIDSTATE;
}

/* ---- the CIA's title ID, read from its ticket and TMD with short reads ---- */
static Result am_read_at(IFile *file, u64 off, void *dst, u32 len)
{
    u64 got = 0;
    file->pos = off;
    Result res = IFile_Read(file, &got, dst, len);
    if (R_SUCCEEDED(res) && got != len)
        res = AM_ERR_SHORT;
    return res;
}

/* Signature block length including its 4 type bytes; 0 for a type this does not know. */
static u32 sig_len(u32 type)
{
    switch (type)
    {
        case 0x010000u:
        case 0x010003u: return 0x240u;
        case 0x010001u:
        case 0x010004u: return 0x140u;
        case 0x010002u:
        case 0x010005u: return 0x80u;
        default: return 0;
    }
}

/* One title ID at body_off + sig_len(type at off): the ticket's at +0x9C, the TMD's at +0x4C. */
static Result am_read_tid(IFile *file, u64 off, u32 body_off, u64 *tid)
{
    u8 b[8];
    Result res = am_read_at(file, off, b, 4);
    if (R_FAILED(res))
        return res;
    u32 sl = sig_len(be32(b));
    if (sl == 0)
        return AM_ERR_BAD_CIA;
    res = am_read_at(file, off + sl + body_off, b, 8);
    if (R_FAILED(res))
        return res;
    *tid = ((u64)be32(b) << 32) | be32(b + 4);
    return 0;
}

/* Reads the CIA header and sets g_am.tid and g_am.cia_size, the ticket's and the TMD's ID having to agree. */
static Result am_load_cia(void)
{
    IFile file = {0};
    u8 h[0x14];
    u64 tik_tid = 0, tmd_tid = 0;
    Result res = sd_open(&file, AM_CIA_PATH, FS_OPEN_READ);
    if (R_FAILED(res))
        return res;
    res = IFile_GetSize(&file, &g_am.cia_size);
    if (R_SUCCEEDED(res))
        res = am_read_at(&file, 0, h, sizeof h);
    if (R_SUCCEEDED(res))
    {
        u64 cert = (le32(h) + 63ull) & ~63ull;
        u64 tik = (cert + le32(h + 8) + 63ull) & ~63ull;
        u64 tmd = (tik + le32(h + 0xC) + 63ull) & ~63ull;
        if (g_am.cia_size < AM_HEAD_BYTES || tmd + le32(h + 0x10) > g_am.cia_size)
            res = AM_ERR_BAD_CIA;
        else
        {
            res = am_read_tid(&file, tik, 0x9Cu, &tik_tid);
            if (R_SUCCEEDED(res))
                res = am_read_tid(&file, tmd, 0x4Cu, &tmd_tid);
        }
    }
    (void)IFile_Close(&file);
    if (R_SUCCEEDED(res) && tik_tid != tmd_tid)
        res = AM_ERR_BAD_CIA;
    if (R_SUCCEEDED(res))
        g_am.tid = tmd_tid;
    plog("H1a-11 am cia res=0x%08lx size=%lu tid_lo=0x%08lx", (unsigned long)res, (unsigned long)g_am.cia_size,
         (unsigned long)(u32)g_am.tid);
    return res;
}

/* ---- the reads: pending list, ticket count, the title's ticket, the title list ---- */
static Result am_find_pending(u32 *count, int *found)
{
    u32 n = 0;
    Result res = AM_GetPendingTitleList(&n, am_ids(), AM_IDS, MEDIATYPE_SD);
    *count = n;
    *found = -1;
    if (R_FAILED(res))
        return res;
    *found = 0;
    for (u32 i = 0; i < n && i < AM_IDS; i++)
        if (am_ids()[i] == g_am.tid)
            *found = 1;
    return 0;
}

/* The ticket count, then the ticket list paged by skip through the 64-entry page. */
static Result am_find_ticket(u32 *count, Result *count_res, int *found)
{
    u32 total = 0;
    *count_res = AM_GetTicketCount(&total);
    *count = total;
    *found = -1;
    if (R_FAILED(*count_res))
        return *count_res;
    *found = 0;
    u32 skip = 0;
    for (u32 page = 0; page < AM_PAGES && skip < total; page++)
    {
        u32 n = 0;
        Result res = AM_GetTicketList(&n, AM_IDS, skip, am_ids());
        if (R_FAILED(res))
        {
            *found = -1;
            return res;
        }
        if (n == 0 || n > AM_IDS)
            break;
        for (u32 i = 0; i < n; i++)
            if (am_ids()[i] == g_am.tid)
                *found = 1;
        skip += n;
    }
    if (skip < total) /* the scan ended early (the list shrank, or it is longer than the pages read): not "not found" */
    {
        *found = -1;
        plog("H1a-11 am ticket scan incomplete skip=%lu total=%lu", (unsigned long)skip, (unsigned long)total);
        return AM_ERR_SCAN;
    }
    return 0;
}

static Result am_find_installed(int *found)
{
    u32 total = 0, n = 0;
    *found = -1;
    Result res = AM_GetTitleCount(MEDIATYPE_SD, &total);
    if (R_FAILED(res))
        return res;
    if (total > AM_LIST_MAX)
        return AM_ERR_LONG;
    res = total == 0 ? 0 : AM_GetTitleList(&n, MEDIATYPE_SD, total, am_list());
    if (R_FAILED(res))
        return res;
    *found = 0;
    for (u32 i = 0; i < n && i < AM_LIST_MAX; i++)
        if (am_list()[i] == g_am.tid)
            *found = 1;
    return 0;
}

static void am_reads(AmReads *r, const char *when)
{
    memset(r, 0, sizeof *r);
    r->pend_res = am_find_pending(&r->pending, &r->title_pending);
    r->tkl_res = am_find_ticket(&r->tickets, &r->tk_res, &r->title_ticket);
    r->tl_res = am_find_installed(&r->installed);
    plog("H1a-11 am reads when=%s pending=%lu pend_res=0x%08lx title_pending=%d tickets=%lu tk_res=0x%08lx "
         "title_ticket=%d tkl_res=0x%08lx installed=%d tl_res=0x%08lx",
         when, (unsigned long)r->pending, (unsigned long)r->pend_res, r->title_pending, (unsigned long)r->tickets,
         (unsigned long)r->tk_res, r->title_ticket, (unsigned long)r->tkl_res, r->installed, (unsigned long)r->tl_res);
}

/* ---- the refusals before any AM change ---- */
static bool am_refused(void)
{
    AmReads r;
    am_reads(&r, "refusal_check");
    const char *why = NULL;
    if (R_FAILED(r.pend_res) || R_FAILED(r.tkl_res) || R_FAILED(r.tl_res))
        why = "reads_failed";
    else if (r.installed == 1)
        why = "title_installed";
    else if (r.title_ticket == 1)
        why = "ticket_present";
    if (why != NULL)
        plog("H1a-11 am refused why=%s: no AM change was made", why);
    return why != NULL;
}

/* ---- writing the CIA into an open install ---- */
/* Writes the first limit bytes of the CIA (the whole file when limit is 0) to the AM handle, in AM_CHUNK steps. */
static Result am_write_cia(Handle cia, u64 limit, u64 *done)
{
    IFile file = {0};
    u64 total = limit == 0 ? g_am.cia_size : limit;
    u8 *chunk = g_scr.buf;
    *done = 0;
    Result res = sd_open(&file, AM_CIA_PATH, FS_OPEN_READ);
    for (u32 i = 0; R_SUCCEEDED(res) && i < LOOP_CAP && *done < total; i++)
    {
        u32 len = (total - *done < AM_CHUNK) ? (u32)(total - *done) : AM_CHUNK;
        u32 wrote = 0;
        res = am_read_at(&file, *done, chunk, len);
        if (R_SUCCEEDED(res))
            res = FSFILE_Write(cia, &wrote, *done, chunk, len, 0);
        if (R_SUCCEEDED(res) && wrote != len)
            res = AM_ERR_SHORT;
        if (R_SUCCEEDED(res))
            *done += len;
    }
    (void)IFile_Close(&file);
    return res;
}

static Result am_start(const char *tag, Handle *cia)
{
    *cia = 0;
    plog("H1a-11 am %s step=start begin", tag);
    Result res = AM_StartCiaInstall(MEDIATYPE_SD, cia);
    plog("H1a-11 am %s step=start res=0x%08lx invalid_state=%d", tag, (unsigned long)res, am_invalid_state(res) ? 1 : 0);
    return res;
}

static Result am_cancel(const char *tag, Handle cia)
{
    plog("H1a-11 am %s step=cancel begin", tag); /* the call takes (moves) the handle: it is not closed here */
    Result res = AM_CancelCIAInstall(cia);
    plog("H1a-11 am %s step=cancel res=0x%08lx invalid_state=%d", tag, (unsigned long)res, am_invalid_state(res) ? 1 : 0);
    return res;
}

static bool am_stop(const char *why, Result res)
{
    plog("H1a-11 am stop part=1 why=%s res=0x%08lx invalid_state=%d: no later AM step in this boot; parts 2 and 3 run after the reboot (am-retest-2-3)",
         why, (unsigned long)res, am_invalid_state(res) ? 1 : 0);
    return true;
}

/* Part 1: start, write 16 KB, cancel; reads; a ticket left is deleted only after the reads were logged.
 * Returns true when the stop rule fires (a call refused, or InvalidState). */
static bool am_part1(void)
{
    AmReads r;
    Handle cia = 0;
    u64 done = 0;
    am_reads(&r, "p1_start");
    Result started = am_start("p1", &cia);
    if (R_FAILED(started))
        return am_stop("start", started);
    Result written = am_write_cia(cia, AM_HEAD_BYTES, &done);
    plog("H1a-11 am p1 step=write16k res=0x%08lx bytes=%lu", (unsigned long)written, (unsigned long)done);
    Result cancelled = am_cancel("p1", cia); /* an open install is always cancelled, a failed write included */
    am_reads(&r, "p1_after_cancel");
    if (r.title_ticket == 1)
    {
        Result del = AM_DeleteTicket(g_am.tid);
        plog("H1a-11 am p1 step=delete_ticket res=0x%08lx", (unsigned long)del);
        am_reads(&r, "p1_after_ticket_delete");
    }
    if (R_FAILED(written))
        return am_stop("write", written);
    if (R_FAILED(cancelled))
        return am_stop("cancel", cancelled);
    return false;
}

/* The full install of part 2: start, write all, finish; a failed write or finish cancels and logs both codes. */
static Result am_install_full(void)
{
    Handle cia = 0;
    u64 done = 0;
    bool avail = false;
    Result q = AM_QueryAvailableExternalTitleDatabase(&avail);
    plog("H1a-11 am p2 step=title_db res=0x%08lx available=%d", (unsigned long)q, avail ? 1 : 0);
    Result res = am_start("p2", &cia);
    if (R_FAILED(res))
        return res;
    res = am_write_cia(cia, 0, &done);
    plog("H1a-11 am p2 step=write res=0x%08lx bytes=%lu of=%lu", (unsigned long)res, (unsigned long)done, (unsigned long)g_am.cia_size);
    if (R_FAILED(res))
    {
        Result c = am_cancel("p2", cia);
        plog("H1a-11 am p2 install_failed write=0x%08lx cancel=0x%08lx", (unsigned long)res, (unsigned long)c);
        return res;
    }
    plog("H1a-11 am p2 step=finish begin");
    res = AM_FinishCiaInstall(cia); /* moves the handle, like the cancel */
    plog("H1a-11 am p2 step=finish res=0x%08lx", (unsigned long)res);
    return res;
}

static void am_part2(void)
{
    AmReads r;
    am_reads(&r, "p2_start");
    Result res = am_install_full();
    am_reads(&r, "p2_after_install");
    bool deleted_title = R_SUCCEEDED(res) && r.installed == 1;
    if (deleted_title)
    {
        Result dt = AM_DeleteTitle(MEDIATYPE_SD, g_am.tid);
        plog("H1a-11 am p2 step=delete_title res=0x%08lx", (unsigned long)dt);
    }
    if (deleted_title || r.title_ticket == 1)
    {
        Result dk = AM_DeleteTicket(g_am.tid);
        plog("H1a-11 am p2 step=delete_ticket res=0x%08lx", (unsigned long)dk);
    }
    am_reads(&r, "p2_after_delete");
    plog("H1a-11 am p2 result install=0x%08lx", (unsigned long)res);
}

/* Part 3, last: the lock test. It runs to its end whatever the first cancel answers. */
static void am_part3(void)
{
    AmReads r;
    Handle h1 = 0, h2 = 0;
    am_reads(&r, "p3_start");
    Result s1 = am_start("p3a", &h1);
    if (R_SUCCEEDED(s1))
        (void)am_cancel("p3a", h1);
    if (am_invalid_state(s1))
    {
        plog("H1a-11 am p3 AM refused before the test (first start answered InvalidState): no second start");
    }
    else
    {
        Result s2 = am_start("p3b", &h2); /* the measurement */
        plog("H1a-11 am p3 second_start res=0x%08lx", (unsigned long)s2);
        if (R_SUCCEEDED(s2))
            (void)am_cancel("p3b", h2);
    }
    am_reads(&r, "p3_end"); /* after part 3 only reads */
}

static bool am_enter(const char *name)
{
    memset(&g_am, 0, sizeof g_am);
    Result res = amInit();
    plog("H1a-11 am %s amInit res=0x%08lx", name, (unsigned long)res);
    if (R_FAILED(res))
        return false;
    g_am.open = true;
    if (R_FAILED(am_load_cia()))
    {
        plog("H1a-11 am %s cannot run: the CIA at %s is missing or does not parse", name, AM_CIA_PATH);
        return false;
    }
    return true;
}

static void am_leave(void)
{
    if (g_am.open)
    {
        amExit();
        g_am.open = false;
    }
}

static void am_run(const char *name, bool part1)
{
    if (am_enter(name) && !am_refused())
    {
        bool stopped = part1 ? am_part1() : false;
        if (!stopped)
        {
            am_part2();
            am_part3();
        }
    }
    am_leave();
}

void McpProbe_AmRetest(void)
{
    am_run("am-retest", true);
}

void McpProbe_AmRetest23(void)
{
    am_run("am-retest-2-3", false);
}

/* am-after-boot: the reads, the removal of what the probe's title left, the reads again. */
void McpProbe_AmAfterBoot(void)
{
    AmReads r;
    if (am_enter("am-after-boot"))
    {
        am_reads(&r, "boot_start");
        /* An installed title is not known to be the probe's (review B2): delete neither it nor its ticket. */
        if (r.installed == 1)
            plog("H1a-11 am boot step=refused installed=1");
        if (r.title_pending == 1)
        {
            Result d = AM_DeletePendingTitle(MEDIATYPE_SD, g_am.tid);
            plog("H1a-11 am boot step=delete_pending res=0x%08lx", (unsigned long)d);
        }
        if (r.installed == 0 && r.title_ticket == 1) /* only with no title read in this same pass */
        {
            Result d = AM_DeleteTicket(g_am.tid);
            plog("H1a-11 am boot step=delete_ticket res=0x%08lx", (unsigned long)d);
        }
        am_reads(&r, "boot_end");
    }
    am_leave();
}

#endif /* MCP_PROBE_AM */

#ifdef MCP_PROBE_NETLEVERS
const char mcp_tag_probe_netlevers[] = "T3"; /* read by McpProbe_NetLevers */

/* ---- H1a-12: the speed levers (PLAN section 2.4, 2.5, 5.4 and row H1a-12; G0 2026-11-18, rev3) ----
 * Each step is two runs of an 8 MB Wi-Fi-to-SD receive over a connection the Mac makes to port NL_PORT (its own port,
 * so the 4961 server stays out of the measurement; it is paused while this probe runs). The receiver thread (priority
 * NL_RECV_PRIO, core 1, as mcp_net) fills one half of the arena while this thread, the writer (PROBE_PRIO, core 1, as
 * mcp_work), writes the other half to the SD. At NL_CUT_MS the receiver stops, the write call in progress finishes, and
 * what is still in the buffer is dropped, not drained. The log carries the rates; the Mac script drives the rest. */
#define AM_ERR_SHORT 0xFFFF0001u /* not an AM code: a read came back short */
#define NL_PORT 4962
#define NL_FILE_PATH "/3ds-mcp/link/probe-nl.bin"
#define NL_TOTAL (8u * 1024u * 1024u)
#define NL_CUT_MS 60000u
#define NL_ARENA_ADDR 0x0E000000u
#define NL_ARENA_BIG 0x80000u
#define NL_ARENA_SMALL 0x40000u
#define NL_RECV_PRIO 0x21
#define NL_SOCKBUF 0x8000u
#define NL_ACCEPT_MS 120000u
#define NL_GATE_MS 900000u
#define NL_RUNS 2u
#define NL_JOIN_NS (3ll * 1000000000ll)
#define NL_ERR_NONBLOCK 0xFFFF0011u /* not a service code: O_NONBLOCK did not read back on the second-session socket */
#define NL_ERR_SLOT 0xFFFF0010u /* not a service code: no free sub-thread slot, or the thread was not created */

extern s32 miniSocRefCount; /* minisoc.c: the soc's reference count (Luma3DS v13.4, not in its header) */

typedef struct {
    const char *name;
    u32 block;    /* SD write size; the arena is two blocks */
    u32 recv_len; /* one receive call */
    u32 sockbuf;  /* SO_RCVBUF and SO_SNDBUF, 0 = the default */
    u8 clock;     /* (c): the 804 MHz clock and L2 */
    u8 gate;      /* (d0): Guy starts input and the debugger first */
    u8 sess2;     /* (d): the second soc:U session */
} NlStep;

static const NlStep k_nl_steps[] = {
    {"a0", 0x20000u, 0x4000u, 0, 0, 0, 0},
    {"a", 0x40000u, 0x4000u, 0, 0, 0, 0},
    {"b", 0x40000u, 0x10000u, NL_SOCKBUF, 0, 0, 0},
    {"c", 0x40000u, 0x10000u, NL_SOCKBUF, 1, 0, 0},
    {"d0", 0x40000u, 0x10000u, NL_SOCKBUF, 0, 1, 0},
    {"d", 0x40000u, 0x10000u, NL_SOCKBUF, 0, 0, 1},
};
#define NL_STEPS ((u32)(sizeof k_nl_steps / sizeof k_nl_steps[0]))

/* Shared between the receiver and the writer. state[i]: 0 = the receiver may fill half i, 1 = the writer may write it. */
static struct {
    u8 *buf[2];
    volatile u32 state[2];
    volatile u32 fill[2];
    volatile u32 stop;
    volatile u32 done;
    volatile u32 received;
    volatile int rc;
    volatile int err; /* the second session's last error code */
    int fd;
    Handle h2;
    u32 block;
    u32 recv_len;
    bool sess2;
} g_nl;

typedef struct {
    u32 bytes, writes, max_write_ms, end_ms;
    Result res;
    bool cut;
} NlStats;
static NlStats g_nls;
static u32 g_nl_arena_size;
_Static_assert(sizeof g_nl + sizeof g_nls + sizeof g_nl_arena_size <= PROBE_MISC, "the H1a statics fit PROBE_MISC");
#if MCP_PROBE_AM
_Static_assert(sizeof g_am + sizeof g_nl + sizeof g_nls + sizeof g_nl_arena_size <= PROBE_MISC, "the H1a statics fit PROBE_MISC");
#endif

/* ---- the second soc:U session (design of PLAN section 2.5): no second SOCU_Initialize, the receive IPC on that handle ---- */
/* A copy of minisoc.c's _socuipc_cmd7 (recv, no source address) on handle h. >0 bytes, 0 closed by the peer, <0 the
 * soc's negative errno or the service's result code. */
static int soc2_recv(Handle h, int fd, void *buf, u32 len)
{
    u32 *cmdbuf = getThreadCommandBuffer();
    u32 *sbuf = getThreadStaticBuffers();
    u8 tmpaddr[0x1c];
    u32 saved[2];
    memset(tmpaddr, 0, sizeof tmpaddr);
    cmdbuf[0] = IPC_MakeHeader(0x7, 4, 4);
    cmdbuf[1] = (u32)fd;
    cmdbuf[2] = len;
    cmdbuf[3] = 0;
    cmdbuf[4] = 0;
    cmdbuf[5] = IPC_Desc_CurProcessId();
    cmdbuf[7] = IPC_Desc_Buffer(len, IPC_BUFFER_W);
    cmdbuf[8] = (u32)buf;
    saved[0] = sbuf[0];
    saved[1] = sbuf[1];
    sbuf[0] = IPC_Desc_StaticBuffer(0, 0);
    sbuf[1] = (u32)tmpaddr;
    Result sent = svcSendSyncRequest(h);
    sbuf[0] = saved[0];
    sbuf[1] = saved[1];
    if (sent != 0)
        return (int)sent;
    int ret = (int)cmdbuf[1];
    if (ret == 0)
        ret = _net_convert_error((s32)cmdbuf[2]);
    return ret;
}

/* >0 bytes, 0 nothing yet, -1 error (g_nl.err says which for the second session), -2 the peer closed. */
static int nl_recv(u8 *dst, u32 len)
{
    if (!g_nl.sess2)
        return recv_some(g_nl.fd, dst, len);
    int r = soc2_recv(g_nl.h2, g_nl.fd, dst, len); /* the socket is O_NONBLOCK: no poll, which would queue behind the debugger */
    if (r > 0)
        return r;
    if (r == 0)
        return -2;
    if (r == -EWOULDBLOCK)
        return 0;
    g_nl.err = r;
    return -1;
}

static bool nl_sess2_open(void)
{
    g_nl.h2 = 0;
    g_nl.err = 0;
    srvSetBlockingPolicy(true); /* a full port is an error, not a wait; Rosalina's default is true, so it stays true */
    Result res = srvGetServiceHandle(&g_nl.h2, "soc:U");
    plog("H1a-12 net-levers sess2 srvGetServiceHandle res=0x%08lx handle=%d (no second SOCU_Initialize)", (unsigned long)res,
         g_nl.h2 != 0 ? 1 : 0);
    return R_SUCCEEDED(res) && g_nl.h2 != 0;
}

static void nl_sess2_close(void)
{
    if (g_nl.h2 != 0)
    {
        Result res = svcCloseHandle(g_nl.h2);
        plog("H1a-12 net-levers sess2 closed res=0x%08lx", (unsigned long)res);
        g_nl.h2 = 0;
    }
}

/* ---- the receiver thread ---- */
static void nl_publish(u32 half, u32 fill)
{
    if (fill == 0)
        return;
    g_nl.fill[half] = fill;
    __atomic_store_n(&g_nl.state[half], 1u, __ATOMIC_RELEASE);
}

/* Fills one half; 0 = go on, otherwise the receiver's end code (-2 closed, -1 error, -4 stalled). */
static int nl_fill_half(u32 half, u32 *total, u64 *progress)
{
    u32 fill = 0;
    int rc = 0;
    for (u32 n = 0; n < LOOP_CAP && rc == 0 && fill < g_nl.block && *total < NL_TOTAL && g_nl.stop == 0; n++)
    {
        u32 room = g_nl.recv_len;
        room = (g_nl.block - fill < room) ? g_nl.block - fill : room;
        room = (NL_TOTAL - *total < room) ? NL_TOTAL - *total : room;
        int r = nl_recv(g_nl.buf[half] + fill, room);
        if (r > 0)
        {
            fill += (u32)r;
            *total += (u32)r;
            g_nl.received = *total;
            *progress = svcGetSystemTick();
        }
        else if (r < 0)
            rc = r;
        else if (elapsed_ms(*progress) > STALL_MS)
            rc = -4;
        else
            svcSleepThread(SLEEP_SHORT_NS);
    }
    nl_publish(half, fill);
    return rc;
}

void McpProbe_NlRecv(void)
{
    u32 total = 0;
    u32 half = 0;
    int rc = 0;
    u64 progress = svcGetSystemTick();
    for (u32 n = 0; n < LOOP_CAP && rc == 0 && total < NL_TOTAL && g_nl.stop == 0; n++)
    {
        if (preTerminationRequested)
            rc = -5;
        else if (__atomic_load_n(&g_nl.state[half], __ATOMIC_ACQUIRE) != 0)
            svcSleepThread(SLEEP_SHORT_NS); /* the writer has not freed this half yet */
        else
        {
            rc = nl_fill_half(half, &total, &progress);
            half ^= 1u;
        }
    }
    g_nl.rc = rc;
    __atomic_store_n(&g_nl.done, 1u, __ATOMIC_RELEASE);
}

/* ---- the writer (this thread) ---- */
static void nl_write_half(IFile *file, u32 half, u64 t0)
{
    u64 total = 0;
    u64 w0 = svcGetSystemTick();
    Result res = IFile_Write(file, &total, g_nl.buf[half], g_nl.fill[half], 0);
    u32 wms = elapsed_ms(w0);
    if (R_SUCCEEDED(res) && total != g_nl.fill[half])
        res = AM_ERR_SHORT;
    if (R_FAILED(res))
    {
        g_nls.res = res;
        return;
    }
    g_nls.bytes += (u32)total;
    g_nls.writes++;
    g_nls.max_write_ms = wms > g_nls.max_write_ms ? wms : g_nls.max_write_ms;
    g_nls.end_ms = elapsed_ms(t0);
    __atomic_store_n(&g_nl.state[half], 0u, __ATOMIC_RELEASE);
}

static void nl_writer(IFile *file, u64 t0)
{
    u32 half = 0;
    for (u32 n = 0; n < LOOP_CAP && R_SUCCEEDED(g_nls.res); n++)
    {
        bool done = __atomic_load_n(&g_nl.done, __ATOMIC_ACQUIRE) != 0;
        bool full = __atomic_load_n(&g_nl.state[half], __ATOMIC_ACQUIRE) != 0;
        if (elapsed_ms(t0) >= NL_CUT_MS)
        {
            g_nls.cut = !(done && !full);
            break;
        }
        if (full)
        {
            nl_write_half(file, half, t0);
            half ^= 1u;
        }
        else if (done || preTerminationRequested)
            break;
        else
            svcSleepThread(SLEEP_SHORT_NS);
    }
    g_nl.stop = 1; /* the receiver stops; what is still in a half is dropped */
}

/* ---- one run ---- */
static s32 nl_spawn_recv(void)
{
    s32 slot = slot_take();
    if (slot < 0)
        return -1;
    Result res = MyThread_Create(&g_sub_thread[slot], McpProbe_NlRecv, g_sub_stack[slot], SUB_STACK, NL_RECV_PRIO, CORE_SYS);
    if (R_FAILED(res))
    {
        plog("H1a-12 net-levers receiver thread create failed res=0x%08lx", (unsigned long)res);
        return -1;
    }
    return slot;
}

/* Only a wait result of exactly 0 frees the slot (as run_limited); otherwise the thread may still use its stack. */
static bool g_nl_leaked; /* a receiver slot did not end: its buffer pointers still point into the arena */

static void nl_join_recv(s32 slot)
{
    if (svcWaitSynchronization(g_sub_thread[slot].handle, NL_JOIN_NS) == 0)
    {
        (void)svcCloseHandle(g_sub_thread[slot].handle);
        g_sub_thread[slot].handle = 0;
    }
    else
    {
        g_slot_leaked[slot] = true;
        g_nl_leaked = true;
        plog("H1a-12 net-levers receiver slot=%ld did not end: marked leaked", (long)slot);
    }
}

static bool g_nl_nonblock; /* the last accepted socket reads back O_NONBLOCK */

static void nl_client_opts(int fd, const NlStep *st)
{
    int rcv = 0, snd = 0;
    if (st->sockbuf != 0)
    {
        int v = (int)st->sockbuf;
        rcv = socSetsockopt(fd, SOL_SOCKET, SO_RCVBUF, &v, sizeof v);
        snd = socSetsockopt(fd, SOL_SOCKET, SO_SNDBUF, &v, sizeof v);
    }
    int before = socFcntl(fd, MINISOC_F_GETFL, 0);
    int set = socFcntl(fd, MINISOC_F_SETFL, (before >= 0 ? before : 0) | MINISOC_O_NONBLOCK);
    int after = socFcntl(fd, MINISOC_F_GETFL, 0);
    g_nl_nonblock = after >= 0 && (after & MINISOC_O_NONBLOCK) != 0;
    plog("H1a-12 net-levers sock step=%s rcvbuf_res=%d sndbuf_res=%d setfl=%d nonblock_bit=%d", st->name, rcv, snd, set,
         (after >= 0 && (after & MINISOC_O_NONBLOCK)) ? 1 : 0);
}

static int nl_listener(const NlStep *st)
{
    struct sockaddr_in addr;
    int one = 1;
    int fd = socSocket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0)
    {
        plog("H1a-12 net-levers listener socket failed code=%d (%s, the soc's raw code)", fd, st->name);
        return -1;
    }
    (void)socSetsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    if (st->sockbuf != 0)
    {
        int v = (int)st->sockbuf;
        (void)socSetsockopt(fd, SOL_SOCKET, SO_RCVBUF, &v, sizeof v); /* inherited by the accepted socket, and set again on it */
        (void)socSetsockopt(fd, SOL_SOCKET, SO_SNDBUF, &v, sizeof v);
    }
    memset(&addr, 0, sizeof addr);
    addr.sin_family = AF_INET;
    addr.sin_port = htons(NL_PORT);
    addr.sin_addr.s_addr = INADDR_ANY;
    /* S1-2: each call's own code is logged (net_convert_error's value, as the listener in mcp_net reports it) */
    int bound = socBind(fd, (struct sockaddr *)&addr, sizeof addr);
    int listened = bound == 0 ? socListen(fd, 1) : -1;
    if (bound != 0 || listened != 0)
    {
        plog("H1a-12 net-levers listener failed step=%s socket=%d bind=%d listen=%d (listen -1 = not tried)", st->name, fd, bound,
             listened);
        (void)socClose(fd);
        return -1;
    }
    plog("H1a-12 net-levers listener ok step=%s socket=%d bind=%d listen=%d", st->name, fd, bound, listened);
    return fd;
}

/* One connection from the Mac: a listener made for it and closed once it is accepted. 0 ok, -1 no listener, -2 none came. */
static int nl_accept(const NlStep *st, int *out_fd, u32 wait_ms)
{
    int lfd = nl_listener(st);
    int client = -1;
    u64 t0 = svcGetSystemTick();
    if (lfd < 0)
        return -1;
    for (u32 n = 0; n < LOOP_CAP && client < 0 && elapsed_ms(t0) < wait_ms && !preTerminationRequested; n++)
    {
        if (poll_one(lfd, POLLIN) > 0)
            break;
        svcSleepThread(20ll * 1000000ll);
    }
    if (poll_one(lfd, POLLIN) > 0)
        client = socAccept(lfd, NULL, NULL);
    (void)socClose(lfd);
    if (client < 0)
        return -2;
    nl_client_opts(client, st);
    *out_fd = client;
    return 0;
}

static void nl_say(int fd, const char *text)
{
    (void)send_all(fd, (const u8 *)text, (u32)strlen(text));
}

static void nl_run_report(const NlStep *st, u32 run, u32 ms, u32 flush_ms, Result flushed)
{
    u32 recv = g_nl.received;
    plog("H1a-12 net-levers run step=%s n=%lu bytes=%lu ms=%lu kibps=%lu recv=%lu dropped=%lu cut=%d", st->name,
         (unsigned long)run, (unsigned long)g_nls.bytes, (unsigned long)ms, (unsigned long)kbps(g_nls.bytes, ms),
         (unsigned long)recv, (unsigned long)(recv > g_nls.bytes ? recv - g_nls.bytes : 0), g_nls.cut ? 1 : 0);
    plog("H1a-12 net-levers run_detail step=%s n=%lu recv_rc=%d write_res=0x%08lx writes=%lu write_max_ms=%lu flush=0x%08lx flush_ms=%lu sess2_err=%d",
         st->name, (unsigned long)run, g_nl.rc, (unsigned long)g_nls.res, (unsigned long)g_nls.writes,
         (unsigned long)g_nls.max_write_ms, (unsigned long)flushed, (unsigned long)flush_ms, g_nl.err);
}

static void nl_run_go(const NlStep *st, u32 run, IFile *file, int cfd, u32 block)
{
    char hello[64];
    g_nl.state[0] = 0;
    g_nl.state[1] = 0;
    memset(&g_nls, 0, sizeof g_nls);
    g_nl.stop = g_nl.done = g_nl.received = 0;
    g_nl.fill[0] = g_nl.fill[1] = 0;
    g_nl.rc = 0;
    g_nl.fd = cfd;
    g_nl.block = block;
    g_nl.recv_len = st->recv_len;
    g_nl.buf[0] = (u8 *)NL_ARENA_ADDR;
    g_nl.buf[1] = (u8 *)(NL_ARENA_ADDR + block);
    (void)sprintf(hello, "NL1 step=%s run=%lu go\n", st->name, (unsigned long)run);
    nl_say(cfd, hello);
    u64 t0 = svcGetSystemTick();
    s32 slot = nl_spawn_recv();
    if (slot >= 0)
        nl_writer(file, t0);
    u32 ms = elapsed_ms(t0);
    if (slot >= 0)
        nl_join_recv(slot);
    else
        g_nls.res = NL_ERR_SLOT;
    u64 f0 = svcGetSystemTick();
    Result flushed = IFile_Flush(file);
    nl_run_report(st, run, ms, elapsed_ms(f0), flushed);
}

static void nl_run(const NlStep *st, u32 run, u32 block)
{
    IFile file = {0};
    int cfd = -1;
    int accepted = nl_accept(st, &cfd, NL_ACCEPT_MS);
    if (accepted != 0)
    {
        plog("H1a-12 net-levers run step=%s n=%lu failed accept=%d", st->name, (unsigned long)run, accepted);
        return;
    }
    if (g_nl.sess2 && !g_nl_nonblock) /* a receive with no poll would block: refuse the run, the code is recorded */
    {
        plog("H1a-12 net-levers run step=%s n=%lu failed code=0x%08lx nonblock_bit=0 on the second session", st->name,
             (unsigned long)run, (unsigned long)NL_ERR_NONBLOCK);
        (void)socClose(cfd);
        return;
    }
    Result open = sd_open(&file, NL_FILE_PATH, FS_OPEN_WRITE | FS_OPEN_CREATE);
    Result sized = R_SUCCEEDED(open) ? IFile_SetSize(&file, 0) : open;
    if (R_FAILED(sized))
        plog("H1a-12 net-levers run step=%s n=%lu failed open=0x%08lx setsize=0x%08lx", st->name, (unsigned long)run,
             (unsigned long)open, (unsigned long)sized);
    else
        nl_run_go(st, run, &file, cfd, block);
    if (R_SUCCEEDED(open))
        (void)IFile_Close(&file); /* only a file that did open is closed */
    (void)socClose(cfd);
}

/* ---- (c): the clock pair of PLAN section 5.4 ---- */
typedef struct {
    s64 v[3]; /* clock, the higher clock, L2 */
    Result res;
} NlClock;

static bool nl_app_running(void)
{
    return osGetMemRegionUsed(MEMREGION_APPLICATION) != 0; /* 0 at HOME (H0-6) */
}

static void nl_clock_read(NlClock *c, const char *when)
{
    c->res = 0;
    for (u32 i = 0; i < 3u; i++)
    {
        c->v[i] = 0;
        Result r = svcGetSystemInfo(&c->v[i], 0x10001u, (s32)i);
        if (R_FAILED(r) && R_SUCCEEDED(c->res))
            c->res = r;
    }
    plog("H1a-12 net-levers clock when=%s clk=%ld higher=%ld l2=%ld res=0x%08lx", when, (long)c->v[0], (long)c->v[1],
         (long)c->v[2], (unsigned long)c->res);
}

static bool nl_clock_boost(NlClock *saved)
{
    NlClock now;
    nl_clock_read(saved, "before_c");
    if (R_FAILED(saved->res))
    {
        plog("H1a-12 net-levers step=c skipped: the clock cannot be read");
        return false;
    }
    Result res = svcKernelSetState(10, 3u); /* bit 0 the high clock, bit 1 L2 */
    plog("H1a-12 net-levers clock boost svcKernelSetState(10,3) res=0x%08lx", (unsigned long)res);
    nl_clock_read(&now, "during_c");
    return R_SUCCEEDED(res);
}

/* Puts the saved mode back, only if no app has started since. Logs both triples and whether they are equal. */
static void nl_clock_restore(const NlClock *saved)
{
    NlClock after;
    if (nl_app_running())
    {
        plog("H1a-12 net-levers clock restore skipped: an app started during (c)");
        return;
    }
    u32 mask = (saved->v[2] != 0 ? 2u : 0u) | (saved->v[0] != 268 ? 1u : 0u);
    Result res = svcKernelSetState(10, mask);
    plog("H1a-12 net-levers clock restore svcKernelSetState(10,%lu) res=0x%08lx", (unsigned long)mask, (unsigned long)res);
    nl_clock_read(&after, "after_restore");
    plog("H1a-12 net-levers clock triple_equal=%d",
         (R_SUCCEEDED(after.res) && after.v[0] == saved->v[0] && after.v[1] == saved->v[1] && after.v[2] == saved->v[2]) ? 1 : 0);
}

/* ---- (d0): Guy starts input and the debugger with this probe's buffered sockets open ---- */
static bool nl_gate(const NlStep *st)
{
    int cfd = -1;
    char line[48];
    u8 key = 0;
    bool go = false;
    int accepted = nl_accept(st, &cfd, NL_ACCEPT_MS);
    if (accepted != 0)
    {
        plog("H1a-12 net-levers gate step=%s failed accept=%d", st->name, accepted);
        return false;
    }
    (void)sprintf(line, "NL1 gate=%s\n", st->name);
    nl_say(cfd, line);
    plog("H1a-12 net-levers gate step=%s waiting: Guy opens the menu, starts input and the debugger, closes the menu", st->name);
    for (u32 n = 0; n < NL_GATE_MS / 100u && !go && !preTerminationRequested; n++)
    {
        int r = recv_some(cfd, &key, 1);
        go = r > 0;
        if (r < 0)
            break;
        if (!go)
            svcSleepThread(100ll * 1000000ll);
    }
    bool open_ok = poll_one(cfd, POLLOUT) >= 0; /* the buffered socket still answers after both started */
    (void)socClose(cfd);
    bool shut = wait_menu_shut();
    plog("H1a-12 net-levers gate step=%s go=%d menu_shut=%d soc_refs=%ld soc_enabled=%d buffers_set_socket_alive=%d", st->name,
         go ? 1 : 0, shut ? 1 : 0, (long)miniSocRefCount, miniSocEnabled ? 1 : 0, open_ok ? 1 : 0);
    return go && shut;
}

/* ---- the arena ---- */
static bool nl_map_arena(void)
{
    static const u32 sizes[2] = {NL_ARENA_BIG, NL_ARENA_SMALL};
    g_nl_arena_size = 0;
    for (u32 k = 0; k < 2u && g_nl_arena_size == 0; k++)
    {
        u32 out = 0;
        u32 free_sys = osGetMemRegionFree(MEMREGION_SYSTEM);
        if (free_sys < sizes[k] || free_sys - sizes[k] < HOLD_FLOOR)
        {
            plog("H1a-12 net-levers arena size=0x%lx refused_by_floor free=%lu floor=%lu", (unsigned long)sizes[k],
                 (unsigned long)free_sys, (unsigned long)HOLD_FLOOR);
            continue;
        }
        Result res = svcControlMemoryEx(&out, NL_ARENA_ADDR, 0, sizes[k], MEMOP_ALLOC | MEMOP_REGION_SYSTEM,
                                        MEMPERM_READ | MEMPERM_WRITE, true);
        plog("H1a-12 net-levers arena map addr=0x%08lx size=0x%lx res=0x%08lx got=0x%08lx", (unsigned long)NL_ARENA_ADDR,
             (unsigned long)sizes[k], (unsigned long)res, (unsigned long)out);
        if (R_SUCCEEDED(res) && out == NL_ARENA_ADDR)
            g_nl_arena_size = sizes[k];
    }
    plog("H1a-12 net-levers arena kept=0x%lx big=%d", (unsigned long)g_nl_arena_size, g_nl_arena_size == NL_ARENA_BIG ? 1 : 0);
    return g_nl_arena_size != 0;
}

static void nl_unmap_arena(void)
{
    u32 out = 0;
    Result res = svcControlMemoryEx(&out, NL_ARENA_ADDR, 0, g_nl_arena_size, MEMOP_FREE, MEMPERM_DONTCARE, false);
    plog("H1a-12 net-levers arena free res=0x%08lx", (unsigned long)res);
    g_nl_arena_size = 0;
}

/* ---- the steps ---- */
static void nl_step(const NlStep *st, bool *gate_ok)
{
    NlClock saved;
    bool boosted = false;
    u32 block = (st->block * 2u <= g_nl_arena_size) ? st->block : g_nl_arena_size / 2u;
    plog("H1a-12 net-levers step=%s begin block=%lu recv_len=%lu sockbuf=%lu arena=%lu clock=%d gate=%d sess2=%d over_b_as_built=%d",
         st->name, (unsigned long)block, (unsigned long)st->recv_len, (unsigned long)st->sockbuf,
         (unsigned long)g_nl_arena_size, st->clock, st->gate, st->sess2, (st->clock || st->gate || st->sess2) ? 1 : 0);
    if (st->gate)
        *gate_ok = nl_gate(st);
    if ((st->gate || st->sess2) && !*gate_ok)
    {
        plog("H1a-12 net-levers step=%s skipped: input and the debugger were not started", st->name);
        return;
    }
    if (st->clock)
    {
        if (nl_app_running())
        {
            plog("H1a-12 net-levers step=c skipped: an app runs (APP used=%lu)",
                 (unsigned long)osGetMemRegionUsed(MEMREGION_APPLICATION));
            return;
        }
        boosted = nl_clock_boost(&saved);
        if (!boosted)
            return;
    }
    g_nl.sess2 = false;
    if (!st->sess2 || nl_sess2_open())
    {
        g_nl.sess2 = st->sess2 != 0;
        for (u32 run = 1; run <= NL_RUNS && !preTerminationRequested && !g_nl_leaked; run++)
            nl_run(st, run, block);
        g_nl.sess2 = false;
        nl_sess2_close();
    }
    else
        plog("H1a-12 net-levers step=d: the second session did not open; the lever is dead");
    if (boosted)
        nl_clock_restore(&saved);
}

void McpProbe_NetLevers(void)
{
    bool gate_ok = false;
    (void)*(const volatile char *)mcp_tag_probe_netlevers;
    if (!net_up())
    {
        plog("H1a-12 net-levers not run: network not available");
        return;
    }
    plog("H1a-12 net-levers begin port=%d cut_ms=%lu total=%lu runs=%lu recv_prio=0x%x writer_prio=0x%x core=%d", NL_PORT,
         (unsigned long)NL_CUT_MS, (unsigned long)NL_TOTAL, (unsigned long)NL_RUNS, NL_RECV_PRIO, PROBE_PRIO, CORE_SYS);
    if (g_nl_leaked)
    {
        plog("H1a-12 net-levers not run: an earlier receiver leaked and its arena is still mapped");
        return;
    }
    g_server_hold = 1;
    if (nl_map_arena())
    {
        for (u32 i = 0; i < NL_STEPS && !preTerminationRequested && !g_nl_leaked; i++)
            nl_step(&k_nl_steps[i], &gate_ok);
        if (g_nl_leaked) /* a leaked receiver may still write into it: the arena stays mapped, nothing reuses it this boot */
            plog("H1a-12 net-levers arena kept: receiver leaked");
        else
            nl_unmap_arena();
    }
    if (!g_nl_leaked)
        g_server_hold = 0;
    plog("H1a-12 net-levers all steps done");
}

#endif /* MCP_PROBE_NETLEVERS */

/* ---- the table, the probe thread, the page's entry points ---- */
static const ProbeDef k_probes[] = {
#if MCP_PROBE_MEM
    {"mem", "H0-6", McpProbe_Mem},
#endif
#if MCP_PROBE_THREADS
    {"threads", "H0-7", McpProbe_Threads},
#endif
#if MCP_PROBE_SERVICES
    {"services", "H0-8", McpProbe_Services},
    {"am-cancel", "H0-8b", McpProbe_AmCancel},
#endif
#if MCP_PROBE_NET
    {"net", "H0-9", McpProbe_Net},
#endif
#if MCP_PROBE_HOLD
    {"hold", "H0-11", McpProbe_Hold},
#endif
#if MCP_PROBE_AM
    {"am-retest", "H1a-11", McpProbe_AmRetest},
    {"am-retest-2-3", "H1a-11", McpProbe_AmRetest23},
    {"am-after-boot", "H1a-11", McpProbe_AmAfterBoot},
#endif
#ifdef MCP_PROBE_NETLEVERS
    {"net-levers", "H1a-12", McpProbe_NetLevers},
#endif
    {"", "", 0}, /* keeps the table non-empty when every probe is switched off; never listed (PROBE_COUNT drops it) */
};
/* a variable, not a constant: with every probe switched off the count is 0 and `index < 0` would trip -Wtype-limits */
static const u32 g_probe_count = (u32)(sizeof k_probes / sizeof k_probes[0]) - 1u;
#define PROBE_COUNT g_probe_count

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
    (void)*(const volatile char *)mcp_tag_tool_probe;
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
        /* g_busy drops a few instructions before the thread returns: wait for it before its stack is reused */
        if (svcWaitSynchronization(g_probe_thread.handle, 1000000000ll) != 0)
        {
            plog("probe %s refused: the previous probe thread has not ended", k_probes[index].name);
            g_busy = 0;
            return;
        }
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

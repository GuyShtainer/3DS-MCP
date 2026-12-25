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
#ifdef MCP_PROBE_SENSE
#include "plat.h"
#include "sense_probe.h"
#endif
#ifdef MCP_PROBE_SETSENSE
#include "menus/sysconfig.h" /* currVolumeSliderOverride, read only */
#include "sense_probe.h"
#endif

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

#ifdef MCP_PROBE_SETSENSE
/* ---- NH-B1: does a written value stay? (NOHANDS-PLAN B1; rows N5 and N6; debug set h1b-setsense only) ----
 * Four probes, one per value: the 3D slider and the headset byte of the shared page, the codec's loudness registers and
 * its output route. sense_probe.c holds the order (originals, write, a look every 20 ms, restore) and the lines; here are
 * only the console's reads and writes. The restore runs on every way out. The codec session is the probe's own, opened and
 * closed per probe (never libctru's shared cdc:CHK handle). Luma's forceAudioOutput is never called and the menu's saved
 * volume is never written (it is read, for the log). */
const char mcp_tag_probe_setsense[] = "SS"; /* read by every probe of this group */

#define SS_SHARED_SLIDER 0x1FF81080u  /* float */
#define SS_SHARED_HEADSET 0x1FF810C0u /* byte */
#define SS_LOOK_NS (20ll * 1000000ll)
#define SS_LOOK_MS 60000u
#define SS_STEP_MS 5000u
#define SS_CODEC_REG(page, reg) (((u32)(page) << 8) | (u32)(reg))
#define SS_PENDING 12u /* between two result lines: at most a phase's 5 writes, the one rewrite and the 5 restores */

typedef struct
{
    const char *row, *name;
    u32 reg_id[SENSE_HOLD_REGS];
    Handle cdc; /* 0: the values are in the shared page */
    u64 t0;
    u32 reads, read_failed, min_us, max_us;
    u64 sum_us;
    u32 pending; /* write calls not yet logged */
    struct
    {
        u32 reg, wrote, res, us;
    } call[SS_PENDING];
} SsCtx;

static void ss_emit(SenseLine *l)
{
    const char *s = sense_line_end(l);
    if (s != NULL)
        plog("%s", s);
}

/* The write calls' lines. They are logged here and not in the write itself: an SD append there would sit between the
 * write and the first look and move every first_ms. */
static void ss_flush(SsCtx *c)
{
    for (u32 i = 0; i < c->pending && i < SS_PENDING; i++)
    {
        char buf[SENSE_LINE_MAX + 24u];
        SenseLine l;
        sense_line_begin(&l, buf, sizeof buf, c->row, c->name, "call");
        sense_line_hex(&l, "reg", c->call[i].reg);
        sense_line_hex(&l, "wrote", c->call[i].wrote);
        sense_line_hex(&l, "res", c->call[i].res);
        sense_line_dec(&l, "us", c->call[i].us);
        ss_emit(&l);
    }
    c->pending = 0;
}

void sense_io_line(void *ctx, const char *line)
{
    ss_flush(ctx);
    plog("%s", line);
}

static u32 ss_us(u64 from)
{
    return (u32)((svcGetSystemTick() - from) * 1000000ull / SYSCLOCK_ARM11);
}

/* cdc:CHK ReadRegisters2 (command 2) and WriteRegisters2 (command 4) on the probe's own handle, one byte, as libctru's
 * CDCCHK_ReadRegisters2 / CDCCHK_WriteRegisters2 send them. */
static Result ss_cdc(Handle h, bool write, u32 id, u8 *value)
{
    u32 *cmdbuf = getThreadCommandBuffer();
    u32 *staticbufs = getThreadStaticBuffers();
    u32 save0 = staticbufs[0], save1 = staticbufs[1];
    cmdbuf[0] = write ? IPC_MakeHeader(0x4, 3, 2) : IPC_MakeHeader(0x2, 3, 0);
    cmdbuf[1] = id >> 8;   /* page */
    cmdbuf[2] = id & 0xFFu; /* register */
    cmdbuf[3] = 1;
    if (write)
    {
        cmdbuf[4] = IPC_Desc_StaticBuffer(1, 0);
        cmdbuf[5] = (u32)value;
    }
    else
    {
        staticbufs[0] = IPC_Desc_StaticBuffer(1, 0);
        staticbufs[1] = (u32)value;
    }
    Result res = svcSendSyncRequest(h);
    staticbufs[0] = save0;
    staticbufs[1] = save1;
    return R_SUCCEEDED(res) ? (Result)cmdbuf[1] : res;
}

int sense_io_read(void *ctx, uint32_t i, uint32_t *v)
{
    SsCtx *c = ctx;
    u64 from = svcGetSystemTick();
    Result res = 0;
    if (c->cdc != 0)
    {
        u8 b = 0;
        res = ss_cdc(c->cdc, false, c->reg_id[i], &b);
        *v = b;
    }
    else if (c->reg_id[i] == SS_SHARED_SLIDER)
        *v = *(volatile u32 *)SS_SHARED_SLIDER; /* the float's bits */
    else
        *v = *(volatile u8 *)SS_SHARED_HEADSET;
    u32 us = ss_us(from);
    c->reads++;
    c->sum_us += us;
    c->min_us = us < c->min_us ? us : c->min_us;
    c->max_us = us > c->max_us ? us : c->max_us;
    if (R_FAILED(res))
        c->read_failed++;
    return R_FAILED(res) ? -1 : 0;
}

int sense_io_write(void *ctx, uint32_t i, uint32_t v)
{
    SsCtx *c = ctx;
    u64 from = svcGetSystemTick();
    Result res = 0;
    if (c->cdc != 0)
    {
        u8 b = (u8)v;
        res = ss_cdc(c->cdc, true, c->reg_id[i], &b);
    }
    else if (c->reg_id[i] == SS_SHARED_SLIDER)
        *(volatile u32 *)SS_SHARED_SLIDER = v;
    else
        *(volatile u8 *)SS_SHARED_HEADSET = (u8)v;
    u32 us = ss_us(from);
    if (c->pending < SS_PENDING)
    {
        c->call[c->pending].reg = c->reg_id[i];
        c->call[c->pending].wrote = v;
        c->call[c->pending].res = (u32)res;
        c->call[c->pending].us = us;
        c->pending++;
    }
    return R_FAILED(res) ? -1 : 0;
}

uint32_t sense_io_ms(void *ctx)
{
    return (uint32_t)((svcGetSystemTick() - ((SsCtx *)ctx)->t0) / MS_TICKS);
}

void sense_io_wait(void *ctx)
{
    (void)ctx;
    svcSleepThread(SS_LOOK_NS);
}

int sense_io_stop(void *ctx)
{
    (void)ctx;
    return preTerminationRequested ? 1 : 0;
}

static void ss_plan(SenseHoldPlan *p, SsCtx *c, const char *row, const char *name, u32 regs, const u32 *ids)
{
    (void)*(const volatile char *)mcp_tag_probe_setsense;
    memset(c, 0, sizeof *c);
    memset(p, 0, sizeof *p);
    c->row = p->row = row;
    c->name = p->name = name;
    c->min_us = 0xFFFFFFFFu;
    c->t0 = svcGetSystemTick();
    p->regs = regs;
    for (u32 i = 0; i < regs && i < SENSE_HOLD_REGS; i++)
        c->reg_id[i] = p->reg_id[i] = ids[i];
}

/* The probe's own cdc:CHK session. false = logged, and the probe ends with nothing written. */
static bool ss_open_codec(SsCtx *c)
{
    srvSetBlockingPolicy(true); /* a full port is an error, not a wait; Rosalina's default is true, so it stays true */
    Result res = srvGetServiceHandle(&c->cdc, "cdc:CHK");
    char buf[SENSE_LINE_MAX + 24u];
    SenseLine l;
    sense_line_begin(&l, buf, sizeof buf, c->row, c->name, "open");
    sense_line_hex(&l, "res", (u32)res);
    ss_emit(&l);
    if (R_FAILED(res))
        c->cdc = 0;
    return c->cdc != 0;
}

/* Runs the plan, logs the read calls' times, closes the codec session. */
static void ss_finish(SsCtx *c, const SenseHoldPlan *p, const u32 *orig)
{
    (void)sense_hold_run(c, p, orig);
    ss_flush(c);
    char buf[SENSE_LINE_MAX + 24u];
    SenseLine l;
    sense_line_begin(&l, buf, sizeof buf, c->row, c->name, "calls");
    sense_line_dec(&l, "reads", c->reads);
    sense_line_dec(&l, "failed", c->read_failed);
    sense_line_dec(&l, "min_us", c->reads != 0u ? c->min_us : 0u);
    sense_line_dec(&l, "max_us", c->max_us);
    sense_line_dec(&l, "avg_us", c->reads != 0u ? (u32)(c->sum_us / c->reads) : 0u);
    ss_emit(&l);
}

static void ss_close(SsCtx *c)
{
    if (c->cdc != 0)
        (void)svcCloseHandle(c->cdc);
    c->cdc = 0;
}

static void McpProbe_Slider(void)
{
    static const u32 ids[1] = {SS_SHARED_SLIDER};
    SsCtx c;
    SenseHoldPlan p;
    u32 orig[SENSE_HOLD_REGS];
    ss_plan(&p, &c, "N5", "slider", 1u, ids);
    if (sense_hold_orig(&c, &p, orig) != 0)
        return;
    p.phases = 1u;
    p.phase[0].val[0] = 0x3F800000u; /* 1.0f */
    p.phase[0].look_ms = SS_LOOK_MS;
    p.rewrite_once = 1;
    ss_finish(&c, &p, orig);
}

static void McpProbe_Headset(void)
{
    static const u32 ids[1] = {SS_SHARED_HEADSET};
    SsCtx c;
    SenseHoldPlan p;
    u32 orig[SENSE_HOLD_REGS];
    ss_plan(&p, &c, "N5", "headset", 1u, ids);
    if (sense_hold_orig(&c, &p, orig) != 0)
        return;
    p.phases = 1u;
    p.phase[0].val[0] = orig[0] != 0u ? 0u : 1u; /* the opposite of what it holds */
    p.phase[0].look_ms = SS_LOOK_MS;
    ss_finish(&c, &p, orig);
}

static void McpProbe_Loudness(void)
{
    static const u32 ids[SENSE_HOLD_REGS] = {SS_CODEC_REG(0, 65), SS_CODEC_REG(0, 66), SS_CODEC_REG(100, 123),
                                             SS_CODEC_REG(0, 116), SS_CODEC_REG(100, 49)};
    static const u32 percent[SENSE_HOLD_PHASES] = {10u, 50u, 100u, 50u};
    SsCtx c;
    SenseHoldPlan p;
    u32 orig[SENSE_HOLD_REGS], fixed[SENSE_HOLD_REGS];
    ss_plan(&p, &c, "N6", "loudness", SENSE_HOLD_REGS, ids);
    if (!ss_open_codec(&c))
        return;
    if (sense_hold_orig(&c, &p, orig) == 0)
    {
        char buf[SENSE_LINE_MAX + 24u];
        SenseLine l;
        sense_line_begin(&l, buf, sizeof buf, c.row, c.name, "menu");
        sense_line_sdec(&l, "override", currVolumeSliderOverride);
        ss_emit(&l);
        sense_loud_fixed(orig[3], orig[4], fixed);
        for (u32 i = 0; i < SENSE_HOLD_REGS; i++)
        {
            sense_line_begin(&l, buf, sizeof buf, c.row, c.name, "fixed");
            sense_line_hex(&l, "reg", ids[i]);
            sense_line_hex(&l, "fixed", fixed[i]);
            sense_line_hex(&l, "orig", orig[i]);
            sense_line_dec(&l, "differs", fixed[i] != orig[i] ? 1u : 0u);
            ss_emit(&l);
        }
        p.phases = SENSE_HOLD_PHASES;
        for (u32 k = 0; k < SENSE_HOLD_PHASES; k++)
        {
            sense_loud_values(percent[k], orig[3], orig[4], p.phase[k].val);
            p.phase[k].look_ms = k + 1u < SENSE_HOLD_PHASES ? SS_STEP_MS : SS_LOOK_MS;
        }
        ss_finish(&c, &p, orig);
    }
    ss_close(&c);
}

static void McpProbe_Route(void)
{
    static const u32 ids[1] = {SS_CODEC_REG(100, 69)};
    SsCtx c;
    SenseHoldPlan p;
    u32 orig[SENSE_HOLD_REGS];
    ss_plan(&p, &c, "N6", "route", 1u, ids);
    if (!ss_open_codec(&c))
        return;
    if (sense_hold_orig(&c, &p, orig) == 0)
    {
        p.phases = 2u;
        p.phase[0].val[0] = 0x20u; /* speakers (Luma shell.c forceAudioOutput, option 2) */
        p.phase[1].val[0] = 0x30u; /* headphones (option 1) */
        p.phase[0].look_ms = p.phase[1].look_ms = SS_LOOK_MS;
        ss_finish(&c, &p, orig);
    }
    ss_close(&c);
}
#endif /* MCP_PROBE_SETSENSE */

#ifdef MCP_PROBE_SENSE
/* ---- SN-1: the sensor probes (SENSORS.md 25.9a; rows H1b-15 to H1b-20; debug set h1b-sense only) ----
 * Each probe writes result lines of numbers and codes only (sense_probe.c writes them and refuses anything else). No
 * picture, sound, motion sample, step count, tag field or network name is kept: only counts, checksums, flags and codes.
 * Every path puts the power state back, closes every handle it opened and zeroes and frees the arena at SN_ARENA_ADDR.
 * The holder check never captures through a stolen session: the stolen handle gets one read-only status call, then closes. */
const char mcp_tag_probe_sense[] = "S1"; /* read by every sense probe (one macro) */
#define SN_TAG() ((void)*(const volatile char *)mcp_tag_probe_sense)

#define SN_ARENA_ADDR 0x0E400000u
#define SN_ARENA_SIZE 0x96000u
#define SN_FRAME_BYTES (320u * 240u * 2u)
#define SN_FRAMES 8u
#define SN_MIC_BLOCK 0x9000u /* 1 s at 16,360 Hz is 32,720 B; the last 4 bytes are the mic's offset word */
#define SN_BIT_CAM 0u
#define SN_BIT_MIC 3u
#define SN_BIT_PTM 4u
#define SN_BIT_NFC 5u
#define SN_BIT_NET 6u
#define SN_BIT_IR 7u
#define SN_OPEN_MAX 8u
#define SN_WAIT_NS(ms) ((s64)(ms) * 1000000ll)
/* The nwm::INF scan command's layout is not confirmed (only libctru's nwm::UDS variant is known). With 0 the probe opens the
 * port and reports the codes but sends no scan; the line review turns it to 1 once the layout is checked (UNVERIFIED). */
#ifndef SN_SCAN_LAYOUT_VERIFIED
#define SN_SCAN_LAYOUT_VERIFIED 0
#endif

static struct {
    bool arena_up;   /* the arena is mapped */
    bool arena_kept; /* a free failed or a mic block could not be unmapped: nothing may reuse it this boot */
} g_sn;
_Static_assert(sizeof g_sn <= PROBE_MISC, "the sense statics fit PROBE_MISC");

#define SN_LINE(l, buf, row, name, kind)                  \
    char buf[SENSE_LINE_MAX + 24u];                       \
    SenseLine l;                                          \
    sense_line_begin(&l, buf, sizeof buf, row, name, kind)

static void sn_emit(SenseLine *l)
{
    const char *s = sense_line_end(l);
    if (s != NULL)
        plog("%s", s);
    else
        plog("%.6s sense line refused (a key, a word or the length)", l->buf != NULL ? l->buf : "H1b");  /* the row: the line's first word */
}

static bool sn_stop(void)
{
    return preTerminationRequested;
}

static Result sn_open(Handle *h, const char *name)
{
    *h = 0;
    return srvGetServiceHandle(h, name);
}

static Result sn_steal(Handle *h, const char *name)
{
    *h = 0;
    return svcControlService(SERVICEOP_STEAL_CLIENT_SESSION, h, name);
}

static void sn_close(Handle *h)
{
    if (*h != 0)
        (void)svcCloseHandle(*h);
    *h = 0;
}

/* ---- qtm:s luminance on a PRIVATE handle (SN-1 review S1) ----
 * libctru's qtm globals (the session handle and its refcount) are shared with Rosalina, which writes a stolen qtm:sp session
 * straight into the global handle: the library's init, exit and wrappers would overwrite and then close it. The probe never calls them: it
 * opens its own session and sends GetCameraLuminance (0x402,0,0) as qtm.c QTMS_GetCameraLuminance does (result cmdbuf[1],
 * the float in cmdbuf[2]). */
static Result sn_qtm_open(Handle *h)
{
    return sn_open(h, "qtm:s");
}

static Result sn_qtm_lux(Handle h, float *out)
{
    u32 *cmdbuf = getThreadCommandBuffer();
    Result r;
    cmdbuf[0] = IPC_MakeHeader(0x402, 0, 0);
    r = svcSendSyncRequest(h);
    if (R_FAILED(r))
        return r;
    r = (Result)cmdbuf[1];
    if (R_SUCCEEDED(r))
        memcpy(out, &cmdbuf[2], sizeof(float));
    return r;
}

/* lux as hundredths, clamped first: a NaN or a huge value must not reach the float to int cast (review N11) */
static int32_t sn_lux_x100(float lux)
{
    float v = lux * 100.0f;
    if (!(v == v)) /* NaN */
        return 0;
    if (v > 2000000000.0f)
        return 2000000000;
    if (v < -2000000000.0f)
        return -2000000000;
    return (int32_t)v;
}

/* ---- the arena ---- */
static bool sn_arena_map(const char *row, const char *name)
{
    u32 out = 0;
    u32 free_sys = osGetMemRegionFree(MEMREGION_SYSTEM);
    Result res = 0, flush = 0xFFFFFFFFu;
    bool ok = false;
    if (g_sn.arena_kept)
    {
        SN_LINE(l, b, row, name, "arena");
        sense_line_dec(&l, "kept", 1u);
        sn_emit(&l);
        return false;
    }
    if (free_sys < SN_ARENA_SIZE || free_sys - SN_ARENA_SIZE < HOLD_FLOOR)
        res = 0xFFFFFFFEu; /* refused by the floor test, not by the kernel */
    else
    {
        res = svcControlMemoryEx(&out, SN_ARENA_ADDR, 0, SN_ARENA_SIZE, MEMOP_ALLOC | MEMOP_REGION_SYSTEM,
                                 MEMPERM_READ | MEMPERM_WRITE, true);
        ok = R_SUCCEEDED(res) && out == SN_ARENA_ADDR;
        if (ok)
        {
            g_sn.arena_up = true;
            memset((void *)SN_ARENA_ADDR, 0, SN_ARENA_SIZE);
            /* the zeroing leaves dirty lines in L1 (and L2): clean them to RAM before any DMA writes underneath (review S4) */
            flush = svcFlushProcessDataCache(CUR_PROCESS_HANDLE, SN_ARENA_ADDR, SN_ARENA_SIZE);
        }
    }
    SN_LINE(l, b, row, name, "arena");
    sense_line_hex(&l, "res", (u32)res);
    sense_line_hex(&l, "flush", (u32)flush);
    sense_line_dec(&l, "free_kb", free_sys >> 10);
    sense_line_dec(&l, "up", ok ? 1u : 0u);
    sn_emit(&l);
    return ok;
}

/* zero first, then give back; a free that fails keeps the arena marked so nothing reuses it */
static void sn_arena_free(const char *row, const char *name)
{
    u32 out = 0;
    Result res;
    if (!g_sn.arena_up)
        return;
    memset((void *)SN_ARENA_ADDR, 0, SN_ARENA_SIZE);
    res = svcControlMemoryEx(&out, SN_ARENA_ADDR, 0, SN_ARENA_SIZE, MEMOP_FREE, MEMPERM_DONTCARE, false);
    if (R_SUCCEEDED(res))
        g_sn.arena_up = false;
    else
        g_sn.arena_kept = true;
    SN_LINE(l, b, row, name, "arena-free");
    sense_line_hex(&l, "res", (u32)res);
    sn_emit(&l);
}

/* ---- the holder check (SENSORS.md 25.5, 25.6) ---- */
#define SN_STATUS_NONE 0
#define SN_STATUS_CAM 1 /* CAMU_IsBusy on both ports */
#define SN_STATUS_MIC 2 /* MICU_IsSampling */

static Result sn_status(Handle h, int kind, int *busy)
{
    u32 *cmdbuf = getThreadCommandBuffer();
    Result first = 0;
    *busy = 0;
    if (kind == SN_STATUS_CAM)
    {
        for (u32 port = PORT_CAM1; port <= PORT_CAM2; port <<= 1)
        {
            cmdbuf[0] = IPC_MakeHeader(0x3, 1, 0); /* IsBusy(port) */
            cmdbuf[1] = port;
            Result r = svcSendSyncRequest(h);
            if (R_SUCCEEDED(r))
                r = (Result)cmdbuf[1];
            if (R_SUCCEEDED(r) && (cmdbuf[2] & 0xFFu) != 0u)
                *busy = 1;
            if (R_FAILED(r) && first == 0)
                first = r;
        }
        return first;
    }
    if (kind == SN_STATUS_MIC)
    {
        cmdbuf[0] = IPC_MakeHeader(0x6, 0, 0); /* IsSampling */
        Result r = svcSendSyncRequest(h);
        if (R_SUCCEEDED(r))
            r = (Result)cmdbuf[1];
        if (R_SUCCEEDED(r) && (cmdbuf[2] & 0xFFu) != 0u)
            *busy = 1;
        return r;
    }
    return 0;
}

static SenseHolderOut sn_check(u8 bit, u8 port, const char *name, int kind, int sysholder, int presence, u32 *steal_out)
{
    SenseHolderIn in;
    Handle h = 0;
    memset(&in, 0, sizeof in);
    in.steal_code = (u32)sn_steal(&h, name);
    in.system_holder = sysholder;
    in.presence_only = presence;
    if (in.steal_code == 0u && h != 0)
    {
        if (!presence && kind != SN_STATUS_NONE)
        {
            in.status_made = 1;
            in.status_code = (u32)sn_status(h, kind, &in.status_busy);
            if (in.status_code != 0u && kind == SN_STATUS_CAM)
            {
                /* the stolen session would not answer: the four camera ports drive the same hardware, so read IsBusy on a
                 * session of cam:u (review S3) */
                Handle u = 0;
                if (R_SUCCEEDED(sn_open(&u, "cam:u")))
                {
                    in.status_busy = 0;
                    in.status_code = (u32)sn_status(u, kind, &in.status_busy);
                }
                sn_close(&u);
            }
        }
    }
    sn_close(&h);
    if (steal_out != NULL)
        *steal_out = in.steal_code;
    return sense_holder_decide(bit, port, &in);
}

typedef struct {
    const char *name;
    u8 port, bit;
    int status, sysholder;
} SnPort;

static const SnPort k_sn_ports[] = {
    {"cam:u", SENSE_PORT_CAM_U, SN_BIT_CAM, SN_STATUS_CAM, 0},
    {"cam:c", SENSE_PORT_CAM_C, SN_BIT_CAM, SN_STATUS_CAM, 0},
    {"cam:s", SENSE_PORT_CAM_S, SN_BIT_CAM, SN_STATUS_CAM, 0},
    {"cam:q", SENSE_PORT_CAM_Q, SN_BIT_CAM, SN_STATUS_CAM, 1},
    {"mic:u", SENSE_PORT_MIC_U, SN_BIT_MIC, SN_STATUS_MIC, 0},
};
#define SN_PORTS (sizeof k_sn_ports / sizeof k_sn_ports[0])

/* the harmless services the canary may use: no sensor port, none of 25.17's locked names (G-SN picks the one held by no
 * process in any of its places); the line carries the index, never the name */
static const char *const k_sn_canary[] = {"news:u", "news:s", "boss:U", "boss:P", "nim:aoc", "frd:n"};
#define SN_CANARY_N (sizeof k_sn_canary / sizeof k_sn_canary[0])

/* The canary of 25.1: fs:USER found, and one fresh session of a candidate found. Returns the SENSOR_FAIL detail (0 = reliable).
 * With verbose it also writes a line for each candidate (the open code, the steal before and after): H1b-15 (f). */
static u32 sn_canary(const char *row, const char *name, bool verbose)
{
    Handle h = 0, f = 0, g = 0;
    u32 fs_steal = (u32)sn_steal(&h, "fs:USER");
    u32 fresh_open = 0xFFFFFFFFu, fresh_steal = 0xFFFFFFFFu;
    bool chosen = false;
    sn_close(&h);
    for (u32 i = 0; i < SN_CANARY_N; i++)
    {
        u32 before, open_res, after;
        if (chosen && !verbose)
            break;
        before = (u32)sn_steal(&g, k_sn_canary[i]);
        sn_close(&g);
        open_res = (u32)sn_open(&f, k_sn_canary[i]);
        after = (u32)sn_steal(&g, k_sn_canary[i]);
        sn_close(&g);
        sn_close(&f);
        if (verbose)
        {
            SN_LINE(l, b, row, name, "canary");
            sense_line_dec(&l, "i", i);
            sense_line_hex(&l, "before", before);
            sense_line_hex(&l, "open", open_res);
            sense_line_hex(&l, "after", after);
            sn_emit(&l);
        }
        if (!chosen && before == SENSE_RES_STEAL_NONE && open_res == 0u)
        {
            chosen = true;
            fresh_open = open_res;
            fresh_steal = after;
        }
    }
    if (!chosen)
        return 2u; /* no candidate was free of every holder and openable: the second check cannot run */
    return sense_canary_detail(fs_steal, fresh_open, fresh_steal);
}

/* The holder check of every camera port; 0 = free, else the first SENSOR_BUSY or SENSOR_FAIL detail (bit 31 set for FAIL) */
static u32 sn_holders_cam(void)
{
    u32 first = 0;
    for (u32 i = 0; i < SN_PORTS; i++)
    {
        const SnPort *p = &k_sn_ports[i];
        u32 steal = 0;
        SenseHolderOut o;
        if (p->bit != SN_BIT_CAM)
            continue;
        o = sn_check(p->bit, p->port, p->name, p->status, p->sysholder, 0, &steal);
        if (o.verdict != SENSE_VERDICT_FREE && first == 0)
            first = o.detail | (o.verdict == SENSE_VERDICT_FAIL ? 0x80000000u : 0u) | 0x40000000u;
    }
    return first;
}

/* ---- H1b-15 sense-hold ---- */
void McpProbe_SenseHold(void)
{
    SN_TAG();
    const char *row = "H1b-15", *name = "sense-hold";
    uint64_t tid = 0;
    int pt = plat_running_title(&tid);
    {
        SN_LINE(l, b, row, name, "begin");
        sense_line_dec(&l, "title_known", pt == PLAT_OK ? 1u : 0u);
        sense_line_dec(&l, "home_idle", (pt == PLAT_OK && tid == 0u) ? 1u : 0u);
        sense_line_dec(&l, "free_kb", osGetMemRegionFree(MEMREGION_SYSTEM) >> 10);
        sn_emit(&l);
    }
    for (u32 i = 0; i < SN_PORTS && !sn_stop(); i++)
    {
        const SnPort *p = &k_sn_ports[i];
        u32 steal = 0;
        SenseHolderOut o = sn_check(p->bit, p->port, p->name, p->status, p->sysholder, 0, &steal);
        SN_LINE(l, b, row, name, "port");
        sense_line_dec(&l, "p", p->port);
        sense_line_dec(&l, "bit", p->bit);
        sense_line_hex(&l, "steal", steal);
        sense_line_dec(&l, "verdict", (u32)o.verdict);
        sense_line_hex(&l, "detail", o.detail);
        sn_emit(&l);
    }
    for (u32 i = 0; i < SN_PORTS && !sn_stop(); i++) /* (a) the session count: open until the port is full or 8 handles */
    {
        const SnPort *p = &k_sn_ports[i];
        Handle hs[SN_OPEN_MAX];
        u32 n = 0;
        Result res = 0;
        SenseHolderOut o;
        memset(hs, 0, sizeof hs);
        while (n < SN_OPEN_MAX)
        {
            res = sn_open(&hs[n], p->name);
            if (R_FAILED(res))
                break;
            n++;
        }
        for (u32 k = 0; k < n; k++)
            sn_close(&hs[k]);
        o = sense_open_decide(p->bit, (u32)res);
        SN_LINE(l, b, row, name, "fill");
        sense_line_dec(&l, "p", p->port);
        sense_line_dec(&l, "opened", n);
        sense_line_hex(&l, "res", (u32)res);
        sense_line_dec(&l, "class", (u32)sense_open_class((u32)res));
        sense_line_dec(&l, "verdict", n == 0u ? (u32)o.verdict : 0u);
        sn_emit(&l);
    }
    {
        u32 detail = sn_canary(row, name, true);
        SN_LINE(l, b, row, name, "canary-end");
        sense_line_hex(&l, "detail", detail);
        sense_line_dec(&l, "reliable", detail == 0u ? 1u : 0u);
        sn_emit(&l);
    }
    if (sn_arena_map(row, name)) /* (e) the arena: mapped, written, zeroed and given back */
    {
        u32 n = 0;
        for (u32 off = 0; off < SN_ARENA_SIZE; off += 0x1000u)
            *(volatile u8 *)(SN_ARENA_ADDR + off) = 0xA5u;
        for (u32 off = 0; off < SN_ARENA_SIZE; off += 0x1000u)
            n += (*(volatile u8 *)(SN_ARENA_ADDR + off) == 0xA5u) ? 1u : 0u;
        SN_LINE(l, b, row, name, "arena-test");
        sense_line_dec(&l, "pages_ok", n);
        sense_line_dec(&l, "pages", SN_ARENA_SIZE >> 12);
        sn_emit(&l);
        sn_arena_free(row, name);
    }
    plog("%s %s end", row, name);
}

/* ---- H1b-16 sense-cam ---- */
typedef struct {
    u32 select; /* libctru CAMU select */
    u32 ports;  /* ports to start and to receive from; 0 = find out (the inner camera) */
    u32 id;     /* the number the line carries */
} SnCam;
static const SnCam k_sn_cams[] = {
    {SELECT_OUT1, PORT_CAM1, 1u},
    {SELECT_OUT2, PORT_CAM2, 2u},
    {SELECT_IN1, 0u, 3u},
    {SELECT_OUT1_OUT2, PORT_BOTH, 4u},
};
#define SN_CAMS (sizeof k_sn_cams / sizeof k_sn_cams[0])

static bool sn_cam_wait(Handle ev, u32 ms)
{
    Result r = svcWaitSynchronization(ev, SN_WAIT_NS(ms));
    return r == 0;
}

/* One camera or the pair: QVGA RGB565, SN_FRAMES frames. Returns false when the camera did not run. */
static void sn_cam_one(const SnCam *c)
{
    const char *row = "H1b-16", *name = "sense-cam";
    u32 means[SN_FRAMES];
    u32 bufs[2] = {SN_ARENA_ADDR, SN_ARENA_ADDR + SN_FRAME_BYTES};
    Handle ev[2] = {0, 0};
    u32 ports = c->ports, recv_ports, maxb = 0;
    u32 got = 0, sum = 0, sum_inv = 0, busy1 = 0, busy2 = 0;
    Result r_act, r_size, r_start, r_recv = 0;
    u64 t0 = svcGetSystemTick();
    u32 act_ms = 0, frame_ms = 0;
    bool b1 = false, b2 = false;
    memset(means, 0, sizeof means);
    r_act = CAMU_Activate(c->select);
    act_ms = elapsed_ms(t0);
    r_size = CAMU_SetSize(c->select, SIZE_QVGA, CONTEXT_A);
    (void)CAMU_SetOutputFormat(c->select, OUTPUT_RGB_565, CONTEXT_A);
    (void)CAMU_SetFrameRate(c->select, FRAME_RATE_15);
    (void)CAMU_SetNoiseFilter(c->select, true);
    (void)CAMU_SetAutoExposure(c->select, true);
    (void)CAMU_SetAutoWhiteBalance(c->select, true);
    (void)CAMU_SetTrimming(PORT_BOTH, false);
    (void)CAMU_GetMaxBytes(&maxb, 320, 240);
    if (maxb == 0u)
        maxb = 0x2800u;
    (void)CAMU_SetTransferBytes(PORT_BOTH, maxb, 320, 240);
    (void)CAMU_ClearBuffer(PORT_BOTH);
    r_start = CAMU_StartCapture(ports != 0u ? ports : PORT_BOTH);
    svcSleepThread(SN_WAIT_NS(150));
    (void)CAMU_IsBusy(&b1, PORT_CAM1);
    (void)CAMU_IsBusy(&b2, PORT_CAM2);
    busy1 = b1 ? 1u : 0u;
    busy2 = b2 ? 1u : 0u;
    recv_ports = ports;
    if (recv_ports == 0u)
        recv_ports = busy1 ? PORT_CAM1 : (busy2 ? PORT_CAM2 : PORT_CAM1);
    t0 = svcGetSystemTick();
    for (u32 f = 0; f < SN_FRAMES && R_SUCCEEDED(r_start) && !sn_stop(); f++)
    {
        bool all = true;
        for (u32 k = 0; k < 2u; k++)
        {
            u32 port = k == 0u ? PORT_CAM1 : PORT_CAM2;
            if ((recv_ports & port) == 0u)
                continue;
            r_recv = CAMU_SetReceiving(&ev[k], (void *)bufs[k], port, SN_FRAME_BYTES, (s16)maxb);
            if (R_FAILED(r_recv))
                all = false;
        }
        for (u32 k = 0; k < 2u && all; k++)
        {
            if (ev[k] == 0)
                continue;
            if (!sn_cam_wait(ev[k], 1000u))
                all = false;
        }
        for (u32 k = 0; k < 2u; k++)
            sn_close(&ev[k]);
        if (!all)
        {
            (void)CAMU_StopCapture(PORT_BOTH);
            (void)CAMU_ClearBuffer(PORT_BOTH);
            break;
        }
        (void)svcInvalidateProcessDataCache(CUR_PROCESS_HANDLE, bufs[0], SN_FRAME_BYTES * 2u);
        means[f] = sense_mean_green_x100((const uint8_t *)bufs[(recv_ports & PORT_CAM1) ? 0 : 1], SN_FRAME_BYTES);
        got++;
    }
    frame_ms = elapsed_ms(t0);
    /* (a) the cache: the checksum of the last frame as the CPU read it, then after an explicit invalidate */
    sum = sense_fnv1a((const uint8_t *)bufs[(recv_ports & PORT_CAM1) ? 0 : 1], SN_FRAME_BYTES);
    (void)svcInvalidateProcessDataCache(CUR_PROCESS_HANDLE, bufs[0], SN_FRAME_BYTES * 2u);
    sum_inv = sense_fnv1a((const uint8_t *)bufs[(recv_ports & PORT_CAM1) ? 0 : 1], SN_FRAME_BYTES);
    (void)CAMU_StopCapture(PORT_BOTH);
    (void)CAMU_ClearBuffer(PORT_BOTH);
    (void)CAMU_Activate(SELECT_NONE); /* power state back: no camera active */
    {
        SN_LINE(l, b, row, name, "shot");
        sense_line_dec(&l, "cam", c->id);
        sense_line_hex(&l, "act", (u32)r_act);
        sense_line_hex(&l, "size", (u32)r_size);
        sense_line_hex(&l, "start", (u32)r_start);
        sense_line_hex(&l, "recv", (u32)r_recv);
        sense_line_dec(&l, "act_ms", act_ms);
        sense_line_dec(&l, "busy1", busy1);
        sense_line_dec(&l, "busy2", busy2);
        sense_line_dec(&l, "recv_port", recv_ports);
        sn_emit(&l);
    }
    {
        SN_LINE(l, b, row, name, "frames");
        sense_line_dec(&l, "cam", c->id);
        sense_line_dec(&l, "got", got);
        sense_line_dec(&l, "ms", frame_ms);
        sense_line_dec(&l, "bytes", got != 0u ? SN_FRAME_BYTES : 0u);
        sense_line_hex(&l, "sum", sum);
        sense_line_dec(&l, "cache_same", sum == sum_inv ? 1u : 0u);
        sense_line_dec(&l, "mean_first_x100", means[0]);
        sense_line_dec(&l, "mean_last_x100", got != 0u ? means[got - 1u] : 0u);
        sense_line_dec(&l, "settle", got != 0u ? sense_settle_frame(means, got) : 0u);
        sn_emit(&l);
    }
}

void McpProbe_SenseCam(void)
{
    SN_TAG();
    const char *row = "H1b-16", *name = "sense-cam";
    u32 hold = sn_holders_cam();
    u32 canary = sn_canary(row, name, false);
    Result cam_res = 0;
    Handle qtm = 0;
    {
        SN_LINE(l, b, row, name, "check");
        sense_line_hex(&l, "holder", hold);
        sense_line_hex(&l, "canary", canary);
        sn_emit(&l);
    }
    if (hold != 0u || canary != 0u)
    {
        plog("%s %s skipped: a holder or an unreliable check", row, name);
        return;
    }
    if (!sn_arena_map(row, name))
        return;
    cam_res = camInit();
    {
        SN_LINE(l, b, row, name, "init");
        sense_line_hex(&l, "cam", (u32)cam_res);
        sn_emit(&l);
    }
    if (R_SUCCEEDED(cam_res))
    {
        (void)sn_qtm_open(&qtm); /* a private handle, never libctru's shared one (review S1) */
        for (u32 i = 0; i < SN_CAMS && !sn_stop(); i++)
        {
            sn_cam_one(&k_sn_cams[i]);
        }
        if (qtm != 0) /* light during a camera frame (rev2 review 2 section 4): one read while the outer camera runs */
        {
            float lux = 0.0f;
            Result lr;
            (void)CAMU_Activate(SELECT_OUT1);
            (void)CAMU_StartCapture(PORT_CAM1);
            svcSleepThread(SN_WAIT_NS(200));
            lr = sn_qtm_lux(qtm, &lux);
            (void)CAMU_StopCapture(PORT_BOTH);
            (void)CAMU_Activate(SELECT_NONE);
            SN_LINE(l, b, row, name, "light-frame");
            sense_line_hex(&l, "res", (u32)lr);
            sense_line_sdec(&l, "lux_x100", sn_lux_x100(lux));
            sn_emit(&l);
        }
        sn_close(&qtm);
        camExit(); /* CAMU_DriverFinalize and the session closed */
    }
    sn_arena_free(row, name);
    plog("%s %s end", row, name);
}

/* ---- H1b-17 sense-mic: hand IPC on our own mic:u handle, so the power state can be read before it is changed ---- */
static Result sn_mic_cmd(Handle h, u32 cmd, u32 nparam, u32 p1, u32 p2, u32 p3, u32 p4, u32 p5, u32 *out)
{
    u32 *cmdbuf = getThreadCommandBuffer();
    cmdbuf[0] = IPC_MakeHeader(cmd, nparam, 0);
    cmdbuf[1] = p1;
    cmdbuf[2] = p2;
    cmdbuf[3] = p3;
    cmdbuf[4] = p4;
    cmdbuf[5] = p5;
    Result r = svcSendSyncRequest(h);
    if (R_SUCCEEDED(r))
        r = (Result)cmdbuf[1];
    if (out != NULL)
        *out = cmdbuf[2];
    return r;
}

void McpProbe_SenseMic(void)
{
    SN_TAG();
    const char *row = "H1b-17", *name = "sense-mic";
    Handle hm = 0, blk = 0;
    SenseHolderOut o;
    u32 steal = 0, canary;
    Result r_open = 0, r_blk = 0, r_getpow = 0, r_setpow = 0, r_map = 0, r_start = 0, r_stop = 0, r_unmap = 0, r_pow_back = 0;
    u32 was_power = 0, last_off = 0, samples = 0, rms = 0, peak = 0, sampling_after = 0, sampling_before = 0;
    bool mapped = false, started = false;
    u64 t0 = 0;
    o = sn_check(SN_BIT_MIC, SENSE_PORT_MIC_U, "mic:u", SN_STATUS_MIC, 0, 0, &steal);
    canary = sn_canary(row, name, false);
    {
        SN_LINE(l, b, row, name, "check");
        sense_line_dec(&l, "verdict", (u32)o.verdict);
        sense_line_hex(&l, "detail", o.detail);
        sense_line_hex(&l, "canary", canary);
        sn_emit(&l);
    }
    if (o.verdict != SENSE_VERDICT_FREE || canary != 0u)
    {
        plog("%s %s skipped: a holder or an unreliable check", row, name);
        return;
    }
    if (!sn_arena_map(row, name))
        return;
    r_blk = svcCreateMemoryBlock(&blk, SN_ARENA_ADDR, SN_MIC_BLOCK, MEMPERM_READ | MEMPERM_WRITE, MEMPERM_READ | MEMPERM_WRITE);
    r_open = sn_open(&hm, "mic:u");
    if (R_SUCCEEDED(r_blk) && R_SUCCEEDED(r_open))
    {
        r_getpow = sn_mic_cmd(hm, 0xB, 0, 0, 0, 0, 0, 0, &was_power); /* GetPower */
        was_power &= 0xFFu;
        if (R_SUCCEEDED(r_getpow) && was_power == 0u)
            r_setpow = sn_mic_cmd(hm, 0xA, 1, 1, 0, 0, 0, 0, NULL); /* SetPower(true) */
        {
            u32 *cmdbuf = getThreadCommandBuffer();
            cmdbuf[0] = IPC_MakeHeader(0x1, 1, 2); /* MapSharedMem(size, handle) */
            cmdbuf[1] = SN_MIC_BLOCK;
            cmdbuf[2] = IPC_Desc_SharedHandles(1);
            cmdbuf[3] = blk;
            r_map = svcSendSyncRequest(hm);
            if (R_SUCCEEDED(r_map))
                r_map = (Result)cmdbuf[1];
        }
        mapped = R_SUCCEEDED(r_map);
        if (mapped)
        {
            /* Start(encoding PCM16 signed = 3, rate 16,360 Hz = 1, offset 0, size, loop) */
            r_start = sn_mic_cmd(hm, 0x3, 5, 3u, 1u, 0u, SN_MIC_BLOCK - 4u, 1u, NULL);
            started = R_SUCCEEDED(r_start);
            (void)sn_mic_cmd(hm, 0x6, 0, 0, 0, 0, 0, 0, &sampling_before);
            t0 = svcGetSystemTick();
            while (started && elapsed_ms(t0) < 1000u && !sn_stop())
                svcSleepThread(SN_WAIT_NS(50));
        }
        /* teardown, the order of 25.1: stop, power as found, unmap, close the block, close the session, zero, free */
        if (started)
        {
            r_stop = sn_mic_cmd(hm, 0x5, 0, 0, 0, 0, 0, 0, NULL);
            (void)sn_mic_cmd(hm, 0x6, 0, 0, 0, 0, 0, 0, &sampling_after);
            (void)svcInvalidateProcessDataCache(CUR_PROCESS_HANDLE, SN_ARENA_ADDR, SN_MIC_BLOCK);
            last_off = *(volatile u32 *)(SN_ARENA_ADDR + SN_MIC_BLOCK - 4u);
            if (last_off > SN_MIC_BLOCK - 4u)
                last_off = SN_MIC_BLOCK - 4u;
            samples = last_off / 2u;
            sense_pcm16_stats((const uint8_t *)SN_ARENA_ADDR, last_off, &rms, &peak);
        }
        if (R_SUCCEEDED(r_getpow) && was_power == 0u)
            r_pow_back = sn_mic_cmd(hm, 0xA, 1, 0, 0, 0, 0, 0, NULL); /* SetPower(false): as found */
        if (mapped)
            r_unmap = sn_mic_cmd(hm, 0x2, 0, 0, 0, 0, 0, 0, NULL);
    }
    {
        SN_LINE(l, b, row, name, "mic");
        sense_line_hex(&l, "blk", (u32)r_blk);
        sense_line_hex(&l, "open", (u32)r_open);
        sense_line_hex(&l, "getpow", (u32)r_getpow);
        sense_line_dec(&l, "was_power", was_power);
        sense_line_hex(&l, "setpow", (u32)r_setpow);
        sense_line_hex(&l, "map", (u32)r_map);
        sense_line_hex(&l, "start", (u32)r_start);
        sense_line_hex(&l, "stop", (u32)r_stop);
        sense_line_hex(&l, "powback", (u32)r_pow_back);
        sense_line_hex(&l, "unmap", (u32)r_unmap);
        sn_emit(&l);
    }
    {
        SN_LINE(l, b, row, name, "result");
        sense_line_dec(&l, "samples", samples);
        sense_line_dec(&l, "rate_hz", 16360u);
        sense_line_dec(&l, "rms", rms);
        sense_line_dec(&l, "peak", peak);
        sense_line_dec(&l, "sampling_before_stop", sampling_before & 0xFFu);
        sense_line_dec(&l, "sampling_after_stop", sampling_after & 0xFFu);
        sn_emit(&l);
    }
    sn_close(&blk);
    sn_close(&hm);
    if (mapped && R_FAILED(r_unmap))
    {
        g_sn.arena_kept = true; /* the mic may still write into it: kept mapped, never reused this boot */
        memset((void *)SN_ARENA_ADDR, 0, SN_ARENA_SIZE); /* our own mapping stays writable: no sample stays behind (review N6) */
        (void)svcFlushProcessDataCache(CUR_PROCESS_HANDLE, SN_ARENA_ADDR, SN_ARENA_SIZE); /* the zeroes reach RAM too (review N-D) */
        plog("%s %s arena kept, zeroed and flushed: the unmap failed; no retry is possible, the mic session is closed; later DMA writes are possible when stop was not 0 (debug build)", row, name);
    }
    else
        sn_arena_free(row, name);
    plog("%s %s end", row, name);
}

/* ---- H1b-17 sense-motion: the HID rings, read from the shared memory the menu thread set up ---- */
/* The HID rings are read straight from the shared memory (review S2): hidAccelRead/hidGyroRead return a copy that only
 * hidScanInput updates, and the probe must not call that (it would move the menu's key state). Each ring (accel at word 66,
 * gyro at word 86, as hid.c lays them out) has its tick at +0/+1 and its latest index at +4; the entries start at +8.
 * A "mark" is index and low tick word: it changes whenever the ring takes a new entry. */
#define SN_RING_ACCEL 66u
#define SN_RING_GYRO 86u
static u64 sn_ring_mark(u32 word)
{
    return ((u64)hidSharedMem[word + 4u] << 32) | (u64)hidSharedMem[word];
}

/* 1 when any of the latest entry's three 16-bit axes is non-zero. n is the ring size: 8 for the accel, 32 for the gyro
 * (libctru hid.c caps the gyro index at 31; review N-A). */
static u32 sn_ring_nz(u32 word, u32 n)
{
    u32 id = hidSharedMem[word + 4u];
    const volatile s16 *e;
    if (id >= n)
        return 0u;
    e = (const volatile s16 *)&hidSharedMem[word + 8u] + id * 3u;
    return (e[0] != 0 || e[1] != 0 || e[2] != 0) ? 1u : 0u;
}

static u32 sn_motion_burst(u32 ms, u32 *changed_accel, u32 *changed_gyro, u32 *nz)
{
    u64 pa = sn_ring_mark(SN_RING_ACCEL), pg = sn_ring_mark(SN_RING_GYRO);
    u64 t0 = svcGetSystemTick();
    u32 n = 0;
    *changed_accel = *changed_gyro = *nz = 0;
    while (elapsed_ms(t0) < ms && !sn_stop())
    {
        u64 a, g;
        svcSleepThread(SN_WAIT_NS(10));
        a = sn_ring_mark(SN_RING_ACCEL);
        g = sn_ring_mark(SN_RING_GYRO);
        if (a != pa)
            (*changed_accel)++;
        if (g != pg)
            (*changed_gyro)++;
        if (sn_ring_nz(SN_RING_ACCEL, 8u) != 0u || sn_ring_nz(SN_RING_GYRO, 32u) != 0u)
            (*nz)++;
        pa = a;
        pg = g;
        n++;
    }
    return n;
}

void McpProbe_SenseMotion(void)
{
    SN_TAG();
    const char *row = "H1b-17", *name = "sense-motion";
    u32 ca, cg, nz, reads;
    Result r_ea = 0, r_eg = 0, r_da = 0, r_dg = 0;
    bool accel_was_on, gyro_was_on;
    if (hidSharedMem == NULL)
    {
        SN_LINE(l, b, row, name, "result");
        sense_line_dec(&l, "hid_mem", 0u);
        sn_emit(&l);
        return;
    }
    reads = sn_motion_burst(300u, &ca, &cg, &nz); /* did it move before our enable */
    accel_was_on = ca > 2u;
    gyro_was_on = cg > 2u;
    {
        SN_LINE(l, b, row, name, "before");
        sense_line_dec(&l, "reads", reads);
        sense_line_dec(&l, "accel_changes", ca);
        sense_line_dec(&l, "gyro_changes", cg);
        sense_line_dec(&l, "nonzero", nz);
        sn_emit(&l);
    }
    r_ea = HIDUSER_EnableAccelerometer();
    r_eg = HIDUSER_EnableGyroscope();
    reads = sn_motion_burst(2000u, &ca, &cg, &nz);
    {
        SN_LINE(l, b, row, name, "during");
        sense_line_hex(&l, "en_accel", (u32)r_ea);
        sense_line_hex(&l, "en_gyro", (u32)r_eg);
        sense_line_dec(&l, "accel_was_on", accel_was_on ? 1u : 0u);
        sense_line_dec(&l, "gyro_was_on", gyro_was_on ? 1u : 0u);
        sense_line_dec(&l, "reads", reads);
        sense_line_dec(&l, "accel_per_s", sense_rate_per_s(ca, 2000u));
        sense_line_dec(&l, "gyro_per_s", sense_rate_per_s(cg, 2000u));
        sense_line_dec(&l, "nonzero", nz);
        sn_emit(&l);
    }
    if (!accel_was_on || !gyro_was_on) /* (c) the enable count: two enables, one disable, does it still run (only for ours) */
    {
        u32 ca2 = 0, cg2 = 0, nz2 = 0;
        if (!accel_was_on)
            (void)HIDUSER_EnableAccelerometer();
        if (!gyro_was_on)
            (void)HIDUSER_EnableGyroscope();
        if (!accel_was_on)
            r_da = HIDUSER_DisableAccelerometer();
        if (!gyro_was_on)
            r_dg = HIDUSER_DisableGyroscope();
        (void)sn_motion_burst(300u, &ca2, &cg2, &nz2);
        SN_LINE(l, b, row, name, "count");
        sense_line_hex(&l, "dis_accel", (u32)r_da);
        sense_line_hex(&l, "dis_gyro", (u32)r_dg);
        sense_line_dec(&l, "accel_still", (!accel_was_on && ca2 > 2u) ? 1u : 0u);
        sense_line_dec(&l, "gyro_still", (!gyro_was_on && cg2 > 2u) ? 1u : 0u);
        sn_emit(&l);
        if (!accel_was_on)
            r_da = HIDUSER_DisableAccelerometer(); /* back to off, as found */
        if (!gyro_was_on)
            r_dg = HIDUSER_DisableGyroscope();
    }
    {
        SN_LINE(l, b, row, name, "restored");
        sense_line_hex(&l, "dis_accel", (u32)r_da);
        sense_line_hex(&l, "dis_gyro", (u32)r_dg);
        sn_emit(&l);
    }
    { /* (N-C) one more burst after the final disables: did the enables go back as found */
        u32 caf = 0, cgf = 0, nzf = 0;
        (void)sn_motion_burst(300u, &caf, &cgf, &nzf);
        SN_LINE(l, b, row, name, "after");
        sense_line_dec(&l, "accel_changes", caf);
        sense_line_dec(&l, "gyro_changes", cgf);
        sn_emit(&l);
    }
    plog("%s %s end", row, name);
}

/* ---- H1b-18 sense-steps: codes and whether the numbers are non-zero, never a count ---- */
void McpProbe_SenseSteps(void)
{
    SN_TAG();
    const char *row = "H1b-18", *name = "sense-steps";
    /* N2 (review, settled SN-1b): 0xC is GetTotalStepCount on ptm:u only (libctru ptmu.c:121). The libctru command tables of ptm:sysm
     * (0x402-0x40A, 0x805/0x806/0x80A/0x80C/0x80D, 0x816-0x818), ptm:gets (0x401), ptm:sets (0x1) and ptm:plays (0x807-0x80A) have no 0xC;
     * libctru has no ptm:s at all, and Luma's sources (ntp.c) only use sysm and sets for the clock. 3dbrew refused the fetch (403).
     * A raw 0xC on a port whose table lacks it might be a write, so those five ports are dropped: only ptm:u is probed. */
    Result r_init = ptmuInit(), r_total = 0xFFFFFFFFu, r_hist = 0xFFFFFFFFu;
    u32 total = 0;
    u16 hist[24];
    memset(hist, 0, sizeof hist);
    if (R_SUCCEEDED(r_init))
    {
        r_total = PTMU_GetTotalStepCount(&total);
        r_hist = PTMU_GetStepHistory(24, hist);
    }
    {
        SN_LINE(l, b, row, name, "ptm-u");
        sense_line_hex(&l, "init", (u32)r_init);
        sense_line_hex(&l, "total", (u32)r_total);
        sense_line_dec(&l, "total_nonzero", total != 0u ? 1u : 0u);
        sense_line_hex(&l, "hist", (u32)r_hist);
        sense_line_dec(&l, "hist_nonzero", (uint32_t)sense_any_nonzero16(hist, 24u));
        sn_emit(&l);
    }
    total = 0;
    memset(hist, 0, sizeof hist);
    if (R_SUCCEEDED(r_init))
        ptmuExit();
    plog("%s %s end", row, name);
}

/* ---- H1b-19 sense-nfc: presence on the six ports, then a 5 s scan; never a UID or a field ---- */
void McpProbe_SenseNfc(void)
{
    SN_TAG();
    const char *row = "H1b-19", *name = "sense-nfc";
    static const char *const ports[] = {"nfc:u", "nfc:m", "nfc:dev", "nfc:p", "nfc:r", "nfc:s"};
    bool any_held = false;
    for (u32 i = 0; i < sizeof ports / sizeof ports[0] && !sn_stop(); i++)
    {
        u32 steal = 0;
        SenseHolderOut o = sn_check(SN_BIT_NFC, SENSE_PORT_NFC, ports[i], SN_STATUS_NONE, 0, 1, &steal);
        if (o.verdict != SENSE_VERDICT_FREE)
            any_held = true;
        SN_LINE(l, b, row, name, "port");
        sense_line_dec(&l, "i", i);
        sense_line_hex(&l, "steal", steal);
        sense_line_dec(&l, "verdict", (u32)o.verdict);
        sn_emit(&l);
    }
    if (any_held)
    {
        plog("%s %s scan skipped: a holder", row, name);
        return;
    }
    {
        /* hand IPC on a private nfc:u handle (review S5): libctru's nfcInit loops without a cap while Initialize answers
         * 0xD0A17480, and nfcStopScanning opens an APT session. Ids from the pinned nfc.c: Initialize 0x1 (1 param, the op
         * type), Shutdown 0x2, StartTagScanning 0x5 (1 param), StopTagScanning 0x6, LoadAmiiboData 0x7, GetTagState 0xD
         * (state in cmdbuf[2], low byte). New 3DS only: the Old 3DS comms adapter steps are left out (best-effort target). */
        Handle nh = 0;
        Result r_open = sn_open(&nh, "nfc:u"), r_init = 0xFFFFFFFFu, r_scan = 0xFFFFFFFFu, r_load = 0xFFFFFFFFu;
        u32 seen = 0, amiibo = 0, polls = 0, tries = 0;
        u64 t0 = svcGetSystemTick();
        if (R_SUCCEEDED(r_open))
        {
            for (tries = 0; tries < 20u && !sn_stop();) /* at most 20 tries, 50 ms apart: 1 s in all */
            {
                tries++;
                r_init = sn_mic_cmd(nh, 0x1, 1, 2u /* NFC_OpType_NFCTag */, 0, 0, 0, 0, NULL);
                if ((u32)r_init != 0xD0A17480u)
                    break;
                svcSleepThread(SN_WAIT_NS(50));
            }
        }
        if (R_SUCCEEDED(r_open) && R_SUCCEEDED(r_init))
        {
            r_scan = sn_mic_cmd(nh, 0x5, 1, 0, 0, 0, 0, 0, NULL);
            t0 = svcGetSystemTick();
            while (R_SUCCEEDED(r_scan) && elapsed_ms(t0) < 5000u && !sn_stop())
            {
                u32 st = 0;
                svcSleepThread(SN_WAIT_NS(100));
                polls++;
                if (R_SUCCEEDED(sn_mic_cmd(nh, 0xD, 0, 0, 0, 0, 0, 0, &st)) &&
                    ((st & 0xFFu) == 3u /* InRange */ || (st & 0xFFu) == 5u /* DataReady */))
                {
                    seen = 1;
                    r_load = sn_mic_cmd(nh, 0x7, 0, 0, 0, 0, 0, 0, NULL);
                    amiibo = R_SUCCEEDED(r_load) ? 1u : 0u;
                    break;
                }
            }
            (void)sn_mic_cmd(nh, 0x6, 0, 0, 0, 0, 0, 0, NULL); /* StopTagScanning */
            (void)sn_mic_cmd(nh, 0x2, 1, 2u, 0, 0, 0, 0, NULL); /* Shutdown */
        }
        sn_close(&nh);
        SN_LINE(l, b, row, name, "scan");
        sense_line_hex(&l, "open", (u32)r_open);
        sense_line_dec(&l, "tries", tries);
        sense_line_hex(&l, "init", (u32)r_init);
        sense_line_hex(&l, "start", (u32)r_scan);
        sense_line_dec(&l, "polls", polls);
        sense_line_dec(&l, "tag_seen", seen);
        sense_line_hex(&l, "load", (u32)r_load);
        sense_line_dec(&l, "amiibo", amiibo);
        sn_emit(&l);
    }
    plog("%s %s end", row, name);
}

/* ---- H1b-18 sense-light: qtm:s GetCameraLuminance ten times, 0.5 s apart ---- */
void McpProbe_SenseLight(void)
{
    SN_TAG();
    const char *row = "H1b-18", *name = "sense-light";
    Handle qtm = 0;
    Result r_init = sn_qtm_open(&qtm), first = 0, bad = 0;
    int32_t lo = 0, hi = 0;
    u32 ok = 0;
    if (R_SUCCEEDED(r_init))
    {
        for (u32 i = 0; i < 10u && !sn_stop(); i++)
        {
            float lux = 0.0f;
            Result r = sn_qtm_lux(qtm, &lux);
            if (i == 0u)
                first = r;
            if (R_SUCCEEDED(r))
            {
                int32_t v = sn_lux_x100(lux);
                if (ok == 0u || v < lo)
                    lo = v;
                if (ok == 0u || v > hi)
                    hi = v;
                ok++;
            }
            else
                bad = r;
            svcSleepThread(SN_WAIT_NS(500));
        }
        sn_close(&qtm);
    }
    SN_LINE(l, b, row, name, "result");
    sense_line_hex(&l, "init", (u32)r_init);
    sense_line_hex(&l, "first", (u32)first);
    sense_line_hex(&l, "bad", (u32)bad);
    sense_line_dec(&l, "ok", ok);
    sense_line_sdec(&l, "lux_min_x100", lo);
    sense_line_sdec(&l, "lux_max_x100", hi);
    sense_line_dec(&l, "moved", hi != lo ? 1u : 0u);
    sn_emit(&l);
    plog("%s %s end", row, name);
}

/* ---- H1b-18 sense-ir: only at idle HOME with no title suspended (rev2 N5) ---- */
void McpProbe_SenseIr(void)
{
    SN_TAG();
    const char *row = "H1b-18", *name = "sense-ir";
    static const char *const ports[] = {"ir:u", "ir:USER", "ir:rst"};
    uint64_t tid = 0;
    int pt = plat_running_title(&tid);
    bool home = (pt == PLAT_OK && tid == 0u);
    for (u32 i = 0; i < sizeof ports / sizeof ports[0] && !sn_stop(); i++)
    {
        u32 steal = 0;
        SenseHolderOut o = sn_check(SN_BIT_IR, (u8)(SENSE_PORT_IR_U + i), ports[i], SN_STATUS_NONE, 0, 1, &steal);
        SN_LINE(l, b, row, name, "port");
        sense_line_dec(&l, "i", i);
        sense_line_hex(&l, "steal", steal);
        sense_line_dec(&l, "verdict", (u32)o.verdict);
        sense_line_dec(&l, "home_idle", home ? 1u : 0u);
        sn_emit(&l);
    }
    if (!home)
    {
        plog("%s %s steal-detect only: a title runs or the title is unknown", row, name);
        return;
    }
    {
        Handle hs[SN_OPEN_MAX];
        u32 n = 0;
        Result res = 0;
        memset(hs, 0, sizeof hs);
        while (n < SN_OPEN_MAX)
        {
            res = sn_open(&hs[n], "ir:u");
            if (R_FAILED(res))
                break;
            n++;
        }
        for (u32 k = 0; k < n; k++)
            sn_close(&hs[k]);
        SN_LINE(l, b, row, name, "fill");
        sense_line_dec(&l, "opened", n);
        sense_line_hex(&l, "res", (u32)res);
        sn_emit(&l);
    }
    if (sn_arena_map(row, name))
    {
        Result r_init, r_start = 0xFFFFFFFFu, r_wait = 0xFFFFFFFFu, r_prot = 0;
        Handle ev = 0;
        u32 count = 0, signaled = 0, out = 0;
        r_init = iruInit((u32 *)SN_ARENA_ADDR, 0x1000u);
        if (R_SUCCEEDED(r_init))
        {
            (void)IRU_SetBitRate(4);
            r_start = IRU_StartRecvTransfer(256u, 0);
            if (R_SUCCEEDED(r_start) && R_SUCCEEDED(IRU_GetRecvFinishedEvent(&ev)))
            {
                signaled = svcWaitSynchronization(ev, SN_WAIT_NS(2000)) == 0 ? 1u : 0u;
                if (signaled)
                    r_wait = IRU_WaitRecvTransfer(&count);
            }
            sn_close(&ev);
            (void)IRU_Shutdown();
            iruExit();
        }
        /* iruInit made the memory read-only for us: restore it before the zeroing; if that fails, free without writing */
        r_prot = svcControlMemory(&out, SN_ARENA_ADDR, 0, SN_ARENA_SIZE, MEMOP_PROT, MEMPERM_READ | MEMPERM_WRITE);
        {
            SN_LINE(l, b, row, name, "recv");
            sense_line_hex(&l, "init", (u32)r_init);
            sense_line_hex(&l, "start", (u32)r_start);
            sense_line_dec(&l, "signaled", signaled);
            sense_line_hex(&l, "wait", (u32)r_wait);
            sense_line_dec(&l, "bytes", count);
            sense_line_hex(&l, "prot", (u32)r_prot);
            sn_emit(&l);
        }
        if (R_FAILED(r_prot))
        {
            u32 o2 = 0;
            Result r_free = svcControlMemoryEx(&o2, SN_ARENA_ADDR, 0, SN_ARENA_SIZE, MEMOP_FREE, MEMPERM_DONTCARE, false);
            if (R_SUCCEEDED(r_free))
                g_sn.arena_up = false;
            else
                g_sn.arena_kept = true; /* a failed free keeps the arena marked (review N5) */
        }
        else
            sn_arena_free(row, name);
    }
    plog("%s %s end", row, name);
}

/* ---- H1b-20 sense-scan: one nwm::INF beacon scan with the link up ---- */
void McpProbe_SenseScan(void)
{
    SN_TAG();
    const char *row = "H1b-20", *name = "sense-scan";
    Handle h = 0;
    Result r_open = sn_open(&h, "nwm::INF"), r_scan = 0xFFFFFFFFu;
    u32 entries = 0, sent = 0;
    if (R_SUCCEEDED(r_open) && SN_SCAN_LAYOUT_VERIFIED)
    {
        /* UNVERIFIED layout (modelled on libctru's nwm::UDS RecvBeaconBroadcastData): the reply buffer is the 0x2000-byte start of
         * the arena. The line review decides whether SN_SCAN_LAYOUT_VERIFIED may be 1. */
        if (sn_arena_map(row, name))
        {
            u32 *cmdbuf = getThreadCommandBuffer();
            sent = 1;
            cmdbuf[0] = IPC_MakeHeader(0x6, 3, 2);
            cmdbuf[1] = 0x2000u;
            cmdbuf[2] = 0u;
            cmdbuf[3] = 0u;
            cmdbuf[4] = IPC_Desc_Buffer(0x2000u, IPC_BUFFER_W);
            cmdbuf[5] = SN_ARENA_ADDR;
            plog("%s %s scan-start", row, name); /* the Mac measures the link's silence only between these two lines (S7) */
            r_scan = svcSendSyncRequest(h);
            if (R_SUCCEEDED(r_scan))
            {
                r_scan = (Result)cmdbuf[1];
                entries = *(volatile u32 *)SN_ARENA_ADDR & 0xFFFFu;
            }
            plog("%s %s scan-end", row, name);
            sn_arena_free(row, name);
        }
    }
    sn_close(&h);
    SN_LINE(l, b, row, name, "result");
    sense_line_hex(&l, "open", (u32)r_open);
    sense_line_dec(&l, "layout_verified", SN_SCAN_LAYOUT_VERIFIED ? 1u : 0u);
    sense_line_dec(&l, "sent", sent);
    sense_line_hex(&l, "scan", (u32)r_scan);
    sense_line_dec(&l, "entries", entries);
    sn_emit(&l);
    plog("%s %s end", row, name);
}

/* ---- H1b-20 sense-cecd: cecd:u OpenAndRead of the box list: the code and the number of boxes ---- */
void McpProbe_SenseCecd(void)
{
    SN_TAG();
    const char *row = "H1b-20", *name = "sense-cecd";
    Handle h = 0;
    Result r_open = sn_open(&h, "cecd:u"), r_cmd = 0xFFFFFFFFu;
    u32 got = 0, boxes = 0;
    if (R_SUCCEEDED(r_open) && sn_arena_map(row, name))
    {
        u32 *cmdbuf = getThreadCommandBuffer();
        /* 3dbrew Cecd:OpenAndRead (cecd:u command 0x12, 4 normal and 4 translate words); the layout stays UNVERIFIED until H1b-20 (c) */
        cmdbuf[0] = IPC_MakeHeader(0x12, 4, 4); /* OpenAndRead(size, program id, path type, open mode) */
        cmdbuf[1] = 0x200u;
        cmdbuf[2] = 0u;
        cmdbuf[3] = 1u; /* MBoxList____ */
        cmdbuf[4] = 2u; /* read */
        cmdbuf[5] = IPC_Desc_CurProcessId();
        cmdbuf[6] = 0u;
        cmdbuf[7] = IPC_Desc_Buffer(0x200u, IPC_BUFFER_W);
        cmdbuf[8] = SN_ARENA_ADDR;
        r_cmd = svcSendSyncRequest(h);
        if (R_SUCCEEDED(r_cmd))
        {
            r_cmd = (Result)cmdbuf[1];
            got = cmdbuf[2];
        }
        (void)svcInvalidateProcessDataCache(CUR_PROCESS_HANDLE, SN_ARENA_ADDR, 0x1000u);
        if (got > 0x200u)
            got = 0x200u;
        boxes = sense_cec_box_count((const uint8_t *)SN_ARENA_ADDR, got);
        sn_arena_free(row, name);
    }
    sn_close(&h);
    SN_LINE(l, b, row, name, "result");
    sense_line_hex(&l, "open", (u32)r_open);
    sense_line_hex(&l, "read", (u32)r_cmd);
    sense_line_dec(&l, "bytes", got);
    sense_line_dec(&l, "boxes", boxes);
    sn_emit(&l);
    plog("%s %s end", row, name);
}
#endif /* MCP_PROBE_SENSE */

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
#ifdef MCP_PROBE_SETSENSE
    {"slider", "N5", McpProbe_Slider},
    {"headset", "N5", McpProbe_Headset},
    {"loudness", "N6", McpProbe_Loudness},
    {"route", "N6", McpProbe_Route},
#endif
#ifdef MCP_PROBE_SENSE
    {"sense-hold", "H1b-15", McpProbe_SenseHold},
    {"sense-cam", "H1b-16", McpProbe_SenseCam},
    {"sense-mic", "H1b-17", McpProbe_SenseMic},
    {"sense-motion", "H1b-17", McpProbe_SenseMotion},
    {"sense-steps", "H1b-18", McpProbe_SenseSteps},
    {"sense-light", "H1b-18", McpProbe_SenseLight},
    {"sense-ir", "H1b-18", McpProbe_SenseIr},
    {"sense-nfc", "H1b-19", McpProbe_SenseNfc},
    {"sense-scan", "H1b-20", McpProbe_SenseScan},
    {"sense-cecd", "H1b-20", McpProbe_SenseCecd},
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

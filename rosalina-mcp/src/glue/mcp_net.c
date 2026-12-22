/*
*   This file is part of Rosalina-MCP, a modified version of Luma3DS v13.4.
*   Copyright (C) 2026 Guy Shtainer
*
*   SPDX-License-Identifier: GPL-3.0-or-later
*
*   Additional Terms 7.b and 7.c of GPLv3 apply to the Luma3DS files this file is built with: this is a
*   modified version, marked as different from the original in the menu title.
*/

/* mcp_net (PLAN 2.3, 4.1, 4.6): the one thread that owns every socket of the link. It is the loop of the fake console
 * (host/fakeconsole.c, serve_all) on soc:U: wait for Wi-Fi, listen, admit, pump every session, close what the core says.
 * Every socket is set non-blocking with socFcntl (P10) and read back; a send carries MSG_DONTWAIT and goes through
 * socSendCode (P10), which returns the soc's own result, so a would-block is told apart from a failure (session_send_judge,
 * with one POLLOUT answer: before the send, or after a failed one when lever s2 is on); a receive waits for POLLIN. This thread never touches the SD (the one exception, plat_key_write, is in mcp_plat.c). */

#include <3ds.h>
#include <string.h>
#include <arpa/inet.h>
#include <netinet/in.h>
#include "minisoc.h"
#include "MyThread.h"
#include "mcp_glue.h"
#include "plat.h"
#include "session.h"
#include "shot_timing.h"
#include "cmd_stream.h"
#include "cmd_shot.h"
#include "cmd.h"
#include "netctl.h"

#define NET_STACK 0x4000u
#define NET_CONNS 4 /* the core admits LINK_MAX_CONNS of these; the extra id carries the ERR BUSY answer */
#define NO_FD (-1)
#define RETRY_MS 1000u
#define LOOP_BUSY_MS 5
#define LOOP_IDLE_MS 50
#define WIFI_CHECK_MS 1000u
#define STEP_SOCKET 1u
#define STEP_NONBLOCK 2u
#define STEP_BIND 3u
#define STEP_LISTEN 4u
#define WIFI_DROP_MS 5000u /* a Wi-Fi loss at least this long makes the floor be read again when the link returns */

static u8 CTR_ALIGN(8) g_stack[NET_STACK];
static MyThread g_thread;
static bool g_created;
static volatile u32 g_done = 1u;
static volatile u32 g_bad;
static Handle g_wake; /* ONESHOT event: McpNet_Wake ends the loop's wait early; made once, lives with the process */
static u32 g_listen_err; /* the soc result of the call that failed in listen_try (0 for a non-blocking failure) */
static u32 g_port;
static bool g_soc;
static int g_listen = NO_FD;
static int g_fd[NET_CONNS];
static u32 g_peer[NET_CONNS];
static bool g_used[NET_CONNS];
static Session g_sess[NET_CONNS];
static uint8_t g_wb_run[NET_CONNS]; /* would-blocks in a row, per connection (session_send_judge) */
static NetCtl g_ctl;                /* why the network is down on purpose (netctl.h); guarded by plat_lock */
static Handle g_ack;                /* ONESHOT event: mcp_net signals it once it has torn down for a reason (PLAN 4.5 step 3) */
static volatile u32 g_parked;       /* mcp_net is torn down and waiting for the reasons to end */
static volatile u32 g_job_kept;     /* M2-2 S1: a teardown found a job running and left its arena to mcp_work */
static volatile u32 g_off;          /* the page turned the mode off: the thread ends and the state becomes OFF (PLAN 4.4) */
#define PARK_DRAIN_ROUNDS 10u       /* rounds of pump_all before a park closes the sockets, so an OK sent just before goes out */
#define PARK_WAIT_MS 250u

u32 McpNet_BadSockets(void)
{
    return g_bad;
}

void McpNet_Wake(void)
{
    if (g_wake != 0)
        (void)svcSignalEvent(g_wake); /* ignored on purpose: the wait has a timeout of 50 ms */
}

static bool ending(void)
{
    return McpMain_StopRequested() || g_off != 0u;
}

/* The reasons that keep the network down now (an expired release is cleared). */
static u32 ctl_reasons(void)
{
    u32 r;
    plat_lock();
    r = netctl_active(&g_ctl, plat_now_ms());
    plat_unlock();
    return r;
}

void McpNet_Suspend(u32 reason, u32 minutes)
{
    if (g_ack != 0)
        (void)svcClearEvent(g_ack);
    plat_lock();
    (void)netctl_suspend(&g_ctl, reason, plat_now_ms(), minutes);
    plat_unlock();
    McpNet_Wake();
}

void McpNet_Resume(u32 reason)
{
    plat_lock();
    (void)netctl_resume(&g_ctl, reason);
    plat_unlock();
    McpNet_Wake();
}

bool McpNet_Running(void)
{
    return g_done == 0u;
}

bool McpNet_JobArenaKept(void)
{
    return g_job_kept != 0u;
}

void McpNet_JobArenaGiven(void)
{
    g_job_kept = 0u;
}

/* true once mcp_net has torn down for the reason, or is not running at all (then there is nothing to tear down). */
bool McpNet_WaitParked(u32 ms)
{
    Result r;
    if (g_done != 0u || g_parked != 0u)
        return true;
    if (g_ack == 0)
        return false;
    r = svcWaitSynchronization(g_ack, (s64)ms * 1000000ll);
    return r == 0 || g_done != 0u || g_parked != 0u;
}

u32 McpNet_ReleaseLeftMin(void)
{
    u32 m;
    plat_lock();
    m = netctl_release_left_min(&g_ctl, plat_now_ms());
    plat_unlock();
    return m;
}

void McpNet_StopLink(void)
{
    g_off = 1u;
    McpNet_Wake();
}

u32 McpNet_Ip(void)
{
    u32 ip = g_soc ? (u32)socGethostid() : 0u;
    return ip == 0xFFFFFFFFu ? 0u : ip; /* socGethostid answers -1 on a failed call: that is no address (S3) */
}

/* ---- plat.h: the socket calls (run on this thread, from session_pump) ---- */
static int conn_ok(int conn)
{
    return conn >= 0 && conn < NET_CONNS && g_fd[conn] != NO_FD;
}

/* 1 = POLLOUT, 0 = full, -1 = POLLERR, POLLHUP or POLLNVAL or a failed poll (session_send_judge's `writable`). */
static int poll_out(int fd)
{
    struct pollfd p;
    int r;
    p.fd = fd;
    p.events = POLLOUT;
    p.revents = 0;
    r = socPoll(&p, 1, 0);
    if (r < 0 || (p.revents & (POLLERR | POLLHUP | POLLNVAL)) != 0)
        return -1;
    return (r > 0 && (p.revents & POLLOUT) != 0) ? 1 : 0;
}

/* PLAN 5.2, 12.1 S1-2. minisoc's socSendCode (P10) returns the soc's own result, so a would-block (-EAGAIN) and a real
 * failure are told apart. Lever s2 off: poll first, send only when writable. On: send first, one poll only after a failed
 * send. session_send_judge turns (code, writable, wb_run) into bytes taken, "full", or an error. */
int plat_net_send(int conn, const void *buf, size_t len, size_t *sent)
{
    int s2;
    int w = 1;
    int32_t code = 0;
    int rc;
    if (sent == NULL || buf == NULL || !conn_ok(conn))
        return PLAT_E_INVAL;
    *sent = 0;
    if (len == 0u)
        return PLAT_OK;
    s2 = (shot_levers() & LEVER_S2) != 0u;
    if (!s2)
    {
        w = poll_out(g_fd[conn]);
        if (w == 0)
            return PLAT_OK; /* full: nothing taken, the core tries again */
    }
    if (w > 0)
        code = (int32_t)socSendCode(g_fd[conn], buf, len, MSG_DONTWAIT);
    if (s2 && code < 0)
        w = poll_out(g_fd[conn]);
    rc = session_send_judge(code, w, &g_wb_run[conn]);
    if (rc > 0)
    {
        *sent = (size_t)rc;
        return PLAT_OK;
    }
    return rc;
}

int plat_net_writable(int conn)
{
    struct pollfd p;
    if (!conn_ok(conn))
        return 0;
    p.fd = g_fd[conn];
    p.events = POLLOUT;
    p.revents = 0;
    return (socPoll(&p, 1, 0) > 0 && (p.revents & POLLOUT) != 0 && (p.revents & (POLLERR | POLLHUP | POLLNVAL)) == 0) ? 1 : 0;
}

/* Lever s3 and s4 (PLAN 5.2): minisoc's socSetsockoptCode (P10) with NET_LVL_* / NET_OPT_* passed straight through. *code is
 * its real result either way (0, the converted soc error, or the IPC failure) for the timing record. */
int plat_net_setopt(int conn, int level, int name, const void *val, size_t len, int32_t *code)
{
    int r;
    if (!conn_ok(conn) || val == NULL || len == 0u)
        return PLAT_E_INVAL;
    r = socSetsockoptCode(g_fd[conn], level, name, val, (socklen_t)len);
    if (code != NULL)
        *code = (int32_t)r;
    return r == 0 ? PLAT_OK : PLAT_E_IO;
}

int plat_net_recv(int conn, void *buf, size_t cap, size_t *got)
{
    struct pollfd p;
    int r;
    if (got == NULL || buf == NULL || cap == 0u || !conn_ok(conn))
        return PLAT_E_INVAL;
    *got = 0;
    p.fd = g_fd[conn];
    p.events = POLLIN;
    p.revents = 0;
    r = socPoll(&p, 1, 0);
    if (r < 0)
        return PLAT_E_IO;
    if (r == 0)
        return PLAT_OK;
    if ((p.revents & POLLIN) != 0)
    {
        r = (int)socRecv(g_fd[conn], buf, cap, MSG_DONTWAIT);
        if (r > 0)
        {
            *got = (size_t)r;
            return PLAT_OK;
        }
        return r == 0 ? PLAT_E_CLOSED : PLAT_E_IO;
    }
    return (p.revents & (POLLHUP | POLLERR | POLLNVAL)) != 0 ? PLAT_E_CLOSED : PLAT_OK;
}

int plat_net_peer(int conn, uint32_t *addr)
{
    if (addr == NULL || conn < 0 || conn >= NET_CONNS || !g_used[conn])
        return PLAT_E_INVAL;
    *addr = g_peer[conn];
    return PLAT_OK;
}

/* ---- sockets ---- */
/* Sets O_NONBLOCK and reads it back (PLAN 4.1, G0 2026-11-18). A socket whose bit did not set is useless: 0 = ok. */
static int make_nonblocking(int fd)
{
    int fl = socFcntl(fd, MINISOC_F_GETFL, 0);
    if (fl < 0)
        return -1;
    if (socFcntl(fd, MINISOC_F_SETFL, fl | MINISOC_O_NONBLOCK) < 0)
        return -1;
    fl = socFcntl(fd, MINISOC_F_GETFL, 0);
    return (fl >= 0 && (fl & MINISOC_O_NONBLOCK) != 0) ? 0 : -1;
}

static void close_fd(int *fd)
{
    if (*fd != NO_FD)
        (void)socClose(*fd);
    *fd = NO_FD;
}

static void close_conn(int i)
{
    session_wipe(&g_sess[i]);
    close_fd(&g_fd[i]);
    g_used[i] = false;
    g_peer[i] = 0;
    g_wb_run[i] = 0u;
}

static void close_all_conns(void)
{
    for (int i = 0; i < NET_CONNS; i++)
        if (g_used[i])
            close_conn(i);
}

static u32 used_count(void)
{
    u32 n = 0;
    for (int i = 0; i < NET_CONNS; i++)
        n += g_used[i] ? 1u : 0u;
    return n;
}

/* 0 = listening, else the step that failed (STEP_*); g_listen_err holds that call's soc result (minisoc keeps no errno). */
static u32 listen_try(void)
{
    struct sockaddr_in sa;
    int one = 1;
    int r;
    int fd = socSocket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    g_listen_err = 0u;
    if (fd < 0)
    {
        g_listen_err = (u32)fd;
        return STEP_SOCKET;
    }
    if (make_nonblocking(fd) != 0)
    {
        g_bad++;
        (void)socClose(fd); /* a listening socket that is not non-blocking is a failed listen (PLAN 4.1) */
        return STEP_NONBLOCK;
    }
    (void)socSetsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    memset(&sa, 0, sizeof sa);
    sa.sin_family = AF_INET;
    sa.sin_port = htons((u16)g_port);
    sa.sin_addr.s_addr = htonl(INADDR_ANY);
    r = socBind(fd, (struct sockaddr *)&sa, sizeof sa);
    if (r != 0)
    {
        g_listen_err = (u32)r;
        (void)socClose(fd);
        return STEP_BIND;
    }
    r = socListen(fd, 2);
    if (r != 0)
    {
        g_listen_err = (u32)r;
        (void)socClose(fd);
        return STEP_LISTEN;
    }
    g_listen = fd;
    return 0;
}

/* A new socket: the glue's admit step, as in the fake console (S4: a full table evicts the oldest session that has not
 * finished AUTH, then asks again). Takes over fd on success, closes it on any refusal. */
static void admit(int fd, u32 peer)
{
    int i;
    int rc;
    if (make_nonblocking(fd) != 0)
    {
        g_bad++;
        (void)socClose(fd);
        return;
    }
    for (i = 0; i < NET_CONNS && g_used[i]; i++)
    {
    }
    if (i >= NET_CONNS)
    {
        (void)socClose(fd); /* cannot happen: the core admits three of the four ids */
        return;
    }
    g_fd[i] = fd;
    g_peer[i] = peer;
    g_wb_run[i] = 0u;
    g_used[i] = true; /* plat_net_peer and the pump need it before session_open */
    rc = session_open(&g_sess[i], i, McpWork_Cmd());
    if (rc == 2)
    {
        Session *v = session_oldest_preauth(McpWork_Cmd());
        if (v != NULL)
            close_conn((int)(v - g_sess));
        rc = session_open(&g_sess[i], i, McpWork_Cmd());
    }
    if (rc != 0)
    {
        g_used[i] = false; /* the core answered ERR BUSY (or refused) and holds no slot */
        close_fd(&g_fd[i]);
        g_peer[i] = 0;
    }
}

static void accept_one(void)
{
    struct sockaddr_in sa;
    socklen_t sl = sizeof sa;
    int fd;
    memset(&sa, 0, sizeof sa);
    fd = socAccept(g_listen, (struct sockaddr *)&sa, &sl);
    if (fd < 0)
        return;
    admit(fd, ntohl(sa.sin_addr.s_addr));
}

static void pump_all(void)
{
    CmdCtx *c = McpWork_Cmd();
    for (int i = 0; i < NET_CONNS; i++)
        if (g_used[i] && (session_pump(&g_sess[i]) != 0 || shot_jpeg_pump(c, &g_sess[i]) != 0))
            close_conn(i);
    if (c->stream != NULL)
    {
        /* N3: sess, tx_sess and note_sess are read without plat_lock on purpose: mcp_net writes them, and mcp_enc writes note_sess and sess
         * in its stop path (stream_encode, stop_locked); the read is one word and stream_pump re-checks under the lock, so the worst case is one pass late. */
        Session *ss = c->stream->sess;
        if (ss == NULL)
            ss = (c->stream->tx_sess != NULL) ? c->stream->tx_sess : c->stream->note_sess;
        if (stream_pump(c, ss) != 0 && ss != NULL)
            close_conn((int)(ss - g_sess));
    }
    (void)shot_jpeg_pump(c, NULL); /* sweeps a finished or aborted JPEG shot */
}

static bool wifi_up(void)
{
    return (u32)socGethostid() != 0u;
}

/* Sleeps ms in slices so a stop is seen within 50 ms. */
static void nap(u32 ms)
{
    while (ms != 0u && !ending() && ctl_reasons() == 0u)
    {
        u32 s = ms > 50u ? 50u : ms;
        svcSleepThread((s64)s * 1000000ll);
        ms -= s;
    }
}

static int g_resume_pending; /* the encoder was still busy at the last detach: McpStream_Resume waits until it is quiet */

/* McpStream_Resume only over a quiet encoder: a busy one keeps g_live off; the next call detaches again and resumes when it is out. */
static void resume_if_quiet(void)
{
    if (g_resume_pending)
    {
        g_resume_pending = McpStream_Detach(McpWork_Cmd());
        if (g_resume_pending)
        {
            McpBoot_Log("enc_busy_resume_deferred", 0, false);
            return;
        }
    }
    McpStream_Resume();
}

static void teardown(void)
{
    int enc_busy;
    unsigned ka = MCP_ARENA_COUNT, kb = MCP_ARENA_COUNT, kc = MCP_ARENA_COUNT; /* arenas to keep: none */
    bool job_holds;
    close_all_conns();
    enc_busy = McpStream_Detach(McpWork_Cmd());
    g_resume_pending = enc_busy;
    close_fd(&g_listen);
    if (g_soc)
        (void)miniSocExit();
    g_soc = false;
    McpMain_SetClientCount(0);
    if (enc_busy)
    {
        McpBoot_Log("enc_busy_teardown", 0, false); /* the encoder gives the stream output and the shot arena back itself */
        ka = MCP_ARENA_STREAM_OUT;
        kb = MCP_ARENA_SHOT;
    }
    plat_lock();
    job_holds = McpWork_Cmd()->job.active != 0 || McpWork_Cmd()->link.bulk_running != 0; /* N2: what can hold the arena, not a POST entry */
    plat_unlock();
    if (job_holds)
    {
        g_job_kept = 1u; /* S1: a bulk job still runs in the job arena; mcp_work gives it when the job ends */
        kc = MCP_ARENA_JOB;
        McpBoot_Log("job_arena_kept", 0, false);
    }
    if (ka == MCP_ARENA_COUNT && kc == MCP_ARENA_COUNT)
        McpMem_GiveAll();
    else
        McpMem_GiveAllBut(ka, kb, kc);
}

/* A reason to be down (netctl.h): let a reply that was just queued go out, tear everything down as for a stop, tell the waiter,
 * then wait until no reason is left (a release ends by itself at its time). The caller starts the network again. */
static void park(void)
{
    u32 t0 = plat_now_ms();
    u32 park_ms;
#ifdef MCP_SELFTEST_BOOT
    u32 fake_ms = McpPlat_TakeParkDelay(); /* SELFTEST 5: one shot */
#endif
    if ((ctl_reasons() & ~NCR_SLEEP) != 0u) /* S2: no drain for a sleep alone; pump_all would read and accept new frames after step 3's check */
    {
        for (u32 i = 0; i < PARK_DRAIN_ROUNDS; i++)
        {
            pump_all();
            svcSleepThread((s64)LOOP_BUSY_MS * 1000000ll);
        }
    }
#ifdef MCP_SELFTEST_BOOT
    if (fake_ms != 0u)
        svcSleepThread((s64)fake_ms * 1000000ll); /* a slow teardown for H1b-4's park-time rows */
#endif
    teardown();
    park_ms = plat_now_ms() - t0;
    g_parked = 1u;
    if (g_ack != 0)
        (void)svcSignalEvent(g_ack);
#ifdef MCP_SELFTEST_BOOT
    if (fake_ms != 0u)
        McpBoot_Log("park_fake_delay_ms", fake_ms, false);
#endif
    McpBoot_Log("park_ms", park_ms, false); /* after the signal: the waiter is not held by the SD write */
    while (!ending())
    {
        u32 left;
        if (ctl_reasons() == 0u)
            break;
        left = McpNet_ReleaseLeftMin();
#ifdef MCP_RADIO
        if ((ctl_reasons() & NCR_RADIO) != 0u)
            McpMain_SetState(MCP_LINK_RADIO_OFF, 0); /* the page's radio lines (WO-2) */
        else
#endif
        McpMain_SetState(left != 0u ? MCP_LINK_RELEASED : MCP_LINK_WAIT_WIFI, 0);
        if (g_wake != 0)
            (void)svcWaitSynchronization(g_wake, (s64)PARK_WAIT_MS * 1000000ll);
        else
            svcSleepThread((s64)PARK_WAIT_MS * 1000000ll);
    }
    g_parked = 0u;
    resume_if_quiet();
}

/* The page's "low memory (an applet may be open)" line (PLAN 2.4) lasts while free SYSTEM is under the floor. This thread
 * reads it once a second and sets or clears CmdCtx.low_memory, so the flag follows the memory even before a burst or a
 * send is refused, and it heals the u8 race against the refusal paths in the core. */
static void low_memory_check(void)
{
    CmdCtx *c = McpWork_Cmd();
    uint64_t freeb = 0;
    if (plat_region_free(PLAT_REGION_SYSTEM, &freeb) == PLAT_OK)
    {
        c->low_memory = (freeb < c->sys_floor) ? 1u : 0u;
        if (c->stream != NULL)
            stream_mem_poll(c, freeb);
    }
}

/* One round while the listener is up: false when the listener or Wi-Fi is lost. */
static bool serve_step(u32 *wifi_t)
{
    struct pollfd p;
    int r;
    u32 now = plat_now_ms();
    if (ctl_reasons() != 0u)
        return false; /* a release, a sleep or a stop: the caller parks */
    p.fd = g_listen;
    p.events = POLLIN;
    p.revents = 0;
    r = socPoll(&p, 1, 0); /* PLAN 2.5: soc:U is one shared session, so no poll waits inside it; the wait is on g_wake */
    if (r < 0 || (p.revents & (POLLERR | POLLHUP | POLLNVAL)) != 0)
        return false;
    if (r > 0 && (p.revents & POLLIN) != 0)
        accept_one();
    pump_all();
    McpMain_SetClientCount(used_count());
    if (g_wake != 0)
        (void)svcWaitSynchronization(g_wake, (s64)(used_count() == 0u ? LOOP_IDLE_MS : LOOP_BUSY_MS) * 1000000ll);
    else
        svcSleepThread((s64)LOOP_BUSY_MS * 1000000ll); /* no event (cannot happen: Start needs it): still no busy loop */
    if ((u32)(now - *wifi_t) >= WIFI_CHECK_MS)
    {
        *wifi_t = now;
        low_memory_check();
        if (!wifi_up())
            return false;
    }
    return true;
}

void McpNet_ThreadMain(void)
{
    u32 wifi_t = plat_now_ms();
    u32 down_t = 0u;
    bool down = false; /* Wi-Fi has been seen lost since the last time the link served */
    while (!ending())
    {
        u32 step;
        if (ctl_reasons() != 0u)
        {
            park();
            down = false;
            wifi_t = plat_now_ms();
            continue;
        }
        if (!g_soc)
        {
            Result r;
            if (!McpMem_SocFloorOk())
            {
                McpMain_SetState(MCP_LINK_LOW_MEMORY, 0);
                break; /* link off; the page's A may ask again. An off in force is not lost: the loop parks first while any reason is set, so this is
                        * reached only after NCR_RADIO ended, and the radio's timer is the plat tick's, not this thread's (WO-2) */
            }
            r = miniSocInit();
            if (R_FAILED(r))
            {
                McpMain_SetState(MCP_LINK_WAIT_WIFI, (u32)r);
                nap(RETRY_MS);
                continue;
            }
            g_soc = true;
        }
        if (!wifi_up())
        {
            if (!down)
                down_t = plat_now_ms();
            down = true;
            McpMain_SetState(MCP_LINK_WAIT_WIFI, 0);
            nap(RETRY_MS);
            continue;
        }
        if (down && (u32)(plat_now_ms() - down_t) >= WIFI_DROP_MS && !McpMem_SocFloorOk())
        {
            McpMain_SetState(MCP_LINK_LOW_MEMORY, 0); /* an app took memory during the outage: PLAN 4.1 floor, read again */
            break;
        }
        down = false;
        step = listen_try();
        if (step != 0u)
        {
            McpMain_SetState(MCP_LINK_LISTEN_FAILED, (step << 16) | (g_listen_err & 0xFFFFu)); /* step, then the soc result */
            nap(RETRY_MS);
            continue;
        }
        resume_if_quiet(); /* a deferred Resume (busy encoder at the last detach) is retried before serving */
        McpMain_SetState(MCP_LINK_READY, 0);
        wifi_t = plat_now_ms();
        while (!ending() && serve_step(&wifi_t))
        {
        }
        if (!ending() && ctl_reasons() != 0u)
            continue; /* the top of the loop parks; the sockets stay open until the drain */
        down = true;
        down_t = plat_now_ms();
        close_all_conns(); /* Wi-Fi or the listener is gone, or Luma is ending: every socket of this try is closed */
        close_fd(&g_listen);
        McpMain_SetClientCount(0);
        if (!ending())
        {
            g_resume_pending = McpStream_Detach(McpWork_Cmd()); /* PLAN 4.6: the stream ends with the connection */
            if (g_resume_pending)
                McpBoot_Log("enc_busy_wifi_loss", 0, false); /* encoder still busy: no arena freed, no Resume yet; retried before the next serve */
            else
                McpStream_Resume();
            McpMain_SetState(MCP_LINK_WAIT_WIFI, 0);
        }
    }
    teardown();
    if (g_off != 0u && !McpMain_StopRequested())
        McpMain_SetState(MCP_LINK_OFF, 0); /* PLAN 4.4: toggled off; the page's A starts it again */
    g_done = 1u;
}

/* S4: Luma's MyThread_Join closes the handle on a timeout too (the timeout code is not R_FAILED), so wait here and close
 * only when the thread has really ended. 0 = ended and closed; anything else = handle kept, g_created stays true. */
static Result join_handle(s64 timeout_ns)
{
    Result r = svcWaitSynchronization(g_thread.handle, timeout_ns);
    if (r != 0)
        return r; /* includes the timeout code */
    (void)svcCloseHandle(g_thread.handle);
    g_thread.handle = (Handle)0;
    g_created = false;
    return 0;
}

Result McpNet_Start(u32 port, u32 first_reasons)
{
    Result r;
    if (g_created)
    {
        if (g_done == 0u)
            return MAKERESULT(RL_PERMANENT, RS_INVALIDSTATE, RM_APPLICATION, RD_BUSY); /* still running */
        r = join_handle(1000000000ll);
        if (r != 0)
            return r;
    }
    if (g_wake == 0)
    {
        r = svcCreateEvent(&g_wake, RESET_ONESHOT);
        if (R_FAILED(r))
        {
            g_wake = 0;
            return r;
        }
    }
    if (g_ack == 0)
    {
        r = svcCreateEvent(&g_ack, RESET_ONESHOT);
        if (R_FAILED(r))
        {
            g_ack = 0;
            return r;
        }
    }
    plat_lock();
    netctl_init(&g_ctl); /* a start begins with no reason to be down, but the radio's (WO-2: an off in force, or a boot's recovery) */
    if (first_reasons != 0u)
        (void)netctl_suspend(&g_ctl, first_reasons, plat_now_ms(), 0u);
    plat_unlock();
    g_parked = 0u;
    g_resume_pending = 0;
    g_off = 0u;
    for (int i = 0; i < NET_CONNS; i++)
    {
        g_fd[i] = NO_FD;
        g_used[i] = false;
    }
    g_listen = NO_FD;
    g_port = port;
    g_done = 0u;
    r = MyThread_Create(&g_thread, McpNet_ThreadMain, g_stack, NET_STACK, MCP_PRIO_NET, MCP_CORE_SYS);
    if (R_FAILED(r))
    {
        g_done = 1u;
        return r;
    }
    g_created = true;
    return 0;
}

Result McpNet_Join(s64 timeout_ns)
{
    if (!g_created)
        return 0;
    return join_handle(timeout_ns);
}

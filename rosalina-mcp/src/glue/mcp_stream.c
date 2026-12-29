/* SPDX-License-Identifier: GPL-3.0-or-later
 * mcp_stream.c - the mcp_enc thread and the stream's arena hooks (PLAN 5.5, 12.1 M8b-2).
 *
 * mcp_enc runs at priority 0x3F, below mcp_work (0x30) and mcp_net (0x21): it only encodes. It asks for core 3 first (row H0-7
 * says an application-core thread may run there) and falls back to core 1. It touches only what StreamCtx owns and the
 * ShotJpeg job it was handed. The plat_* calls it makes are the screen reads and copies of the stream's strips and of the JPEG
 * strip mode (plat_scr_flush / plat_scr_copy: a kernel copy, no lock) and the snapshot of a later group in a JPEG shot.
 * McpStream_Core() names the core it got; STATUS byte 119 carries it (CmdCtx.enc_core, kept by this thread). g_enc_busy brackets every pass of the
 * thread's loop, so teardown, a restart and pre-term can wait for it before they unmap or wipe what it reads. */
#include <3ds.h>
#include <string.h>
#include "MyThread.h"
#include "mcp_glue.h"
#include "../core/cmd.h"
#include "../core/cmd_stream.h"
#include "../core/cmd_shot.h"
#include "plat.h"

#define ENC_STACK 0x4000u
#define ENC_IDLE_NS 5000000ll /* 5 ms between two looks when nothing is due */

static u8 CTR_ALIGN(8) g_enc_stack[ENC_STACK];
static MyThread g_enc_thread;
static StreamCtx g_stream;
static volatile int g_live; /* the command layer is built (attach) and not yet torn down (detach) */
static volatile int g_core = -1;
static volatile int g_enc_busy; /* 1 from before the thread reads g_live until its pass is over (mcp_enc writes, others read) */
static bool g_enc_made;
#define ENC_WAIT_STEPS 40u /* x 50 ms = the 2 s bound of teardown and restart */

static uint8_t *stream_take(size_t bytes)
{
    return (uint8_t *)McpMem_Take(MCP_ARENA_STREAM_OUT, (u32)bytes);
}

static void stream_give(uint8_t *p)
{
    (void)p;
    McpMem_Give(MCP_ARENA_STREAM_OUT);
}

/* Waits (2 s at most) until mcp_enc is out of its pass. 1 = idle, 0 = still busy. */
static int enc_idle_wait(void)
{
    u32 i;
    for (i = 0; i < ENC_WAIT_STEPS && g_enc_busy; i++)
        svcSleepThread(50000000ll);
    __sync_synchronize();
    return !g_enc_busy;
}

int McpStream_WaitIdle(void)
{
    g_live = 0;
    return enc_idle_wait();
}

int McpStream_Attach(CmdCtx *c)
{
    if (!enc_idle_wait())
        return -1; /* the last link's encode still runs: no memset under it; start_link fails and the page retries */
    memset(&g_stream, 0, sizeof g_stream);
    stream_init(&g_stream, stream_take, stream_give, NULL);
    c->stream = &g_stream;
    c->enc_core = g_core; /* the thread keeps it current from here on (no indirect call in cmd_status) */
    c->caps_extra |= (1u << 9) | (1u << 10); /* JPEG SHOT, live screen */
    g_live = 1;
    return 0;
}

/* mcp_net's teardown: stop the stream and wait (2 s at most) until mcp_enc is out of its pass and neither the stream nor a
 * JPEG shot holds an arena. Each pass runs the sweep, so a job left DONE with abort is freed here. Returns 0 when quiet, 1 when
 * the encoder is still busy: the caller then leaves the stream output and the shot arena to the encoder (cmd_shot.c's
 * orphan release, stream_encode's abort path) and gives back only the others. */
int McpStream_Detach(CmdCtx *c)
{
    u32 i;
    g_live = 0;
    __sync_synchronize();
    stream_stop(c);
    for (i = 0; i < ENC_WAIT_STEPS; i++)
    {
        (void)shot_jpeg_pump(c, NULL);
        if (!g_enc_busy && stream_quiesced(c) && shot_jpeg_quiesced(c))
            break;
        svcSleepThread(50000000ll);
    }
    __sync_synchronize();
    return g_enc_busy ? 1 : 0;
}

/* The network is back (after a park or a Wi-Fi loss): the encoder may run again. */
void McpStream_Resume(void)
{
    g_live = 1;
}

int McpStream_Core(void)
{
    return g_core;
}

StreamCtx *McpStream_Ctx(void)
{
    return &g_stream;
}

void McpEnc_ThreadMain(void)
{
    g_core = (int)svcGetProcessorID();
    McpWork_Cmd()->enc_core = g_core;
    while (!McpMain_StopRequested())
    {
        CmdCtx *c = McpWork_Cmd();
        int worked = 0;
        g_enc_busy = 1; /* before g_live is read: Detach sets g_live = 0, then waits for this to clear */
        __sync_synchronize();
        if (g_live)
        {
            if (shot_jpeg_want(c))
            {
                (void)shot_jpeg_encode(c);
                worked = 1;
            }
            else if (stream_want_frame(c, plat_now_ms()))
            {
                if (stream_encode(c) == 0)
                    McpNet_Wake(); /* a finished frame goes out now, not at the end of mcp_net's wait */
                worked = 1;
            }
        }
        __sync_synchronize();
        g_enc_busy = 0;
        if (!worked)
            svcSleepThread(ENC_IDLE_NS);
    }
    g_core = -1; /* STATUS byte 119: the thread is not running */
    McpWork_Cmd()->enc_core = -1;
}

void McpStream_StartThread(void)
{
    if (R_SUCCEEDED(MyThread_Create(&g_enc_thread, McpEnc_ThreadMain, g_enc_stack, ENC_STACK, MCP_PRIO_ENC, 3)))
    {
        g_enc_made = true;
        return;
    }
    g_enc_made = R_SUCCEEDED(MyThread_Create(&g_enc_thread, McpEnc_ThreadMain, g_enc_stack, ENC_STACK, MCP_PRIO_ENC, MCP_CORE_SYS));
}

/* Pre-term: wait (bounded) for mcp_enc to end after the stop request, as McpNet_Join does for mcp_net. 0 = ended or never made. */
Result McpStream_Join(s64 timeout_ns)
{
    Result r;
    if (!g_enc_made)
        return 0;
    r = svcWaitSynchronization(g_enc_thread.handle, timeout_ns);
    if (r != 0)
        return r; /* includes the timeout code: the handle is kept */
    (void)svcCloseHandle(g_enc_thread.handle);
    g_enc_thread.handle = (Handle)0;
    g_enc_made = false;
    return 0;
}

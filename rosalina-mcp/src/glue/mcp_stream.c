/* mcp_stream.c - the mcp_enc thread and the stream's arena hooks (PLAN 5.5, 12.1 M8b-2).
 *
 * mcp_enc runs at priority 0x3F, below mcp_work (0x30) and mcp_net (0x21): it only encodes. It asks for core 3 first (row H0-7
 * says an application-core thread may run there) and falls back to core 1. It touches only what StreamCtx owns; every
 * plat_* call it makes is the snapshot of a later group in a JPEG shot, which the core does without the lock held.
 * McpStream_Core() names the core it got (the STATUS table is frozen, so the core is not in that reply). */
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

static uint8_t *stream_take(size_t bytes)
{
    return (uint8_t *)McpMem_Take(MCP_ARENA_STREAM_OUT, (u32)bytes);
}

static void stream_give(uint8_t *p)
{
    (void)p;
    McpMem_Give(MCP_ARENA_STREAM_OUT);
}

void McpStream_Attach(CmdCtx *c)
{
    memset(&g_stream, 0, sizeof g_stream);
    stream_init(&g_stream, stream_take, stream_give, NULL);
    c->stream = &g_stream;
    c->caps_extra |= (1u << 9) | (1u << 10); /* JPEG SHOT, live screen */
    g_live = 1;
}

/* mcp_net's teardown: stop the stream and wait (bounded) until neither the stream nor a JPEG shot has a thread in it. */
void McpStream_Detach(CmdCtx *c)
{
    u32 i;
    g_live = 0;
    stream_stop(c);
    for (i = 0; i < 40u && !(stream_quiesced(c) && shot_jpeg_quiesced(c)); i++)
        svcSleepThread(50000000ll);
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
    while (!McpMain_StopRequested())
    {
        CmdCtx *c = McpWork_Cmd();
        if (g_live)
        {
            if (shot_jpeg_want(c))
            {
                (void)shot_jpeg_encode(c);
                continue;
            }
            if (stream_want_frame(c, plat_now_ms()))
            {
                (void)stream_encode(c);
                continue;
            }
        }
        svcSleepThread(ENC_IDLE_NS);
    }
}

void McpStream_StartThread(void)
{
    if (R_SUCCEEDED(MyThread_Create(&g_enc_thread, McpEnc_ThreadMain, g_enc_stack, ENC_STACK, MCP_PRIO_ENC, 3)))
        return;
    (void)MyThread_Create(&g_enc_thread, McpEnc_ThreadMain, g_enc_stack, ENC_STACK, MCP_PRIO_ENC, MCP_CORE_SYS);
}

/* SPDX-License-Identifier: GPL-3.0-or-later
 * The fake console (PLAN 9.5): the real src/core session and command code over real loopback sockets, with synthetic
 * framebuffers from plat_posix.c. Host tool: nothing in it runs on a 3DS.
 *
 *   fakeconsole --port N [options]       N = 0 picks a free port; the first output line is "port <N>"
 *     --key-hex <64 hex>   the 32-byte key K (without it the fake answers AUTH with NOT_PAIRED)
 *     --once               serve one connection, then exit
 *     --idle-s <n>         exit when no connection arrives for n seconds (default 30)
 *     --fmt <0..4>         pixel format of every screen (default 2, RGB565)
 *     --stride <bytes>     stride of every screen (default 240 x bytes per pixel)
 *     --top-wide | --top-3d   the top screen in the 800-line wide mode, or in 3D mode (right eye on its own buffer)
 *     --menu               the Rosalina menu is open (no arena: strip route)
 *     --free <bytes>       free SYSTEM memory; --floor <bytes> the floor in force (defaults 8 MiB and 1 MiB)
 *     --top-addr <hex>     physical address of the top buffer (to try a bad framebuffer address)
 * One connection at a time. Not a model of the console's timing, memory map, or errors.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../src/core/cmd.h"
#include "../src/core/pixfmt.h"
#include "plat_posix.h"

typedef struct {
    unsigned port;
    int have_key;
    uint8_t key[32];
    int once;
    unsigned idle_s;
    unsigned fmt;
    unsigned stride;
    int wide;
    int td;
    int menu;
    uint64_t free_bytes;
    uint32_t floor;
    int have_top_addr;
    uint32_t top_addr;
} Opts;

static CmdCtx g_cmd;
static Session g_sess;

static int hexval(char c)
{
    if (c >= '0' && c <= '9') {
        return c - '0';
    }
    if (c >= 'a' && c <= 'f') {
        return c - 'a' + 10;
    }
    if (c >= 'A' && c <= 'F') {
        return c - 'A' + 10;
    }
    return -1;
}

static int parse_key(const char *h, uint8_t key[32])
{
    unsigned i;
    if (strlen(h) != 64u) {
        return -1;
    }
    for (i = 0; i < 32u; i++) {
        int a = hexval(h[2u * i]);
        int b = hexval(h[2u * i + 1u]);
        if (a < 0 || b < 0) {
            return -1;
        }
        key[i] = (uint8_t)(a * 16 + b);
    }
    return 0;
}

static int parse_opts(int argc, char **argv, Opts *o)
{
    int i;
    memset(o, 0, sizeof *o);
    o->idle_s = 30u;
    o->fmt = PIX_RGB565;
    o->free_bytes = 8u * 1024u * 1024u;
    o->floor = 1024u * 1024u;
    for (i = 1; i < argc; i++) {
        const char *a = argv[i];
        const char *v = (i + 1 < argc) ? argv[i + 1] : NULL;
        if (strcmp(a, "--once") == 0) {
            o->once = 1;
        } else if (strcmp(a, "--menu") == 0) {
            o->menu = 1;
        } else if (strcmp(a, "--top-wide") == 0) {
            o->wide = 1;
        } else if (strcmp(a, "--top-3d") == 0) {
            o->td = 1;
        } else if (v == NULL) {
            return -1;
        } else if (strcmp(a, "--port") == 0) {
            o->port = (unsigned)strtoul(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--key-hex") == 0) {
            if (parse_key(v, o->key) != 0) {
                return -1;
            }
            o->have_key = 1;
            i++;
        } else if (strcmp(a, "--idle-s") == 0) {
            o->idle_s = (unsigned)strtoul(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--fmt") == 0) {
            o->fmt = (unsigned)strtoul(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--stride") == 0) {
            o->stride = (unsigned)strtoul(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--free") == 0) {
            o->free_bytes = strtoull(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--floor") == 0) {
            o->floor = (uint32_t)strtoul(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--top-addr") == 0) {
            o->top_addr = (uint32_t)strtoul(v, NULL, 16);
            o->have_top_addr = 1;
            i++;
        } else {
            return -1;
        }
    }
    return (o->fmt < PIX_FORMATS) ? 0 : -1;
}

static void apply_opts(const Opts *o)
{
    unsigned s;
    unsigned stride = (o->stride != 0u) ? o->stride : 240u * pixfmt_bpp(o->fmt);
    px_fake_reset();
    px_random_seed((uint64_t)plat_now_ms() * 2654435761u + 12345u);
    px.have_key = o->have_key;
    memcpy(px.key, o->key, 32u);
    px.menu_open = o->menu;
    px.free_bytes[PLAT_REGION_SYSTEM] = o->free_bytes;
    for (s = 0; s < 3u; s++) {
        px.regs[s].fmt = (px.regs[s].fmt & ~7u) | o->fmt;
        px.regs[s].stride = stride;
    }
    if (o->wide) {
        px.regs[0].fmt &= ~0x60u;
    }
    if (o->td) {
        px.regs[0].fmt = (px.regs[0].fmt & ~0x40u) | 0x20u;
        px.regs[2].fmt = px.regs[0].fmt;
    }
    if (o->have_top_addr) {
        px.regs[0].addr1 = o->top_addr;
    }
    for (s = 0; s < 3u; s++) {
        (void)px_fake_paint(s); /* a buffer outside the VRAM image stays unpainted: the core must refuse it first */
    }
}

static void serve(PxSock c, const Opts *o)
{
    px_conn_set(0, c);
    cmd_init(&g_cmd, 7u, 0u, o->floor, plat_now_ms());
    session_init(&g_sess, 0, &g_cmd);
    for (;;) {
        (void)px_wait_readable(c, 50u);
        if (session_pump(&g_sess) != 0) {
            break;
        }
    }
    session_wipe(&g_sess);
    px_conn_set(0, PX_NOSOCK);
    px_close(c);
}

int main(int argc, char **argv)
{
    Opts o;
    PxSock l;
    unsigned port = 0;
    if (parse_opts(argc, argv, &o) != 0 || px_net_startup() != 0) {
        fprintf(stderr, "usage: fakeconsole --port N [--key-hex H] [--once] [--idle-s N] [--fmt N] [--stride N]\n"
                        "       [--top-wide|--top-3d] [--menu] [--free N] [--floor N] [--top-addr HEX]\n");
        return 2;
    }
    apply_opts(&o);
    l = px_listen(o.port, &port);
    if (l == PX_NOSOCK) {
        fprintf(stderr, "fakeconsole: cannot listen\n");
        return 1;
    }
    printf("port %u\n", port);
    (void)fflush(stdout);
    for (;;) {
        PxSock c = px_accept(l, o.idle_s * 1000u);
        if (c == PX_NOSOCK) {
            break; /* nobody came: the fake does not linger */
        }
        serve(c, &o);
        if (o.once) {
            break;
        }
    }
    px_close(l);
    return 0;
}

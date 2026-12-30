/* SPDX-License-Identifier: GPL-3.0-or-later
 * Host side of plat.h (M1s-1 half), see plat_posix.h. Windows (llvm-mingw): Winsock2; elsewhere BSD sockets.
 */
#ifndef _WIN32
#define _POSIX_C_SOURCE 200809L
#endif
#include "plat_posix.h"

#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "../src/core/cmd_shot.h"
#include "../src/core/session.h"
#include "../src/core/shot_timing.h"
#include "../src/core/pixfmt.h"
#include "plat_mem.h"

#ifdef _WIN32
#include <winsock2.h>
#include <ws2tcpip.h>
typedef SOCKET RawSock;
#define RAW_BAD INVALID_SOCKET
#define raw_close closesocket
#else
#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <unistd.h>
typedef int RawSock;
#define RAW_BAD (-1)
#define raw_close close
#endif

PxFake px;

/* ---- the socket shim ------------------------------------------------------------------------------------------- */

int px_net_startup(void)
{
#ifdef _WIN32
    WSADATA d;
    return (WSAStartup(MAKEWORD(2, 2), &d) == 0) ? 0 : -1;
#else
#ifdef SIGPIPE
    (void)signal(SIGPIPE, SIG_IGN);
#endif
    return 0;
#endif
}

static RawSock raw(PxSock s)
{
    return (s < 0) ? (RawSock)RAW_BAD : (RawSock)s;
}

static PxSock cooked(RawSock s)
{
    return (s == RAW_BAD) ? PX_NOSOCK : (PxSock)s;
}

static void loopback_addr(struct sockaddr_in *a, unsigned port)
{
    memset(a, 0, sizeof *a);
    a->sin_family = AF_INET;
    a->sin_port = htons((unsigned short)port);
    a->sin_addr.s_addr = htonl(0x7F000001u);
}

PxSock px_listen(unsigned port, unsigned *actual_port)
{
    struct sockaddr_in a;
    socklen_t al = (socklen_t)sizeof a;
    RawSock s = socket(AF_INET, SOCK_STREAM, 0);
    if (s == RAW_BAD) {
        return PX_NOSOCK;
    }
    loopback_addr(&a, port);
#ifndef _WIN32
    {
        /* the fake closes its side first in an off, so its connections sit in TIME_WAIT on this port;
           without SO_REUSEADDR the re-listen fails with EADDRINUSE (Mac). Windows: it means port sharing, so not there. */
        int one = 1;
        (void)setsockopt(s, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    }
#endif
    if (bind(s, (struct sockaddr *)&a, sizeof a) != 0 || listen(s, 4) != 0 ||
        getsockname(s, (struct sockaddr *)&a, &al) != 0) {
        raw_close(s);
        return PX_NOSOCK;
    }
    if (actual_port != NULL) {
        *actual_port = (unsigned)ntohs(a.sin_port);
    }
    return cooked(s);
}

int px_wait_readable(PxSock s, uint32_t timeout_ms)
{
    fd_set set;
    struct timeval tv;
    RawSock r = raw(s);
    int n;
    if (r == RAW_BAD) {
        return -1;
    }
    FD_ZERO(&set);
    FD_SET(r, &set);
    tv.tv_sec = (long)(timeout_ms / 1000u);
    tv.tv_usec = (long)((timeout_ms % 1000u) * 1000u);
    n = select((int)(r + 1), &set, NULL, NULL, &tv);
    return (n < 0) ? -1 : ((n > 0) ? 1 : 0);
}

PxSock px_accept(PxSock listener, uint32_t timeout_ms)
{
    if (px_wait_readable(listener, timeout_ms) != 1) {
        return PX_NOSOCK;
    }
    return cooked(accept(raw(listener), NULL, NULL));
}

PxSock px_connect(unsigned port)
{
    struct sockaddr_in a;
    RawSock s = socket(AF_INET, SOCK_STREAM, 0);
    if (s == RAW_BAD) {
        return PX_NOSOCK;
    }
    loopback_addr(&a, port);
    if (connect(s, (struct sockaddr *)&a, sizeof a) != 0) {
        raw_close(s);
        return PX_NOSOCK;
    }
    return cooked(s);
}

void px_close(PxSock s)
{
    if (s >= 0) {
        raw_close(raw(s));
    }
}

#ifndef MSG_NOSIGNAL
#define MSG_NOSIGNAL 0
#endif

long px_sock_send(PxSock s, const void *buf, size_t len)
{
    size_t off = 0;
    while (off < len) {
        int n = (int)send(raw(s), (const char *)buf + off, (int)((len - off > 65536u) ? 65536u : (len - off)),
                          MSG_NOSIGNAL);
        if (n <= 0) {
            return -1;
        }
        off += (size_t)n;
    }
    return (long)len;
}

long px_sock_recv(PxSock s, void *buf, size_t cap)
{
    int n = (int)recv(raw(s), (char *)buf, (int)((cap > 65536u) ? 65536u : cap), 0);
    return (n < 0) ? -1 : (long)n;
}

/* ---- connections ----------------------------------------------------------------------------------------------- */

typedef struct {
    uint8_t *in; /* bytes the Mac sent */
    size_t in_len;
    size_t in_pos;
    int closed;
    uint8_t *out; /* bytes the console sent */
    size_t out_len;
} Loop;

#ifdef MCP_HOST_THREADS /* the tsan target: the loopbacks are touched by the net thread, the worker and the test's Mac side */
#include <pthread.h>
static pthread_mutex_t g_loop_mu = PTHREAD_MUTEX_INITIALIZER;
#define LOOP_LOCK() ((void)pthread_mutex_lock(&g_loop_mu))
#define LOOP_UNLOCK() ((void)pthread_mutex_unlock(&g_loop_mu))
#else
#define LOOP_LOCK() ((void)0)
#define LOOP_UNLOCK() ((void)0)
#endif

static PxSock g_socks[PX_CONNS];
static int g_socks_init;
static Loop g_loops[PX_LOOPS];

static void socks_init(void)
{
    int i;
    if (!g_socks_init) {
        for (i = 0; i < PX_CONNS; i++) {
            g_socks[i] = PX_NOSOCK;
        }
        g_socks_init = 1;
    }
}

void px_conn_set(int conn, PxSock s)
{
    socks_init();
    if (conn >= 0 && conn < PX_CONNS) {
        g_socks[conn] = s;
    }
}

static Loop *loop_of(int conn)
{
    return (conn >= PX_LOOP_BASE && conn < PX_LOOP_BASE + PX_LOOPS) ? &g_loops[conn - PX_LOOP_BASE] : NULL;
}

static int grow(uint8_t **buf, size_t len, size_t add)
{
    uint8_t *p = (uint8_t *)realloc(*buf, len + add + 1u);
    if (p == NULL) {
        return -1;
    }
    *buf = p;
    return 0;
}

void px_loop_feed(int conn, const void *p, size_t n)
{
    Loop *l = loop_of(conn);
    LOOP_LOCK();
    if (l != NULL && n > 0u && grow(&l->in, l->in_len, n) == 0) {
        memcpy(l->in + l->in_len, p, n);
        l->in_len += n;
    }
    LOOP_UNLOCK();
}

size_t px_loop_take(int conn, void *buf, size_t cap)
{
    Loop *l = loop_of(conn);
    size_t n;
    LOOP_LOCK();
    if (l == NULL || l->out_len == 0u) {
        LOOP_UNLOCK();
        return 0;
    }
    n = (l->out_len < cap) ? l->out_len : cap;
    memcpy(buf, l->out, n);
    memmove(l->out, l->out + n, l->out_len - n);
    l->out_len -= n;
    LOOP_UNLOCK();
    return n;
}

size_t px_loop_pending(int conn)
{
    Loop *l = loop_of(conn);
    size_t n;
    LOOP_LOCK();
    n = (l != NULL) ? l->out_len : 0u;
    LOOP_UNLOCK();
    return n;
}

void px_loop_reset(int conn)
{
    Loop *l = loop_of(conn);
    LOOP_LOCK();
    if (l != NULL) {
        free(l->in);
        free(l->out);
        memset(l, 0, sizeof *l);
    }
    LOOP_UNLOCK();
}

void px_loop_close(int conn)
{
    Loop *l = loop_of(conn);
    LOOP_LOCK();
    if (l != NULL) {
        l->closed = 1;
    }
    LOOP_UNLOCK();
}

int plat_net_writable(int conn)
{
    int r = 1;
    plat_mem_nolock("plat_net_writable");
    LOOP_LOCK();
    if (px.net_room_on && (px.net_room_conn < 0 || px.net_room_conn == conn) && px.net_room == 0u) {
        r = 0; /* a peer that reads no more bytes */
    }
    LOOP_UNLOCK();
    if (px.force_writable) {
        r = 1;
    }
    if (loop_of(conn) != NULL) {
        return r;
    }
    socks_init();
    /* A real socket (the fake console): plat_net_send blocks until all is sent, so it is writable while it is open. */
    return (conn >= 0 && conn < PX_CONNS && g_socks[conn] != PX_NOSOCK) ? r : 0;
}

static int wb_index(int conn)
{
    if (conn >= 0 && conn < PX_CONNS) {
        return conn;
    }
    return (conn >= PX_LOOP_BASE && conn < PX_LOOP_BASE + PX_LOOPS) ? PX_CONNS + (conn - PX_LOOP_BASE) : -1;
}

static int has_room(int conn)
{
    int room_ok = 1;
    LOOP_LOCK();
    if (px.net_room_on && (px.net_room_conn < 0 || px.net_room_conn == conn) && px.net_room == 0u) {
        room_ok = 0;
    }
    LOOP_UNLOCK();
    return room_ok;
}

/* The poll the glue runs: 1 writable, 0 full, -1 error bit. */
static int fake_poll(int conn)
{
    if (px.poll_err) {
        return -1;
    }
    return (has_room(conn) || px.force_writable) ? 1 : 0;
}

/* The bytes go out (the existing fake: a loopback buffer or a real socket). *sent = bytes taken. */
static int raw_send(int conn, const void *buf, size_t len, size_t *sent)
{
    Loop *l = loop_of(conn);
    *sent = 0;
    LOOP_LOCK();
    if (px.net_room_on && (px.net_room_conn < 0 || px.net_room_conn == conn)) { /* M8b: a peer that reads only net_room more bytes */
        if (len > px.net_room) {
            len = px.net_room;
        }
        px.net_room -= len;
    }
    LOOP_UNLOCK();
    if (len == 0u) {
        return PLAT_OK;
    }
    if (l != NULL) {
        LOOP_LOCK();
        if (grow(&l->out, l->out_len, len) != 0) {
            LOOP_UNLOCK();
            return PLAT_E_IO;
        }
        memcpy(l->out + l->out_len, buf, len);
        l->out_len += len;
        LOOP_UNLOCK();
        *sent = len;
        return PLAT_OK;
    }
    socks_init();
    if (conn < 0 || conn >= PX_CONNS || g_socks[conn] == PX_NOSOCK) {
        return PLAT_E_INVAL;
    }
    if (px_sock_send(g_socks[conn], buf, len) != (long)len) {
        return PLAT_E_IO;
    }
    *sent = len;
    return PLAT_OK;
}

static void after_send(int conn, size_t n)
{
    if (n == 0u) {
        return;
    }
    if (px.manual_time && px.send_rate_bps != 0u) { /* the link's speed in fake time */
        px.send_rate_acc += (uint64_t)n * 1000u;
        px.now_ms += (uint32_t)(px.send_rate_acc / px.send_rate_bps);
        px.send_rate_acc %= px.send_rate_bps;
    }
    if (px.send_hook != NULL) {
        px.send_hook(conn, n);
    }
}

/* The glue's plat_net_send, modelled (PLAN 5.2): lever s2 off polls first; on, polls only after a would-block. The raw result
 * goes through session_send_judge. */
int plat_net_send(int conn, const void *buf, size_t len, size_t *sent)
{
    plat_mem_nolock("plat_net_send");
    int s2 = (shot_levers() & LEVER_S2) != 0u;
    int idx = wb_index(conn);
    int w = 1;
    int32_t code;
    size_t n = 0;
    uint8_t dummy = 0;
    int rc;
    if (buf == NULL || sent == NULL) {
        return PLAT_E_INVAL;
    }
    *sent = 0;
    px.send_calls++;
    if (px.send_fail_code != 0 || px.poll_err != 0) {
        px.fault_calls++;
    }
    if (!s2) {
        px.pre_polls++;
        w = fake_poll(conn);
        if (w == 0) {
            return PLAT_OK; /* nothing taken; the caller waits */
        }
    }
    if (w > 0 && px.send_fail_code != 0) {
        code = px.send_fail_code;
    } else if (w > 0 && !has_room(conn)) {
        code = px.wb_as_minus1 ? -1 : NET_E_AGAIN; /* a full socket */
    } else if (w > 0) {
        rc = raw_send(conn, buf, len, &n);
        code = (rc != PLAT_OK) ? (int32_t)rc : (int32_t)n;
        if (rc != PLAT_OK) {
            return rc;
        }
    } else {
        code = 0;
    }
    if (s2 && code < 0) {
        px.post_polls++;
        w = fake_poll(conn);
        if (code == -1 && w == 0) {
            code = NET_E_AGAIN;
        }
    }
    rc = session_send_judge(code, w, idx >= 0 ? &px.wb_run[idx] : &dummy);
    if (rc > 0) {
        *sent = (size_t)rc;
        after_send(conn, *sent);
        return PLAT_OK;
    }
    return rc;
}

int plat_net_setopt(int conn, int level, int name, const void *val, size_t len, int32_t *code)
{
    unsigned which;
    plat_mem_nolock("plat_net_setopt");
    if (val == NULL || code == NULL || len != sizeof(int)) {
        return PLAT_E_INVAL;
    }
    which = (level == NET_LVL_TCP && name == NET_OPT_NODELAY) ? 0u : (level == NET_LVL_SOCKET && name == NET_OPT_SNDBUF) ? 1u : 2u;
    if (which > 1u) {
        return PLAT_E_INVAL;
    }
    px.setopt_calls[which]++;
    px.setopt_conn[which] = conn;
    memcpy(&px.setopt_last[which], val, sizeof(int));
    *code = px.setopt_code;
    return (px.setopt_fail || px.setopt_code != 0) ? PLAT_E_IO : PLAT_OK;
}

int plat_net_recv(int conn, void *buf, size_t cap, size_t *got)
{
    plat_mem_nolock("plat_net_recv");
    Loop *l = loop_of(conn);
    long n;
    if (buf == NULL || got == NULL) {
        return PLAT_E_INVAL;
    }
    *got = 0;
    if (l != NULL) {
        size_t avail;
        size_t c;
        int rc;
        LOOP_LOCK();
        avail = l->in_len - l->in_pos;
        c = (avail < cap) ? avail : cap;
        if (c > 0u) {
            memcpy(buf, l->in + l->in_pos, c);
            l->in_pos += c;
            *got = c;
            rc = PLAT_OK;
        } else {
            rc = l->closed ? PLAT_E_CLOSED : PLAT_OK;
        }
        LOOP_UNLOCK();
        return rc;
    }
    socks_init();
    if (conn < 0 || conn >= PX_CONNS || g_socks[conn] == PX_NOSOCK) {
        return PLAT_E_INVAL;
    }
    if (px_wait_readable(g_socks[conn], 0u) != 1) {
        return PLAT_OK;
    }
    n = px_sock_recv(g_socks[conn], buf, cap);
    if (n < 0) {
        return PLAT_E_IO;
    }
    if (n == 0) {
        return PLAT_E_CLOSED;
    }
    *got = (size_t)n;
    return PLAT_OK;
}

/* ---- the fake console's world ---------------------------------------------------------------------------------- */

static void loops_reset(void)
{
    int i;
    for (i = 0; i < PX_LOOPS; i++) {
        free(g_loops[i].in);
        free(g_loops[i].out);
        memset(&g_loops[i], 0, sizeof g_loops[i]);
    }
}

void px_fake_reset(void)
{
    uint8_t *v = px.vram;
    PlatFbRegs *r;
    memset(&px, 0, sizeof px);
    px.vram = (uint8_t *)calloc(SHOT_VRAM_SIZE, 1u);
    free(v);
    loops_reset();
    px.free_bytes[PLAT_REGION_SYSTEM] = 8u * 1024u * 1024u;
    px.free_bytes[PLAT_REGION_BASE] = 20u * 1024u * 1024u;
    px.free_bytes[PLAT_REGION_APPLICATION] = 60u * 1024u * 1024u;
    px.net_room_conn = -1;
    px.now_ms = 1000u;
    px.ticks = 1000000u;
    px.rnd_state = 0x9E3779B97F4A7C15ull;
#ifdef MCP_RADIO
    px.radio.byte = 1u;
#endif
    /* top: RGB565, 400 lines (3D bit 5 clear, normal-2D bit 6 set), buffer 1 at VRAM+0; bottom: RGB565, 320 lines */
    r = &px.regs[0];
    r->sel = 0; r->addr1 = SHOT_VRAM_PA; r->addr2 = SHOT_VRAM_PA + 0x100000u; r->fmt = 2u | 0x40u; r->stride = 480u;
    r = &px.regs[1];
    r->sel = 0; r->addr1 = SHOT_VRAM_PA + 0x200000u; r->addr2 = SHOT_VRAM_PA + 0x280000u; r->fmt = 2u; r->stride = 480u;
    r = &px.regs[2];
    r->sel = 0; r->addr1 = SHOT_VRAM_PA + 0x300000u; r->addr2 = SHOT_VRAM_PA + 0x380000u; r->fmt = 2u | 0x40u;
    r->stride = 480u;
}

void px_random_seed(uint64_t seed)
{
    px.rnd_state = seed | 1u;
}

void px_random_queue(const uint8_t *p, size_t n)
{
    px.rnd_len = (n > sizeof px.rnd_queue) ? sizeof px.rnd_queue : n;
    px.rnd_pos = 0;
    if (p != NULL && px.rnd_len > 0u) {
        memcpy(px.rnd_queue, p, px.rnd_len);
    }
}

void px_pattern(unsigned screen, unsigned col, unsigned row, uint8_t *r, uint8_t *g, uint8_t *b, uint8_t *a)
{
    *r = (uint8_t)(col * 7u + screen * 40u);
    *g = (uint8_t)(row * 3u + col);
    *b = (uint8_t)(col ^ row);
    *a = 0xFFu;
}

int px_fake_paint(unsigned screen)
{
    const PlatFbRegs *r;
    unsigned fmt;
    unsigned bpp;
    unsigned lines;
    unsigned col;
    uint32_t addr;
    if (screen > 2u || px.vram == NULL) {
        return -1;
    }
    r = &px.regs[screen];
    fmt = r->fmt & 7u;
    bpp = pixfmt_bpp(fmt);
    lines = (screen == 1u) ? 320u : ((((r->fmt >> 5) & 1u) != 0u || ((r->fmt >> 6) & 1u) != 0u) ? 400u : 800u);
    addr = ((r->sel & 1u) != 0u) ? r->addr2 : r->addr1;
    if (bpp == 0u || r->stride < 240u * bpp || (uint64_t)r->stride * lines == 0u ||
        !shot_range_ok(addr, (uint64_t)r->stride * lines) || addr < SHOT_VRAM_PA ||
        (uint64_t)addr + (uint64_t)r->stride * lines > (uint64_t)SHOT_VRAM_PA + SHOT_VRAM_SIZE) {
        return -1;
    }
    for (col = 0; col < lines; col++) {
        uint8_t *line = px.vram + (addr - SHOT_VRAM_PA) + (size_t)col * r->stride;
        unsigned row;
        memset(line, 0xEE, r->stride);
        for (row = 0; row < 240u; row++) {
            uint8_t cr;
            uint8_t cg;
            uint8_t cb;
            uint8_t ca;
            px_pattern(screen, col, row, &cr, &cg, &cb, &ca);
            (void)pixfmt_from_rgba(fmt, cr, cg, cb, ca, line + row * bpp);
        }
    }
    return 0;
}

/* ---- plat.h, the M1s-1 half ------------------------------------------------------------------------------------ */

int plat_scr_regs(unsigned screen, PlatFbRegs *out)
{
    plat_mem_nolock("plat_scr_regs");
    if (screen > 2u || out == NULL) {
        return PLAT_E_INVAL;
    }
    *out = px.regs[screen];
    return PLAT_OK;
}

int plat_scr_flush(uint32_t paddr, size_t len)
{
    plat_mem_nolock("plat_scr_flush");
    (void)paddr;
    (void)len;
    px.flush_calls++;
    return PLAT_OK;
}

int plat_scr_copy(uint32_t paddr, void *dst, size_t len)
{
    plat_mem_nolock("plat_scr_copy");
    if (dst == NULL || px.vram == NULL || len == 0u || len > SHOT_STRIP_BYTES || paddr < SHOT_VRAM_PA ||
        (uint64_t)paddr + len > (uint64_t)SHOT_VRAM_PA + SHOT_VRAM_SIZE) {
        return PLAT_E_INVAL;
    }
    memcpy(dst, px.vram + (paddr - SHOT_VRAM_PA), len);
    px.copy_calls++;
    px.bytes_copied += (unsigned long)len;
    if (px.hook != NULL) {
        px.hook(px.copy_calls);
    }
    return PLAT_OK;
}

int plat_menu_is_open(void)
{
    plat_mem_nolock("plat_menu_is_open");
    return px.menu_open;
}

int plat_region_free(unsigned region, uint64_t *bytes)
{
    plat_mem_nolock("plat_region_free");
    if (region > 2u || bytes == NULL) {
        return PLAT_E_INVAL;
    }
    px.region_reads[region]++;
    if (px.region_hook != NULL) {
        px.region_hook();
    }
    *bytes = px.free_bytes[region];
    return PLAT_OK;
}

#define LEDGER_PAGE 4096u

static size_t pages_of(size_t bytes)
{
    return (bytes + LEDGER_PAGE - 1u) / LEDGER_PAGE * LEDGER_PAGE;
}

size_t px_ledger_total(void)
{
    size_t t = px.held_other;
    unsigned i;
    for (i = 0; i < 8u; i++) {
        if (px.ledger[i].p != NULL) {
            t += px.ledger[i].bytes;
        }
    }
    return t;
}

uint32_t px_held_total(void)
{
    return (uint32_t)px_ledger_total();
}

void *plat_arena_take(size_t bytes)
{
    void *p;
    unsigned i;
    size_t pg = pages_of(bytes);
    px.arena_takes++;
    if (px.arena_fail > 0) {
        px.arena_fail--;
        return NULL;
    }
    if (px.burst_held || (px.cap_bytes != 0u && px_ledger_total() + pg > px.cap_bytes)) {
        px.arena_refused++;
        return NULL;
    }
    for (i = 0; i < 8u && px.ledger[i].p != NULL; i++) {
    }
    if (i == 8u) {
        px.arena_refused++;
        return NULL;
    }
    p = malloc(bytes);
    if (p != NULL) {
        px.ledger[i].p = p;
        px.ledger[i].bytes = pg;
        px.arena_live++;
        px.arena_last = bytes;
    }
    return p;
}

void plat_arena_give(void *p)
{
    unsigned i;
    plat_mem_nolock("plat_arena_give");
    if (p != NULL) {
        for (i = 0; i < 8u; i++) {
            if (px.ledger[i].p == p) {
                px.ledger[i].p = NULL;
                px.ledger[i].bytes = 0;
            }
        }
        free(p);
        px.arena_live--;
    }
}

int px_hold(size_t bytes)
{
    size_t pg = pages_of(bytes);
    if (px.cap_bytes != 0u && px_ledger_total() + pg > px.cap_bytes) {
        return -1;
    }
    px.held_other += pg;
    return 0;
}

void px_unhold(void)
{
    px.held_other = 0;
}

/* The burst arena: outside the cap, and only when nothing else is held (PLAN 2.4) */
uint8_t *px_burst_take(size_t bytes)
{
    uint8_t *p;
    px.arena_takes++;
    if (px.burst_held || px_ledger_total() != 0u) {
        px.arena_refused++;
        return NULL;
    }
    p = (uint8_t *)malloc(bytes);
    if (p != NULL) {
        px.burst_held = 1;
        px.burst_p = p;
        px.arena_live++;
        px.arena_last = bytes;
    }
    return p;
}

void px_burst_give(uint8_t *p)
{
    plat_mem_nolock("px_burst_give");
    if (p != NULL && p == px.burst_p) {
        free(p);
        px.burst_p = NULL;
        px.burst_held = 0;
        px.arena_live--;
    }
}

uint32_t plat_now_ms(void)
{
    struct timespec ts;
    if (px.manual_time) {
        return px.now_ms + px.skew_ms; /* a test's per-thread clock offset (wraps like the tick does) */
    }
    if (timespec_get(&ts, TIME_UTC) == 0) {
        return 0;
    }
    return (uint32_t)((uint64_t)ts.tv_sec * 1000u + (uint64_t)ts.tv_nsec / 1000000u);
}

uint64_t plat_ticks(void)
{
    plat_mem_nolock("plat_ticks");
    if (px.manual_time) {
        return px.ticks++;
    }
    return (uint64_t)plat_now_ms() * 268111u;
}

uint32_t plat_clock_secs2000(void)
{
    plat_mem_nolock("plat_clock_secs2000");
    return (uint32_t)((uint64_t)time(NULL) - 946684800u);
}

static uint64_t clock_base(void)
{
    return px.manual_time ? (uint64_t)px.now_ms : ((uint64_t)time(NULL) - 946684800u) * 1000u;
}

int plat_clock_get(uint64_t *user_ms, uint64_t *rtc_ms)
{
    plat_mem_nolock("plat_clock_get");
    *user_ms = clock_base() + (uint64_t)px.clock_off_ms;
    *rtc_ms = clock_base() + px.clock_rtc_off_ms;
    if (px.title_starts_at_clock_get != 0u) {
        px.running_title = px.title_starts_at_clock_get;
    }
    return PLAT_OK;
}

int plat_clock_set(uint64_t user_ms)
{
    plat_mem_nolock("plat_clock_set");
    px.clock_set_calls++;
    if (px.clock_set_fail) {
        return PLAT_E_IO;
    }
    px.clock_off_ms = (int64_t)(user_ms - clock_base());
    return px.clock_set_half ? PLAT_E_IO : PLAT_OK;
}

void plat_sleep_ms(uint32_t ms)
{
    plat_mem_nolock("plat_sleep_ms");
    if (px.manual_time) {
        px.now_ms += ms;
        return;
    }
#ifdef _WIN32
    Sleep((DWORD)ms);
#else
    {
        struct timespec ts;
        ts.tv_sec = (time_t)(ms / 1000u);
        ts.tv_nsec = (long)(ms % 1000u) * 1000000L;
        (void)nanosleep(&ts, NULL);
    }
#endif
}

static uint8_t next_random_byte(void)
{
    px.rnd_state ^= px.rnd_state << 13;
    px.rnd_state ^= px.rnd_state >> 7;
    px.rnd_state ^= px.rnd_state << 17;
    return (uint8_t)(px.rnd_state >> 24);
}

int plat_random(void *buf, size_t n)
{
    plat_mem_nolock("plat_random");
    uint8_t *p = (uint8_t *)buf;
    size_t i;
    if (buf == NULL) {
        return PLAT_E_INVAL;
    }
    for (i = 0; i < n; i++) {
        if (px.rnd_pos < px.rnd_len) {
            p[i] = px.rnd_queue[px.rnd_pos++];
        } else {
            p[i] = next_random_byte();
        }
    }
    return PLAT_OK;
}

uint8_t plat_random_source(void)
{
    plat_mem_nolock("plat_random_source");
    return px.rnd_source;
}

int plat_key_read(uint8_t key[32])
{
    plat_mem_nolock("plat_key_read");
    if (key == NULL) {
        return PLAT_E_INVAL;
    }
    if (px.key_io_error) {
        return PLAT_E_IO;
    }
    if (!px.have_key) {
        return PLAT_E_NOENT;
    }
    memcpy(key, px.key, 32u);
    return PLAT_OK;
}

/* ---- M1b-1 ---------------------------------------------------------------------------------------------------- */

int plat_key_write(const uint8_t key[32])
{
    plat_mem_nolock("plat_key_write");
    if (key == NULL) {
        return PLAT_E_INVAL;
    }
    if (px.key_write_fail) {
        return PLAT_E_IO;
    }
    memcpy(px.key, key, 32u);
    px.have_key = 1;
    px.key_writes++;
    return PLAT_OK;
}

int plat_net_peer(int conn, uint32_t *addr)
{
    plat_mem_nolock("plat_net_peer");
    int idx = (conn >= PX_LOOP_BASE) ? PX_CONNS + (conn - PX_LOOP_BASE) : conn;
    if (addr == NULL || idx < 0 || idx >= PX_CONNS + PX_LOOPS) {
        return PLAT_E_INVAL;
    }
    if (px.peer_fail) {
        return PLAT_E_IO;
    }
    *addr = (px.peer_addr[idx] != 0u) ? px.peer_addr[idx] : 0x7F000001u;
    return PLAT_OK;
}

int plat_quiet(uint32_t ms)
{
    plat_mem_nolock("plat_quiet");
    px.quiet_ms = ms;
    px.quiet_calls++;
    return PLAT_OK;
}

int plat_keep_awake(uint32_t minutes)
{
    plat_mem_nolock("plat_keep_awake");
    px.keep_min = minutes;
    px.keep_calls++;
    return PLAT_OK;
}

int plat_net_release(uint32_t minutes)
{
    plat_mem_nolock("plat_net_release");
    px.release_min = minutes;
    px.release_calls++;
    return PLAT_OK;
}

/* M5-1: one service's step in the model. ARM: off becomes 2 (started by the link, reply 1); on by hand or by the link answers
 * 2 (already on) and stays. DISARM: a 2 becomes 0 (reply 1); anything else answers 2 (not ours) and stays. */
static uint8_t arm_step(unsigned i, int disarm)
{
    uint8_t cur = px.arm_cur[i];
    if (disarm) {
        if (cur == 2u) {
            px.arm_cur[i] = 0u;
            return 1u;
        }
        return 2u;
    }
    if (cur == 0u) {
        px.arm_cur[i] = 2u;
        return 1u;
    }
    return 2u;
}

static void arm_model_apply(unsigned bits, int disarm, PlatArmResult *out)
{
    unsigned i;
    PlatArmResult r;
    memset(&r, 0, sizeof r);
    for (i = 0; i < 2u; i++) {
        if ((bits & (1u << i)) != 0u) {
            r.state[i] = arm_step(i, disarm);
        }
    }
    *out = px.arm_force ? px.arm_result : r;
}

int plat_arm(unsigned bits, uint32_t peer_addr, PlatArmResult *out)
{
    plat_mem_nolock("plat_arm");
    if (out == NULL) {
        return PLAT_E_INVAL;
    }
    if (!px.arm_enabled) {
        return PLAT_E_NOSYS;
    }
    px.arm_bits = bits;
    px.arm_peer = peer_addr;
    px.arm_calls++;
    if (px.arm_model) {
        arm_model_apply(bits, 0, out);
    } else {
        *out = px.arm_result;
    }
    return PLAT_OK;
}

int plat_disarm(unsigned bits, PlatArmResult *out)
{
    plat_mem_nolock("plat_disarm");
    if (out == NULL) {
        return PLAT_E_INVAL;
    }
    if (!px.arm_enabled) {
        return PLAT_E_NOSYS;
    }
    px.arm_bits = bits;
    px.disarm_calls++;
    px.order_disarm = ++px.order_clock;
    if (px.arm_model) {
        arm_model_apply(bits, 1, out);
    } else {
        *out = px.arm_result;
    }
    return PLAT_OK;
}

int plat_arm_state(uint8_t st[2])
{
    unsigned i;
    plat_mem_nolock("plat_arm_state");
    if (st == NULL) {
        return PLAT_E_INVAL;
    }
    if (!px.arm_enabled) {
        return PLAT_E_NOSYS;
    }
    for (i = 0; i < 2u; i++) {
        st[i] = px.arm_byte_set[i] ? px.arm_byte_val[i] : px.arm_cur[i];
    }
    return PLAT_OK;
}

int plat_running_title(uint64_t *tid)
{
    plat_mem_nolock("plat_running_title");
    if (tid == NULL || px.running_title_fail) {
        return PLAT_E_IO;
    }
    *tid = px.running_title;
    return PLAT_OK;
}

#ifdef MCP_LAUNCH
/* ---- LF-1: the fake launcher (plat.h plat_app_*; PxApp in plat_posix.h) ---- */

int plat_app_available(void)
{
    plat_mem_nolock("plat_app_available");
    return px.app.unavailable ? 0 : 1;
}

int plat_app_debugger_on(void)
{
    plat_mem_nolock("plat_app_debugger_on");
    return px.app.dbg_off ? 0 : 1;
}

int plat_app_arm(void)
{
    plat_mem_nolock("plat_app_arm");
    px.app.arm_calls++;
    if (px.app.arm_err != 0) {
        return px.app.arm_err;
    }
    if (px.app.dbg_off) {
        return PLAT_E_APP_NODBG;
    }
    if (px.app.armed || px.app.caught) {
        return PLAT_E_APP_ARMED;
    }
    px.app.armed = 1;
    return PLAT_OK;
}

int plat_app_launch_ns(uint64_t tid, uint8_t media, uint32_t flags, int32_t *ns)
{
    plat_mem_nolock("plat_app_launch_ns");
    px.app.launch_calls++;
    px.app.launch_tid = tid;
    px.app.launch_media = media;
    px.app.launch_flags = flags;
    *ns = 0;
    if (px.app.ns_busy) {
        return PLAT_E_BUSY;
    }
    if (px.app.ns_err != 0) {
        *ns = px.app.ns_err;
        return px.app.ns_err;
    }
    return PLAT_OK;
}

int plat_app_wait(uint64_t tid, int catch_it, uint32_t wait_ms, PlatAppSeen *out)
{
    uint64_t ran = (px.app.other_title != 0u) ? px.app.other_title : tid;
    plat_mem_nolock("plat_app_wait");
    px.app.wait_calls++;
    px.app.wait_catch = (unsigned)catch_it;
    px.app.wait_ms = wait_ms;
    memset(out, 0, sizeof *out);
    if (px.app.no_launch || (!catch_it && ran != tid)) {
        out->outcome = PLAT_APP_NOLAUNCH;
        out->waited_ms = (uint16_t)wait_ms;
        if (px.manual_time) {
            px.now_ms += wait_ms;
        }
        return PLAT_OK;
    }
    px.running_title = ran;
    out->waited_ms = 300u;
    out->pid = (px.app.pid != 0u) ? px.app.pid : 0x42u;
    out->pm_flags = 0xA5u;
    if (px.manual_time) {
        px.now_ms += 300u;
    }
    if (catch_it && px.app.uncaught) {
        out->outcome = PLAT_APP_UNCAUGHT;
        return PLAT_OK;
    }
    out->outcome = PLAT_APP_SEEN;
    out->title_id = ran;
    if (catch_it) {
        out->caught = 1u;
        px.app.armed = 0;
        px.app.caught = 1;
        px.app.caught_title = ran;
    }
    return PLAT_OK;
}

void plat_app_release(void)
{
    plat_mem_nolock("plat_app_release");
    px.app.release_calls++;
    px.app.caught = 0;
    px.app.taken = 0;
}

int plat_app_disarm(void)
{
    plat_mem_nolock("plat_app_disarm");
    px.app.disarm_calls++;
    if (px.app.disarm_timeout) { /* LF-6b: the task did not end in 2 s; the arm stands */
        return PLAT_E_BUSY;
    }
    px.app.armed = 0;
    return PLAT_OK;
}

void plat_app_late(void)
{
    plat_mem_nolock("plat_app_late");
    px.app.late_calls++;
}

int plat_app_taken(void)
{
    plat_mem_nolock("plat_app_taken");
    return px.app.taken ? 1 : 0;
}

int plat_app_note_store(const uint8_t note[PLAT_APP_NOTE_LEN])
{
    static const uint8_t zero[PLAT_APP_NOTE_LEN];
    plat_mem_nolock("plat_app_note_store");
    px.app.note_stores++;
    if (px.app.note_store_err || (px.app.note_store_err_after != 0 && px.app.note_stores > (unsigned)px.app.note_store_err_after)) {
        return PLAT_E_IO;
    }
    memcpy(px.app.note, note, PLAT_APP_NOTE_LEN);
    if (memcmp(note, zero, PLAT_APP_NOTE_LEN) != 0) {
        memcpy(px.app.note_sent, note, PLAT_APP_NOTE_LEN);
    }
    return PLAT_OK;
}

int plat_app_note_load(uint8_t note[PLAT_APP_NOTE_LEN])
{
    plat_mem_nolock("plat_app_note_load");
    px.app.note_loads++;
    if (px.app.note_load_err) {
        return PLAT_E_IO;
    }
    memcpy(note, px.app.note, PLAT_APP_NOTE_LEN);
    if (px.app.note_bad) {
        note[8] ^= 1u;
    }
    return PLAT_OK;
}

/* The console restarts as for REBOOT, and HOME opens the noted title; the note works once. */
int plat_app_restart(void)
{
    plat_mem_nolock("plat_app_restart");
    px.app.restart_calls++;
    px.order_reboot = ++px.order_clock;
    if (px.app.restart_fail) {
        return PLAT_E_IO;
    }
    px.app.front_title = (px.app.note[0] == 3u) ? rd_u64(px.app.note + 8) : 0u;
    px.running_title = px.app.front_title;
    memset(px.app.note, 0, sizeof px.app.note);
    px.reboot_pending = 1;
    return PLAT_OK;
}

#ifdef MCP_APP_CLOSE
int plat_app_close(uint64_t tid, int32_t *ns, int32_t *pm, uint16_t *gone_ms)
{
    plat_mem_nolock("plat_app_close");
    px.app.close_calls++;
    px.app.launch_tid = tid;
    *ns = 0;
    *pm = 0;
    *gone_ms = 0u;
    if (px.app.ns_busy) {
        return PLAT_E_BUSY;
    }
    if (px.app.close_ns_err != 0) {
        *ns = px.app.close_ns_err; /* APT refused the order (no HOME in front): nothing is touched, no kill */
        return px.app.close_ns_err;
    }
    if (!px.app.home_route) { /* LF-7c1 B6, as the module: the order needs HOME in front; with the app in front APT refuses it, nothing is touched */
        *ns = (int32_t)0xC8A0CFF0;
        return (int)*ns;
    }
    if (px.app.close_stuck) {
        *gone_ms = 5000u;
        if (px.manual_time) {
            px.now_ms += 5000u;
        }
        return PLAT_E_IO;
    }
    px.running_title = 0u;
    px.app.armed = 0;
    px.app.caught = 0;
    *gone_ms = 120u;
    if (px.manual_time) {
        px.now_ms += 120u;
    }
    return PLAT_OK;
}
#endif /* MCP_APP_CLOSE */
#endif

int plat_stop_link(void)
{
    plat_mem_nolock("plat_stop_link");
    px.stop_calls++;
    px.order_stop = ++px.order_clock;
    return px.stop_fail ? PLAT_E_IO : PLAT_OK;
}

int plat_reboot(int off)
{
    plat_mem_nolock("plat_reboot");
    px.reboot_calls++;
    px.reboot_off = off;
    px.order_reboot = ++px.order_clock;
    if (px.reboot_hook != NULL) {
        px.reboot_hook();
    }
    if (px.reboot_fail) {
        return PLAT_E_IO;
    }
    px.reboot_pending = 1;
    return PLAT_OK;
}

int plat_has_arm(void)
{
    plat_mem_nolock("plat_has_arm");
    return px.arm_enabled;
}

#ifndef MCP_TITLES
/* A set without the title commands has no host/plat_am.c: the file layer's per-job arena comes from here (plat_am.c has the counted one). */
uint8_t *plat_job_arena_take(size_t *cap)
{
    size_t n = px.job_cap != 0u ? px.job_cap : 512u * 1024u;
    uint8_t *p = (uint8_t *)malloc(n);
    if (p != NULL) {
        *cap = n;
        px.job_live++;
    }
    return p;
}

void plat_job_arena_give(uint8_t *p)
{
    if (p != NULL) {
        px.job_live--;
    }
    free(p);
}
#endif

#ifdef MCP_RADIO
/* ---- WO-1: the fake radio (see PxRadio in plat_posix.h; WIRELESS-OFF.md 26.2.1 step 4 in fake time) ---- */
void px_radio_hand_on(void)
{
    px.radio.byte = 1u;
}

/* A fake reboot (N2): bytes 130 to 132 are "this boot", so the machine and its counters start over. The knobs (what the fake
 * answers) stay; the byte reads on again; an off that was under way ends as reason 5, and the boot's own recovery has turned the
 * radio on and deleted the note. */
void px_radio_reboot(void)
{
    PxRadio keep = px.radio;
    int had = (keep.phase != RADIO_PH_IDLE) || keep.note_present;
    PxRadio *r = &px.radio;
    memset(r, 0, sizeof *r);
    r->not_usable = keep.not_usable;
    r->land_mode = keep.land_mode;
    r->land_passes = keep.land_passes;
    r->land_ms = keep.land_ms;
    r->on_fail_calls = keep.on_fail_calls;
    r->assoc_ms = keep.assoc_ms;
    r->svc_on[0] = keep.svc_on[0];
    r->svc_on[1] = keep.svc_on[1];
    r->forced = keep.forced;
    r->note_fail = keep.note_fail;
    r->fail_disarm = keep.fail_disarm;
    r->park_timeout = keep.park_timeout;
    r->net_held = keep.net_held;
    r->byte = 1u;
    if (had) {
        r->end = RADIO_END_REBOOT;
    }
}

void px_radio_boot_with_note(void)
{
    px.radio.end = RADIO_END_REBOOT;
    px.radio.boot_line = 1u;
    px.radio.note_present = 1;
}

int plat_radio_hand_on(void)
{
    uint8_t st[2] = { 0u, 0u };
    unsigned i;
    plat_mem_nolock("plat_radio_hand_on");
    for (i = 0; i < 2u; i++) {
        if (!px.radio.svc_on[i]) {
            continue;
        }
        if (plat_arm_state(st) != PLAT_OK) {
            return 1; /* NOSYS: the link cannot have armed it */
        }
        if (st[i] != 2u) {
            return 1; /* by hand (1), or off by our flag while the global says on: not ours either way */
        }
    }
    return 0;
}

int plat_radio_forced(void)
{
    plat_mem_nolock("plat_radio_forced");
    return px.radio.forced;
}

int plat_radio_note_write(const uint8_t note[RADIO_NOTE_LEN])
{
    plat_mem_nolock("plat_radio_note_write");
    if (note == NULL) {
        return PLAT_E_INVAL;
    }
    px.radio.note_writes++;
    if (px.radio.note_fail != 0) {
        return px.radio.note_fail;
    }
    memcpy(px.radio.note, note, RADIO_NOTE_LEN);
    px.radio.note_present = 1;
    return PLAT_OK;
}

int plat_radio_note_delete(void)
{
    plat_mem_nolock("plat_radio_note_delete");
    px.radio.note_deletes++;
    px.radio.note_present = 0;
    return PLAT_OK;
}

static void radio_fail(uint8_t end, uint32_t detail)
{
    px.radio.end = end; /* a post failure: nothing was turned off, so the end is now */
    px.radio.done = RADIO_DONE_FAILED;
    px.radio.done_detail = detail;
}

static void radio_done_fail(PxRadio *r, uint32_t detail)
{
    r->done = RADIO_DONE_FAILED; /* the off was not confirmed: byte 130 is set when the off ends */
    r->done_detail = detail;
}

/* Steps 3a to 3d. */
int plat_radio_off(uint32_t seconds, unsigned *disarm)
{
    unsigned bits = 0u;
    unsigned i;
    PxRadio *r = &px.radio;
    plat_mem_nolock("plat_radio_off");
    for (i = 0; i < 2u; i++) {
        if (px.arm_cur[i] == 2u) {
            bits |= 1u << i;
        }
    }
    if (disarm != NULL) {
        *disarm = bits;
    }
    if (r->fail_disarm && bits != 0u) { /* 3a: still on after the disarm */
        radio_fail(RADIO_END_HELD, RADIO_IO_HELD);
        return 0;
    }
    for (i = 0; i < 2u; i++) {
        if ((bits >> i) & 1u) {
            px.arm_cur[i] = 0u;
            r->svc_on[i] = 0;
        }
    }
    r->ncr_set = 1u; /* McpNet_Suspend(NCR_RADIO) */
    if (r->park_timeout) { /* 3b */
        r->ncr_set = 0u;
        r->resume_calls++;
        radio_fail(RADIO_END_PARK, RADIO_IO_PARK);
        return 0;
    }
#ifndef MCP_RADIO_UNDER_LOCK
    if (r->net_held) { /* 3c (skipped when the lock is held across the call) */
        r->ncr_set = 0u;
        r->resume_calls++;
        radio_fail(RADIO_END_HELD, RADIO_IO_HELD);
        return 0;
    }
#endif
    r->off_calls++; /* 3d: from here OFF_PENDING whatever the call returned */
    r->last_seconds = seconds;
    r->call_ms = plat_now_ms();
    r->last_tick_ms = r->call_ms;
    r->deadline_ms = (uint64_t)r->call_ms + (uint64_t)seconds * 1000u;
    r->phase = RADIO_PH_OFF_PENDING;
    r->done = RADIO_DONE_PENDING;
    r->done_detail = 0u;
    r->seen_off = 0u;
    r->late_logged = 0u;
    r->on_failed_logged = 0u;
    r->window_ms = 0u;
    r->passes_since_call = 0u;
    r->page_req = 0u;
    if (r->land_mode == PX_LAND_PASSES && r->land_passes == 0u) {
        r->byte = 0u;
    }
    return 1;
}

static void radio_on_call(PxRadio *r)
{
    r->on_calls++;
    if (r->on_fail_calls != 0u) {
        if (r->on_fail_calls != 0xFFFFFFFFu) {
            r->on_fail_calls--;
        }
        return; /* the call did nothing: the byte stays off */
    }
    r->byte = 1u;
}

static void radio_to_on_confirm(PxRadio *r, uint8_t end)
{
    if (end != 0u) {
        r->pend_end = end;
    }
    radio_on_call(r);
    r->phase = RADIO_PH_ON_CONFIRM;
    r->window_ms = 0u;
}

static void radio_end(PxRadio *r, uint32_t now)
{
    (void)now;
    if (r->boot) { /* a boot's end: the radio is on, the link resumed, the note stays for the 60 s watch (stage 2) */
        r->end = r->pend_end;
        r->off_ms_set = 1;
        r->boot_line = 0u;
        r->ncr_set = 0u; /* McpNet_Resume(NCR_RADIO) */
        r->resume_calls++;
        r->phase = RADIO_PH_BOOT_ON;
        r->stage = 2u;
        return;
    }
    r->off_ms_set = 1; /* the length itself was latched at the first on reading (radio_enter_assoc) */
    r->end = r->pend_end;
    r->note_present = 0; /* the end deletes the note */
    r->ncr_set = 0u; /* McpNet_Resume(NCR_RADIO) */
    r->resume_calls++;
    r->phase = RADIO_PH_IDLE;
    r->boot_line = 0u;
}

static void radio_enter_assoc(PxRadio *r, uint32_t now)
{
    /* STATUS byte 132 (S3, WIRELESS-OFF.md 26.6, W9): the off's own length, from the first off reading to the first on reading. Every
     * way into ASSOC (the on after the confirm, the retry, the hand-on edge) is a first on reading; the association time after it
     * is not part of it. 0 when the off was never seen. */
    r->off_ms_last = r->seen_off ? (uint32_t)(now - r->off_seen_ms) : 0u;
    r->phase = RADIO_PH_ASSOC;
    r->phase_ms = now;
}

static void radio_pending(PxRadio *r, uint32_t now, uint32_t dt)
{
    if (r->land_mode == PX_LAND_PASSES && r->passes_since_call >= r->land_passes) {
        r->byte = 0u;
    } else if (r->land_mode == PX_LAND_AT_MENU_CLOSE && !px.menu_open) {
        r->byte = 0u;
    } else if (r->land_mode == PX_LAND_MS && (uint32_t)(now - r->call_ms) >= r->land_ms) {
        r->byte = 0u;
    }
    if (r->page_req) {
        r->page_req = 0u;
        radio_done_fail(r, RADIO_IO_NOT_SEEN);
        radio_to_on_confirm(r, RADIO_END_PAGE);
    } else if (r->byte == 0u) {
        r->seen_off = 1u;
        r->phase = RADIO_PH_OFF;
        r->count++;
        r->off_seen_ms = now;
        r->confirm_ms = now - r->call_ms;
        r->done = RADIO_DONE_OK;
    } else if ((uint64_t)now >= r->deadline_ms) {
        radio_done_fail(r, RADIO_IO_NOT_SEEN);
        radio_to_on_confirm(r, RADIO_END_NOT_CONFIRMED);
    } else {
        if (!px.menu_open) {
            r->window_ms += dt;
        }
        if (r->window_ms >= 5000u) {
            radio_done_fail(r, RADIO_IO_NOT_SEEN);
            radio_to_on_confirm(r, RADIO_END_NOT_CONFIRMED);
        }
    }
}

static void radio_off_phase(PxRadio *r, uint32_t now)
{
    if (r->page_req) {
        r->page_req = 0u;
        radio_to_on_confirm(r, RADIO_END_PAGE);
    } else if ((uint64_t)now >= r->deadline_ms) {
        radio_to_on_confirm(r, RADIO_END_TIMER);
    } else if (r->byte == 1u) { /* the edge: a hand-on, no on call, straight to ASSOC */
        r->pend_end = RADIO_END_HAND;
        radio_enter_assoc(r, now);
    }
}

static void radio_confirm_retry(PxRadio *r, uint32_t now, uint32_t dt)
{
    if (r->phase == RADIO_PH_ON_CONFIRM) {
        if (r->byte == 1u) {
            radio_enter_assoc(r, now);
            return;
        }
        if (!px.menu_open) {
            r->window_ms += dt;
        }
        if (r->window_ms >= 10000u) {
            r->phase = RADIO_PH_ON_RETRY;
            r->retry_ms = now;
            r->on_failed_logged = 1u; /* radio_on_failed, once per off */
        }
    } else {
        if (r->byte == 1u) {
            radio_enter_assoc(r, now);
        } else if ((uint32_t)(now - r->retry_ms) >= 5000u) {
            r->retry_ms = now;
            radio_on_call(r);
        }
    }
}

static void radio_assoc_settle(PxRadio *r, uint32_t now, uint32_t dt)
{
    if (r->phase == RADIO_PH_ASSOC) {
        if ((uint32_t)(now - r->phase_ms) < r->assoc_ms) {
            return;
        }
        if (r->seen_off || r->boot) {
            radio_end(r, now);
        } else {
            r->phase = RADIO_PH_SETTLE;
            r->window_ms = 0u;
        }
        return;
    }
    if (r->byte == 0u) { /* our own off landing late: one more on call, on every fall (the log line is once: late_logged) */
        r->late_logged = 1u;
        r->late_off_calls++;
        radio_to_on_confirm(r, 0u);
        return;
    }
    if (!px.menu_open) {
        r->window_ms += dt;
    }
    if (r->window_ms >= 10000u) {
        radio_end(r, now);
    }
}

/* The glue's rad_boot_step: stage 0 waits for the service and looks at the byte; stage 2 watches 60 s for an off that lands late. */
static void radio_boot_step(PxRadio *r, uint32_t now)
{
    if (r->stage == 0u) {
        if ((uint32_t)(now - r->phase_ms) < 1000u && r->phase_ms != 0u) {
            return;
        }
        r->phase_ms = now ? now : 1u;
        if (r->not_usable) {
            if ((uint32_t)(now - r->t_watch) >= 60000u) { /* the service never came: the network goes back */
                r->ncr_set = 0u;
                r->resume_calls++;
                r->note_present = 0;
                r->phase = RADIO_PH_IDLE;
                r->boot = 0u;
                r->boot_line = 0u;
            }
            return;
        }
        r->t_watch = now;
        r->stage = 1u;
        r->pend_end = RADIO_END_REBOOT;
        if (r->byte != 0u) {
            radio_enter_assoc(r, now);
        } else {
            radio_to_on_confirm(r, RADIO_END_REBOOT);
        }
        return;
    }
    if (r->byte == 0u) { /* stage 2: the byte fell: park first, then turn it on again */
        r->late_off_calls++;
        r->ncr_set = 1u; /* McpNet_Suspend(NCR_RADIO) */
        r->stage = 1u;
        radio_to_on_confirm(r, 0u);
    } else if ((uint32_t)(now - r->t_watch) >= 60000u) {
        r->ncr_set = 0u; /* S1: McpNet_Resume(NCR_RADIO): a link that restarted inside the watch started parked */
        r->resume_calls++;
        r->boot_watch_end++;
        r->note_present = 0;
        r->phase = RADIO_PH_IDLE;
        r->boot = 0u;
    }
}

unsigned px_radio_boot_start(uint32_t boot)
{
    PxRadio *r = &px.radio;
    uint32_t magic, nb;
    if (r->phase != RADIO_PH_IDLE) {
        r->ncr_set = 1u;
        return 1u;
    }
    r->ncr_set = 0u;
    if (!r->note_present) {
        return 0u;
    }
    magic = (uint32_t)r->note[0] | ((uint32_t)r->note[1] << 8) | ((uint32_t)r->note[2] << 16) | ((uint32_t)r->note[3] << 24);
    nb = (uint32_t)r->note[4] | ((uint32_t)r->note[5] << 8) | ((uint32_t)r->note[6] << 16) | ((uint32_t)r->note[7] << 24);
    if (magic != RADIO_NOTE_MAGIC || nb >= boot) {
        r->note_present = 0; /* a bad note, or one of this boot: deleted, the radio untouched */
        r->note_deletes++;
        return 0u;
    }
    r->phase = RADIO_PH_BOOT_ON;
    r->boot = 1u;
    r->stage = 0u;
    r->end = RADIO_END_REBOOT;
    r->boot_line = 1u;
    r->t_watch = plat_now_ms();
    r->phase_ms = 0u;
    r->last_tick_ms = r->t_watch;
    r->ncr_set = 1u;
    return 1u;
}

void px_radio_link_restart(void)
{
    px.radio.ncr_set = (px.radio.phase != RADIO_PH_IDLE) ? 1u : 0u; /* McpPlat_RadioBoot: held */
}

void plat_radio_tick(void)
{
    PxRadio *r = &px.radio;
    uint32_t now;
    uint32_t dt;
    plat_mem_nolock("plat_radio_tick");
    r->tick_calls++;
    if (r->phase == RADIO_PH_IDLE || r->hold_verdict) {
        return;
    }
    now = plat_now_ms();
    dt = now - r->last_tick_ms;
    r->last_tick_ms = now;
    if (r->phase == RADIO_PH_BOOT_ON) {
        radio_boot_step(r, now);
    } else if (r->phase == RADIO_PH_OFF_PENDING) {
        r->passes_since_call++;
        radio_pending(r, now, dt);
    } else if (r->phase == RADIO_PH_OFF) {
        radio_off_phase(r, now);
    } else if (r->phase == RADIO_PH_ON_CONFIRM || r->phase == RADIO_PH_ON_RETRY) {
        radio_confirm_retry(r, now, dt);
    } else {
        radio_assoc_settle(r, now, dt);
    }
}

int plat_radio_state(PlatRadioState *st)
{
    const PxRadio *r = &px.radio;
    uint32_t now;
    plat_mem_nolock("plat_radio_state");
    if (st == NULL) {
        return PLAT_E_INVAL;
    }
    memset(st, 0, sizeof *st);
    st->usable = r->not_usable ? 0u : 1u;
    st->phase = (r->phase == RADIO_PH_IDLE && r->selftest4) ? (uint8_t)RADIO_PH_SELFTEST4 : r->phase;
    st->end = r->end;
    st->done = r->done;
    st->settle = (r->phase == RADIO_PH_ASSOC || r->phase == RADIO_PH_SETTLE) ? 1u : 0u;
    st->boot_line = r->boot_line;
    st->done_detail = r->done_detail;
    st->off_ms = r->off_ms_set ? r->off_ms_last : 0xFFFFFFFFu;
    st->count = r->count;
    now = plat_now_ms();
    if ((r->phase == RADIO_PH_OFF_PENDING || r->phase == RADIO_PH_OFF) && r->deadline_ms > now) {
        st->left_s = (uint32_t)((r->deadline_ms - now + 999u) / 1000u);
    }
    return PLAT_OK;
}

void plat_radio_page_on(void)
{
    plat_mem_nolock("plat_radio_page_on");
    px.radio.page_req = 1u;
}
#endif

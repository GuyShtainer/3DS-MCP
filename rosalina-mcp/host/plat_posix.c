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
    if (loop_of(conn) != NULL) {
        return r;
    }
    socks_init();
    /* A real socket (the fake console): plat_net_send blocks until all is sent, so it is writable while it is open. */
    return (conn >= 0 && conn < PX_CONNS && g_socks[conn] != PX_NOSOCK) ? r : 0;
}

int plat_net_send(int conn, const void *buf, size_t len, size_t *sent)
{
    plat_mem_nolock("plat_net_send");
    Loop *l = loop_of(conn);
    if (buf == NULL || sent == NULL) {
        return PLAT_E_INVAL;
    }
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
    *bytes = px.free_bytes[region];
    return PLAT_OK;
}

void *plat_arena_take(size_t bytes)
{
    void *p;
    px.arena_takes++;
    if (px.arena_fail > 0) {
        px.arena_fail--;
        return NULL;
    }
    p = malloc(bytes);
    if (p != NULL) {
        px.arena_live++;
        px.arena_last = bytes;
    }
    return p;
}

void plat_arena_give(void *p)
{
    plat_mem_nolock("plat_arena_give");
    if (p != NULL) {
        free(p);
        px.arena_live--;
    }
}

uint32_t plat_now_ms(void)
{
    struct timespec ts;
    if (px.manual_time) {
        return px.now_ms;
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
    *out = px.arm_result;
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
    *out = px.arm_result;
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

int plat_stop_link(void)
{
    plat_mem_nolock("plat_stop_link");
    px.stop_calls++;
    px.order_stop = ++px.order_clock;
    return px.stop_fail ? PLAT_E_IO : PLAT_OK;
}

int plat_reboot(void)
{
    plat_mem_nolock("plat_reboot");
    px.reboot_calls++;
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

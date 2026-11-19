/* SPDX-License-Identifier: GPL-3.0-or-later
 * The stream core under ThreadSanitizer (M8b review S6, B1): mcp_enc and mcp_net as two pthreads. mcp_enc loops
 * stream_want_frame + stream_encode. The main thread is mcp_net: it pumps the stream session, sends random STREAM_START,
 * STREAM_SET and STREAM_STOP from the Mac's side, drops the session at random (cmd_session_gone), and parses everything the
 * console sends. A third thread is the menu / mcp_enc's own stop (stream_stop, stream_stop_why TOO_BIG). The main thread
 * acts about every 0.4 s (so a stream outlives an encode), caps what the peer takes per pass (frames go out in pieces),
 * and toggles QUIET under the lock. Real time (the pacing needs it); about 10 s. The arena hooks are thread-safe, as the glue's must be, and
 * the run ends with the arena taken and given back the same number of times. PC only: make -C rosalina-mcp/host tsan CC=clang
 */
#include <pthread.h>
#include <sched.h>
#include <stdatomic.h>
#include <stdio.h>
#include <string.h>
#include <time.h>

#include "testmac.h"
#include "../src/core/cmd_stream.h"

#define RUN_MS 10000u

static int g_failed;
static unsigned long g_checks;

static void expect(int cond, const char *what)
{
    g_checks++;
    if (!cond) {
        printf("FAIL %s\n", what);
        g_failed++;
    }
}

static Session g_s;
static MacSide g_m;
static CmdCtx g_c;
static StreamCtx g_st;
static uint8_t g_arena[STREAM_OUT_BYTES];
static atomic_int g_used;
static atomic_uint g_takes;
static atomic_uint g_gives;
static atomic_int g_quit;
static atomic_uint g_encoded;
static atomic_uint g_sending_seen; /* passes of mcp_net that ended with a frame half on the wire (B1's window) */

static uint8_t *arena_take(size_t n)
{
    int zero = 0;
    if (n != STREAM_OUT_BYTES || !atomic_compare_exchange_strong(&g_used, &zero, 1)) {
        return NULL;
    }
    atomic_fetch_add(&g_takes, 1u);
    return g_arena;
}

static void arena_give(uint8_t *p)
{
    if (p == g_arena) {
        atomic_fetch_add(&g_gives, 1u);
        atomic_store(&g_used, 0);
    }
}

static void poke_screen(unsigned k)
{
    /* mcp_enc only (the same thread that captures): change one line so the next CRC differs and a real frame follows */
    const PlatFbRegs *r = &px.regs[0];
    uint32_t addr = ((r->sel & 1u) != 0u) ? r->addr2 : r->addr1;
    memset(px.vram + (addr - SHOT_VRAM_PA) + (size_t)(k % 400u) * r->stride, (int)(0x21u + k * 5u), r->stride);
}

static void *menu_main(void *arg)
{
    uint32_t x = 0x9E3779B9u;
    (void)arg;
    while (!atomic_load(&g_quit)) {
        struct timespec ts;
        unsigned ms;
        x ^= x << 13;
        x ^= x >> 17;
        x ^= x << 5;
        ms = 300u + (x % 700u);
        ts.tv_sec = 0;
        ts.tv_nsec = (long)ms * 1000000L;
        (void)nanosleep(&ts, NULL);
        if ((x >> 12) % 3u == 0u) {
            stream_stop_why(&g_c, MCP_E_TOO_BIG, 0u);
        } else if ((x >> 12) % 3u == 1u) {
            stream_stop(&g_c);
        }
    }
    return NULL;
}

static void *enc_main(void *arg)
{
    unsigned n = 0;
    (void)arg;
    while (!atomic_load(&g_quit)) {
        if (stream_want_frame(&g_c, plat_now_ms())) {
            poke_screen(n++);
            (void)stream_encode(&g_c);
            atomic_fetch_add(&g_encoded, 1u);
        } else {
            sched_yield();
        }
    }
    (void)stream_encode(&g_c); /* an aborted encode still owes its give-back (a no-op when nothing is encoding) */
    return NULL;
}

static uint32_t g_rng = 0x2545F491u;

static unsigned rnd(unsigned n)
{
    g_rng ^= g_rng << 13;
    g_rng ^= g_rng >> 17;
    g_rng ^= g_rng << 5;
    return g_rng % n;
}

/* partial frames kept across passes (absorb) */
static uint8_t g_carry[1u << 20];
static size_t g_carry_n;

static int reopen(void)
{
    int step = 0;
    g_carry_n = 0;
    session_wipe(&g_s);
    px_loop_close(g_s.conn);
    px_loop_reset(PX_LOOP_BASE);
    mac_init(&g_m);
    memset(&g_s, 0, sizeof g_s);
    px.peer_addr[PX_CONNS] = 0x0A00002Au;
    if (session_open(&g_s, PX_LOOP_BASE, &g_c) != 0) {
        return -1;
    }
    return loop_open(&g_s, &g_m, MCP_ROLE_STREAM, &step);
}

/* A frame may arrive in pieces across passes: parse the whole frames, keep the tail for the next pass. */
static void absorb(void)
{
    size_t pos = 0;
    if (px_loop_pending(g_s.conn) > 0u && g_carry_n < sizeof g_carry) {
        g_carry_n += px_loop_take(g_s.conn, g_carry + g_carry_n, sizeof g_carry - g_carry_n);
    }
    while (pos < g_carry_n) {
        ProtoHeader h;
        const uint8_t *pl = NULL;
        size_t used = 0;
        int rc = proto_decode(g_carry + pos, g_carry_n - pos, PROTO_DIR_CONSOLE, g_m.keyed ? g_m.key : NULL, &g_m.rx, &h, &pl,
                              &used);
        if (rc == PROTO_NEED_MORE) {
            break;
        }
        expect(rc == PROTO_OK, "everything the console sent is whole, tagged frames in sequence");
        if (rc != PROTO_OK) {
            g_carry_n = pos = 0;
            return;
        }
        pos += used;
    }
    if (pos > 0u) {
        memmove(g_carry, g_carry + pos, g_carry_n - pos);
        g_carry_n -= pos;
    }
}

int main(void)
{
    pthread_t th;
    pthread_t th_menu;
    uint32_t next_act = 0;
    uint32_t t_end;
    unsigned it = 0;
    unsigned drops = 0;
    unsigned waits;
    px_fake_reset();
    px.have_key = 1;
    tm_key(px.key);
    cmd_init(&g_c, 3u, 17u, 1024u * 1024u, plat_now_ms());
    g_c.allow_no_journal = 1;
    stream_init(&g_st, arena_take, arena_give, NULL);
    g_c.stream = &g_st;
    {
        unsigned s;
        for (s = 0; s < 3u; s++) {
            (void)px_fake_paint(s);
        }
    }
    expect(reopen() == 0, "stream session opens");
    expect(pthread_create(&th, NULL, enc_main, NULL) == 0, "mcp_enc thread");
    expect(pthread_create(&th_menu, NULL, menu_main, NULL) == 0, "menu thread");
    t_end = plat_now_ms() + RUN_MS;
    next_act = plat_now_ms();
    while ((int32_t)(plat_now_ms() - t_end) < 0) {
        uint8_t req[4];
        int rc;
        unsigned k = rnd(12u);
        int sending;
        it++;
        req[0] = (uint8_t)(1u + rnd(3u));
        req[1] = (uint8_t)rnd(4u);
        req[2] = (uint8_t)(1u + rnd(2u));
        req[3] = 60u;
        if ((int32_t)(plat_now_ms() - next_act) >= 0) {
            next_act = plat_now_ms() + 250u + rnd(300u);
            plat_lock();
            g_c.link.quiet_on = (k == 11u) ? 1 : 0; /* QUIET for one action interval, now and then */
            plat_unlock();
            if (k < 5u) {
                (void)mac_feed(&g_m, g_s.conn, CMD_T_STREAM_START, 0, req, 4u);
            } else if (k < 7u) {
                (void)mac_feed(&g_m, g_s.conn, CMD_T_STREAM_SET, 0, req, 4u);
            } else if (k == 7u) {
                (void)mac_feed(&g_m, g_s.conn, CMD_T_STREAM_STOP, 0, NULL, 0u);
            } else if (k == 8u && rnd(3u) == 0u) {
                drops++;
                if (reopen() != 0) {
                    expect(0, "reopen");
                    break;
                }
            } else if (k == 9u) {
                stream_stop(&g_c);
            } else if (k == 10u && rnd(3u) == 0u) {
                stream_mem_poll(&g_c, 0u); /* a low-memory stop with its record */
            }
        }
        if (session_pump(&g_s) != 0) {
            if (reopen() != 0) {
                expect(0, "reopen after close");
                break;
            }
        }
        px.net_room_on = 1; /* only around stream_pump: a reply's send_all must not wait for room nobody refills */
        px.net_room_conn = g_s.conn;
        px.net_room = 400u + rnd(3000u);
        rc = stream_pump(&g_c, &g_s);
        px.net_room_on = 0;
        if (rc != 0) {
            if (reopen() != 0) {
                expect(0, "reopen after pump close");
                break;
            }
        }
        plat_lock();
        sending = (g_st.state == STREAM_SENDING);
        plat_unlock();
        if (sending) {
            atomic_fetch_add(&g_sending_seen, 1u);
        }
        absorb();
        sched_yield();
    }
    atomic_store(&g_quit, 1);
    (void)pthread_join(th, NULL);
    (void)pthread_join(th_menu, NULL);
    stream_stop(&g_c);
    for (waits = 0; waits < 1000u && !stream_quiesced(&g_c); waits++) {
        (void)stream_pump(&g_c, &g_s);
    }
    expect(stream_quiesced(&g_c), "quiesced after the stop");
    expect(atomic_load(&g_used) == 0, "the arena is back");
    expect(atomic_load(&g_takes) == atomic_load(&g_gives), "the arena was given back as often as it was taken");
    expect(atomic_load(&g_takes) > 3u && atomic_load(&g_encoded) > 10u, "the run did work");
    expect(g_st.n_real > 50u, "more than 50 real frames went out (the send path is covered)");
    expect(atomic_load(&g_sending_seen) > 0u, "a pass ended with a frame half sent");
    printf("tsan_stream: %u rounds, %u drops, %u takes, %u gives, %u encodes, %u real, %u half-sent passes\n", it, drops,
           atomic_load(&g_takes), atomic_load(&g_gives), atomic_load(&g_encoded), (unsigned)g_st.n_real,
           atomic_load(&g_sending_seen));
    if (g_failed != 0) {
        printf("tsan_stream: %d FAILED of %lu checks\n", g_failed, g_checks);
        return 1;
    }
    printf("tsan_stream: %lu checks ok\n", g_checks);
    return 0;
}

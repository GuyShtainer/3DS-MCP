/* SPDX-License-Identifier: GPL-3.0-or-later
 * Test helpers: the Mac's side of the link, written against PROTOCOL.md sections 2 and 3 with the core's codec and HMAC
 * (the byte vectors in tests/link/vectors cross-check them from outside), plus the hand-vector loader.
 * Header only; every function is static inline so a test that does not use one does not warn.
 */
#ifndef MCP_HOST_TESTMAC_H
#define MCP_HOST_TESTMAC_H

#include <stdio.h>
#include <string.h>

#include "../src/core/cmd.h"
#include "../src/core/hmac.h"
#include "../src/core/proto.h"
#include "../src/core/session.h"
#include "plat_posix.h"

#define VEC_DIR "../../tests/link/vectors/"

/* The fixed values of the vector files: K = 00..1f, Nc = a0..af, Nm = b0..bf. */
static const uint8_t TM_NC[16] = { 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, 0xA6, 0xA7, 0xA8, 0xA9, 0xAA, 0xAB, 0xAC, 0xAD, 0xAE, 0xAF };
static const uint8_t TM_NM[16] = { 0xB0, 0xB1, 0xB2, 0xB3, 0xB4, 0xB5, 0xB6, 0xB7, 0xB8, 0xB9, 0xBA, 0xBB, 0xBC, 0xBD, 0xBE, 0xBF };

typedef struct {
    ProtoSeq tx; /* frames the Mac sends */
    ProtoSeq rx; /* frames the console sent, as parsed so far */
    uint8_t key[PROTO_KEY_LEN]; /* session key once keyed */
    int keyed;
} MacSide;

typedef struct {
    ProtoHeader h;
    const uint8_t *p;
} RFrame;

static inline void tm_key(uint8_t k[32])
{
    unsigned i;
    for (i = 0; i < 32u; i++) {
        k[i] = (uint8_t)i;
    }
}

static inline void mac_init(MacSide *m)
{
    memset(m, 0, sizeof *m);
    proto_seq_init(&m->tx);
    proto_seq_init(&m->rx);
}

/* Read a vector file: '#' lines and white space dropped, the rest is hex. Returns the byte count, 0 on any error. */
static inline size_t load_vec(const char *name, uint8_t *buf, size_t cap)
{
    char path[256];
    char line[512];
    size_t n = 0;
    FILE *f;
    if (snprintf(path, sizeof path, "%s%s", VEC_DIR, name) >= (int)sizeof path) {
        return 0;
    }
    f = fopen(path, "r");
    if (f == NULL) {
        return 0;
    }
    while (fgets(line, sizeof line, f) != NULL) {
        size_t i;
        int hi = -1;
        if (line[0] == '#') {
            continue;
        }
        for (i = 0; line[i] != '\0'; i++) {
            char c = line[i];
            int v;
            if (c == '\n' || c == '\r' || c == ' ') {
                continue;
            }
            v = (c >= '0' && c <= '9') ? c - '0' : ((c >= 'a' && c <= 'f') ? c - 'a' + 10 : -1);
            if (v < 0) {
                (void)fclose(f);
                return 0;
            }
            if (hi < 0) {
                hi = v;
            } else {
                if (n >= cap) {
                    (void)fclose(f);
                    return 0;
                }
                buf[n++] = (uint8_t)(hi * 16 + v);
                hi = -1;
            }
        }
        if (hi >= 0) {
            (void)fclose(f);
            return 0;
        }
    }
    (void)fclose(f);
    return n;
}

static inline size_t mac_encode(MacSide *m, uint8_t *out, size_t cap, uint8_t type, uint16_t flags, const uint8_t *p,
                                size_t n)
{
    ProtoHeader h;
    size_t w = 0;
    h.type = type;
    h.seq = 0;
    h.len = (uint32_t)n;
    h.flags = flags;
    if (proto_encode(out, cap, &w, PROTO_DIR_MAC, m->keyed ? m->key : NULL, &m->tx, &h, p) != PROTO_OK) {
        return 0;
    }
    return w;
}

/* Encode one frame and hand it to the loopback connection conn. 0 or -1. */
static inline int mac_feed(MacSide *m, int conn, uint8_t type, uint16_t flags, const uint8_t *p, size_t n)
{
    uint8_t buf[PROTO_MAX_FRAME];
    size_t w = mac_encode(m, buf, sizeof buf, type, flags, p, n);
    if (w == 0u) {
        return -1;
    }
    px_loop_feed(conn, buf, w);
    return 0;
}

/* Parse every whole frame in buf[0..n) as the console's (checks tag when keyed, and the sequence). Returns the count, or
 * -1 on a bad frame or a partial tail. */
static inline int mac_parse(MacSide *m, const uint8_t *buf, size_t n, RFrame *out, size_t max)
{
    size_t pos = 0;
    int cnt = 0;
    while (pos < n) {
        size_t used = 0;
        int rc;
        if ((size_t)cnt >= max) {
            return -1;
        }
        rc = proto_decode(buf + pos, n - pos, PROTO_DIR_CONSOLE, m->keyed ? m->key : NULL, &m->rx, &out[cnt].h,
                          &out[cnt].p, &used);
        if (rc != PROTO_OK) {
            return -1;
        }
        pos += used;
        cnt++;
    }
    return cnt;
}

/* Pump the session until it has nothing more to do (a few rounds), then take everything it sent. */
static inline size_t pump_drain(Session *s, int *closed, uint8_t *buf, size_t cap)
{
    int i;
    size_t total = 0;
    for (i = 0; i < 4; i++) {
        if (session_pump(s) != 0) {
            *closed = 1;
            break;
        }
    }
    while (px_loop_pending(s->conn) > 0u && total < cap) {
        total += px_loop_take(s->conn, buf + total, cap - total);
    }
    return total;
}

/* HELLO and AUTH with key K from the Mac's side. 0, or -1 with the step that failed in *step. */
static inline int loop_open(Session *s, MacSide *m, unsigned role, int *step)
{
    static uint8_t buf[4096];
    RFrame f[4];
    uint8_t hello = (uint8_t)PROTO_VERSION;
    uint8_t auth[49];
    uint8_t want[32];
    uint8_t k[32];
    uint8_t mac[32];
    int closed = 0;
    size_t n;
    HmacCtx c;
    *step = 1;
    if (mac_feed(m, s->conn, PT_HELLO, 0, &hello, 1) != 0) {
        return -1;
    }
    n = pump_drain(s, &closed, buf, sizeof buf);
    if (closed || mac_parse(m, buf, n, f, 4) != 1 || f[0].h.type != PT_HELLO_R || f[0].h.len != 31u) {
        return -1;
    }
    *step = 2;
    tm_key(k);
    auth[0] = (uint8_t)role;
    memcpy(auth + 1, TM_NM, 16u);
    (void)hmac_init(&c, k, 32u);
    (void)hmac_update(&c, (const uint8_t *)"M3-auth-v1", 10u);
    (void)hmac_update(&c, f[0].p + 15, 16u); /* Nc as the console sent it */
    (void)hmac_update(&c, TM_NM, 16u);
    (void)hmac_update(&c, auth, 1u);
    (void)hmac_final(&c, mac);
    memcpy(auth + 17, mac, 32u);
    if (mac_feed(m, s->conn, PT_AUTH, 0, auth, sizeof auth) != 0) {
        return -1;
    }
    n = pump_drain(s, &closed, buf, sizeof buf);
    if (closed || mac_parse(m, buf, n, f, 4) != 1 || f[0].h.type != PT_AUTH_R || f[0].h.len != 32u) {
        return -1;
    }
    (void)hmac_init(&c, k, 32u);
    (void)hmac_update(&c, (const uint8_t *)"M3-ok-v1", 8u);
    (void)hmac_update(&c, TM_NM, 16u);
    (void)hmac_update(&c, s->nc, 16u);
    (void)hmac_final(&c, want);
    if (hmac_ct_equal(want, f[0].p, 32u) == 0) {
        return -1;
    }
    (void)hmac_init(&c, k, 32u);
    (void)hmac_update(&c, (const uint8_t *)"M3-sess-v1", 10u);
    (void)hmac_update(&c, s->nc, 16u);
    (void)hmac_update(&c, TM_NM, 16u);
    (void)hmac_final(&c, m->key);
    m->keyed = 1;
    *step = 0;
    return 0;
}

/* Reset the world and open an authenticated loopback session (conn PX_LOOP_BASE). */
static inline int loop_world(Session *s, CmdCtx *c, MacSide *m, unsigned role)
{
    int step = 0;
    px_fake_reset();
    px.manual_time = 1;
    px.have_key = 1;
    tm_key(px.key);
    cmd_init(c, 3u, 17u, 1024u * 1024u, px.now_ms);
#ifdef MCP_HOST_TEST
    c->allow_no_journal = 1; /* S7: these tests run S commands without a journal */
    c->mem_hold_ms = 0u;     /* the hold before the first memory read has its own test (test_session) */
#endif
    session_init(s, PX_LOOP_BASE, c);
    mac_init(m);
    return loop_open(s, m, role, &step);
}

#endif

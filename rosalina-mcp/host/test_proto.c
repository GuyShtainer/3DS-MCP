/* SPDX-License-Identifier: GPL-3.0-or-later
 * The frame of PROTOCOL.md section 2: byte vectors written out by an independent computation (Python hmac), the
 * layout, the sequence rule, the length caps, every refusal, the direction byte (a frame for the console, read
 * as one for the Mac, is refused), and a run of 1,000,000 random frames (MCP_FRAMES to change the count).
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "../src/core/proto.h"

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

static uint64_t g_rng = 0x2545F4914F6CDD1Dull;

static uint32_t rnd(void)
{
    g_rng ^= g_rng << 13;
    g_rng ^= g_rng >> 7;
    g_rng ^= g_rng << 17;
    return (uint32_t)(g_rng >> 16);
}

static size_t unhex(const char *h, uint8_t *out, size_t cap)
{
    size_t n = strlen(h) / 2u;
    if (n > cap) {
        return 0;
    }
    for (size_t i = 0; i < n; i++) {
        unsigned v = 0;
        for (size_t k = 0; k < 2u; k++) {
            char c = h[i * 2u + k];
            v = (v << 4) | (unsigned)((c <= '9') ? (c - '0') : (c - 'a' + 10));
        }
        out[i] = (uint8_t)v;
    }
    return n;
}

static uint8_t g_key[PROTO_KEY_LEN];

static void init_key(void)
{
    for (unsigned i = 0; i < PROTO_KEY_LEN; i++) {
        g_key[i] = (uint8_t)i;
    }
}

/* ---- byte vectors: key 00..1f; tag from Python hmac over dir || header || payload ---- */

static void vectors(void)
{
    static const char *const f1 = "4d33031000000000000000000000000049890894d90c21cf";
    static const char *const f2 = "4d33037e030000000300000034120000010203c1f3ae3255594beb";
    static const char *const f3 = "4d330370070000000300000000000000616263";
    static const char *const f4 = "4d33030100000000010000000000000003";
    uint8_t want[64];
    uint8_t got[64];
    size_t n, w = 0;
    ProtoSeq tx;
    ProtoHeader h;
    const uint8_t *pl;
    ProtoSeq rx;
    size_t used = 0;

    /* F1: Mac PING, seq 0, no payload, tagged */
    proto_seq_init(&tx);
    h.type = PT_PING; h.len = 0; h.flags = 0; h.seq = 99;
    n = unhex(f1, want, sizeof want);
    expect(proto_encode(got, sizeof got, &w, PROTO_DIR_MAC, g_key, &tx, &h, NULL) == PROTO_OK && w == n &&
               memcmp(got, want, n) == 0,
           "vector 1 encode (Mac PING, seq from the counter not the header)");
    proto_seq_init(&rx);
    expect(proto_decode(want, n, PROTO_DIR_MAC, g_key, &rx, &h, &pl, &used) == PROTO_OK && used == n &&
               h.type == PT_PING && h.seq == 0 && h.len == 0 && h.flags == 0 && rx.next == 1,
           "vector 1 decode");
    /* F2: console OK, seq 3, flags 0x1234, payload 01 02 03 */
    tx.next = 3;
    h.type = PT_OK; h.len = 3; h.flags = 0x1234;
    {
        const uint8_t p[3] = {1, 2, 3};
        n = unhex(f2, want, sizeof want);
        expect(proto_encode(got, sizeof got, &w, PROTO_DIR_CONSOLE, g_key, &tx, &h, p) == PROTO_OK && w == n &&
                   memcmp(got, want, n) == 0 && tx.next == 4,
               "vector 2 encode (console OK, flags 0x1234)");
    }
    rx.next = 3;
    expect(proto_decode(want, n, PROTO_DIR_CONSOLE, g_key, &rx, &h, &pl, &used) == PROTO_OK && h.flags == 0x1234 &&
               h.len == 3 && pl[0] == 1 && pl[2] == 3,
           "vector 2 decode");
    rx.next = 3;
    expect(proto_decode(want, n, PROTO_DIR_MAC, g_key, &rx, &h, &pl, &used) == PROTO_E_TAG && rx.next == 3,
           "vector 2 read as a frame from the Mac: refused");
    /* F3: DATA, no tag even with a key */
    tx.next = 7;
    h.type = PT_DATA; h.len = 3; h.flags = 0;
    n = unhex(f3, want, sizeof want);
    expect(proto_encode(got, sizeof got, &w, PROTO_DIR_MAC, g_key, &tx, &h, (const uint8_t *)"abc") == PROTO_OK &&
               w == n && memcmp(got, want, n) == 0,
           "vector 3 encode (DATA has no tag)");
    rx.next = 7;
    expect(proto_decode(want, n, PROTO_DIR_MAC, g_key, &rx, &h, &pl, &used) == PROTO_OK && used == n,
           "vector 3 decode");
    /* F4: HELLO before auth: no key, no tag */
    proto_seq_init(&tx);
    h.type = PT_HELLO; h.len = 1; h.flags = 0;
    n = unhex(f4, want, sizeof want);
    expect(proto_encode(got, sizeof got, &w, PROTO_DIR_MAC, NULL, &tx, &h, (const uint8_t *)"\x03") == PROTO_OK &&
               w == n && memcmp(got, want, n) == 0,
           "vector 4 encode (HELLO, no key)");
    proto_seq_init(&rx);
    expect(proto_decode(want, n, PROTO_DIR_MAC, NULL, &rx, &h, &pl, &used) == PROTO_OK && pl[0] == 3,
           "vector 4 decode");
    proto_seq_init(&rx);
    expect(proto_decode(want, n, PROTO_DIR_MAC, g_key, &rx, &h, &pl, &used) == PROTO_NEED_MORE &&
               used == n + PROTO_TAG_LEN,
           "an untagged HELLO read in an authenticated session waits for a tag it will not get");
}

static void caps_and_fields(void)
{
    static uint8_t buf[PROTO_MAX_FRAME + 64u];
    static uint8_t big[PROTO_MAX_LEN_BULK + 1u];
    ProtoSeq tx, rx;
    ProtoHeader h;
    const uint8_t *pl;
    size_t w = 0, used = 0;
    uint8_t hdr[PROTO_HEADER_LEN];

    memset(big, 0x5a, sizeof big);
    proto_seq_init(&tx);
    h.flags = 0; h.seq = 0;
    h.type = PT_PING;
    h.len = 4096;
    expect(proto_encode(buf, sizeof buf, &w, PROTO_DIR_MAC, g_key, &tx, &h, big) == PROTO_OK && w == 16u + 4096u + 8u,
           "command payload of 4,096 fits");
    h.len = 4097;
    expect(proto_encode(buf, sizeof buf, &w, PROTO_DIR_MAC, g_key, &tx, &h, big) == PROTO_E_LEN && tx.next == 1,
           "command payload of 4,097 refused, counter unchanged");
    h.type = 0x55; /* unknown type: the command cap */
    expect(proto_encode(buf, sizeof buf, &w, PROTO_DIR_MAC, g_key, &tx, &h, big) == PROTO_E_LEN,
           "unknown type gets the 4,096 cap");
    h.type = PT_DATA; h.len = 65536;
    expect(proto_encode(buf, sizeof buf, &w, PROTO_DIR_MAC, g_key, &tx, &h, big) == PROTO_OK && w == 16u + 65536u,
           "DATA of 65,536 fits (no tag)");
    h.len = 65537;
    expect(proto_encode(buf, sizeof buf, &w, PROTO_DIR_MAC, g_key, &tx, &h, big) == PROTO_E_LEN, "DATA of 65,537 refused");
    h.type = PT_FRAME; h.len = 65536;
    expect(proto_encode(buf, sizeof buf, &w, PROTO_DIR_CONSOLE, g_key, &tx, &h, big) == PROTO_OK &&
               w == 16u + 65536u + 8u,
           "FRAME of 65,536 fits and is tagged");
    expect(proto_max_len(PT_FRAME) == 65536u && proto_max_len(PT_DATA) == 65536u && proto_max_len(PT_END) == 4096u,
           "proto_max_len");

    /* a decoded header: each field refused in turn */
    h.type = PT_PING; h.len = 0; h.seq = 0; h.flags = 0;
    expect(proto_header_encode(hdr, &h) == PROTO_OK, "header encode");
    hdr[0] = 'X';
    expect(proto_header_decode(hdr, &h) == PROTO_E_MAGIC, "bad magic byte 0");
    hdr[0] = 'M'; hdr[1] = '4';
    expect(proto_header_decode(hdr, &h) == PROTO_E_MAGIC, "bad magic byte 1");
    hdr[1] = '3'; hdr[2] = 2;
    expect(proto_header_decode(hdr, &h) == PROTO_E_VERSION, "version 2");
    hdr[2] = 4;
    expect(proto_header_decode(hdr, &h) == PROTO_E_VERSION, "version 4");
    hdr[2] = 3; hdr[14] = 1;
    expect(proto_header_decode(hdr, &h) == PROTO_E_RESERVED, "reserved byte 14");
    hdr[14] = 0; hdr[15] = 0x80;
    expect(proto_header_decode(hdr, &h) == PROTO_E_RESERVED, "reserved byte 15");
    hdr[15] = 0; hdr[8] = 0x01; hdr[9] = 0x10; /* len = 0x1001 = 4,097 */
    expect(proto_header_decode(hdr, &h) == PROTO_E_LEN, "len over the cap");
    hdr[8] = 0; hdr[9] = 0; hdr[10] = 0; hdr[11] = 0x80; /* len = 0x80000000 */
    expect(proto_header_decode(hdr, &h) == PROTO_E_LEN, "len 2^31");
    hdr[11] = 0;
    expect(proto_header_decode(hdr, &h) == PROTO_OK, "restored header decodes");
    expect(proto_header_decode(NULL, &h) == PROTO_E_ARG && proto_header_encode(NULL, &h) == PROTO_E_ARG, "NULL header args");

    /* the encoder never needs more than the exact size */
    proto_seq_init(&tx);
    h.type = PT_STATUS; h.len = 10;
    expect(proto_encode(buf, 33, &w, PROTO_DIR_MAC, g_key, &tx, &h, big) == PROTO_E_SPACE && tx.next == 0,
           "buffer one byte short: refused, counter unchanged");
    expect(proto_encode(buf, 34, &w, PROTO_DIR_MAC, g_key, &tx, &h, big) == PROTO_OK && w == 34u, "exact buffer");
    proto_seq_init(&rx);
    for (size_t cut = 0; cut < w; cut++) {
        int rc = proto_decode(buf, cut, PROTO_DIR_MAC, g_key, &rx, &h, &pl, &used);
        expect(rc == PROTO_NEED_MORE && used == (cut < 16u ? 16u : w) && rx.next == 0, "every prefix needs more");
    }
    expect(proto_decode(buf, w + 5u, PROTO_DIR_MAC, g_key, &rx, &h, &pl, &used) == PROTO_OK && used == w,
           "trailing bytes of the next frame are left alone");
    expect(proto_encode(buf, sizeof buf, &w, 0x41, g_key, &tx, &h, big) == PROTO_E_ARG, "encode with a bad dir byte");
    expect(proto_decode(buf, 34, 0x41, g_key, &rx, &h, &pl, &used) == PROTO_E_ARG, "decode with a bad dir byte");
    h.len = 1;
    expect(proto_encode(buf, sizeof buf, &w, PROTO_DIR_MAC, g_key, &tx, &h, NULL) == PROTO_E_ARG,
           "payload missing for len 1");
}

static void sequence_rule(void)
{
    uint8_t a[64], b[64], c[64];
    size_t wa = 0, wb = 0, wc = 0, used = 0;
    ProtoSeq tx, rx;
    ProtoHeader h;
    const uint8_t *pl;

    proto_seq_init(&tx);
    h.type = PT_PING; h.len = 0; h.flags = 0; h.seq = 0;
    expect(proto_encode(a, sizeof a, &wa, PROTO_DIR_MAC, g_key, &tx, &h, NULL) == PROTO_OK &&
               proto_encode(b, sizeof b, &wb, PROTO_DIR_MAC, g_key, &tx, &h, NULL) == PROTO_OK &&
               proto_encode(c, sizeof c, &wc, PROTO_DIR_MAC, g_key, &tx, &h, NULL) == PROTO_OK && tx.next == 3,
           "three frames, numbers 0 1 2");
    proto_seq_init(&rx);
    expect(proto_decode(b, wb, PROTO_DIR_MAC, g_key, &rx, &h, &pl, &used) == PROTO_E_SEQ && rx.next == 0,
           "a gap (frame 1 first) is refused");
    expect(proto_decode(a, wa, PROTO_DIR_MAC, g_key, &rx, &h, &pl, &used) == PROTO_OK && rx.next == 1, "frame 0");
    expect(proto_decode(a, wa, PROTO_DIR_MAC, g_key, &rx, &h, &pl, &used) == PROTO_E_SEQ && rx.next == 1,
           "frame 0 replayed is refused");
    expect(proto_decode(c, wc, PROTO_DIR_MAC, g_key, &rx, &h, &pl, &used) == PROTO_E_SEQ, "frame 2 before 1 refused");
    expect(proto_decode(b, wb, PROTO_DIR_MAC, g_key, &rx, &h, &pl, &used) == PROTO_OK &&
               proto_decode(c, wc, PROTO_DIR_MAC, g_key, &rx, &h, &pl, &used) == PROTO_OK && rx.next == 3,
           "1 then 2");
    /* the 32-bit counter is used up, not wrapped */
    tx.next = 0xFFFFFFFFu;
    expect(proto_encode(a, sizeof a, &wa, PROTO_DIR_MAC, g_key, &tx, &h, NULL) == PROTO_OK && tx.next == 0x100000000ull,
           "the last number 0xFFFFFFFF is sent");
    expect(proto_encode(b, sizeof b, &wb, PROTO_DIR_MAC, g_key, &tx, &h, NULL) == PROTO_E_SEQ, "then none");
    rx.next = 0xFFFFFFFFu;
    expect(proto_decode(a, wa, PROTO_DIR_MAC, g_key, &rx, &h, &pl, &used) == PROTO_OK, "the last number is accepted");
    expect(proto_decode(a, wa, PROTO_DIR_MAC, g_key, &rx, &h, &pl, &used) == PROTO_E_SEQ, "and nothing after it");
    expect(proto_seq_take(NULL, 0) == PROTO_E_ARG, "seq NULL");
    /* the sequence of an untagged DATA frame counts too */
    proto_seq_init(&tx);
    h.type = PT_DATA; h.len = 1;
    expect(proto_encode(a, sizeof a, &wa, PROTO_DIR_MAC, g_key, &tx, &h, (const uint8_t *)"x") == PROTO_OK, "DATA seq 0");
    proto_seq_init(&rx);
    rx.next = 1;
    expect(proto_decode(a, wa, PROTO_DIR_MAC, g_key, &rx, &h, &pl, &used) == PROTO_E_SEQ, "DATA out of sequence refused");
}

static void tag_rules(void)
{
    uint8_t f[80];
    uint8_t other[PROTO_KEY_LEN];
    size_t w = 0, used = 0;
    ProtoSeq tx, rx;
    ProtoHeader h;
    const uint8_t *pl;
    const uint8_t p[8] = {9, 8, 7, 6, 5, 4, 3, 2};

    proto_seq_init(&tx);
    h.type = PT_END; h.len = 8; h.flags = 1; h.seq = 0;
    expect(proto_encode(f, sizeof f, &w, PROTO_DIR_CONSOLE, g_key, &tx, &h, p) == PROTO_OK && w == 32u, "END frame");
    for (size_t i = 0; i < w; i++) { /* a single flipped bit anywhere is refused */
        for (unsigned bit = 0; bit < 8u; bit += 7u) {
            int rc;
            ProtoHeader fd;
            f[i] ^= (uint8_t)(1u << bit);
            proto_seq_init(&rx);
            rc = proto_decode(f, w, PROTO_DIR_CONSOLE, g_key, &rx, &fd, &pl, &used);
            /* the one flip that passes: the type byte END (0x71) -> DATA (0x70). DATA carries no tag by design
             * (PROTOCOL 2), so the frame is read as an untagged DATA frame of the same payload. The command layer
             * must refuse a DATA frame outside a transfer; reported to the main loop. */
            if (rc == PROTO_OK) {
                expect(i == 3u && fd.type == PT_DATA && used == 24u, "only END->DATA is accepted after a flip");
            } else {
                expect(rx.next == 0, "a flipped bit is refused and the counter stays");
            }
            f[i] ^= (uint8_t)(1u << bit);
        }
    }
    memcpy(other, g_key, sizeof other);
    other[31] ^= 1u;
    proto_seq_init(&rx);
    expect(proto_decode(f, w, PROTO_DIR_CONSOLE, other, &rx, &h, &pl, &used) == PROTO_E_TAG, "another key");
    proto_seq_init(&rx);
    expect(proto_decode(f, w, PROTO_DIR_MAC, g_key, &rx, &h, &pl, &used) == PROTO_E_TAG,
           "console frame read as a Mac frame");
    proto_seq_init(&tx);
    expect(proto_encode(f, sizeof f, &w, PROTO_DIR_MAC, g_key, &tx, &h, p) == PROTO_OK, "same frame from the Mac");
    proto_seq_init(&rx);
    expect(proto_decode(f, w, PROTO_DIR_CONSOLE, g_key, &rx, &h, &pl, &used) == PROTO_E_TAG,
           "Mac frame read as a console frame (played back to its sender)");
    proto_seq_init(&rx);
    expect(proto_decode(f, w, PROTO_DIR_MAC, g_key, &rx, &h, &pl, &used) == PROTO_OK, "Mac frame read as a Mac frame");
    {
        uint8_t t1[PROTO_TAG_LEN];
        uint8_t t2[PROTO_TAG_LEN];
        expect(proto_tag(g_key, PROTO_DIR_MAC, f, p, 8, t1) == PROTO_OK && proto_tag(g_key, PROTO_DIR_CONSOLE, f, p, 8, t2) == PROTO_OK &&
                   memcmp(t1, t2, sizeof t1) != 0,
               "the direction byte changes the tag");
        expect(proto_tag(NULL, PROTO_DIR_MAC, f, p, 8, t1) == PROTO_E_ARG && proto_tag(g_key, 0, f, p, 8, t1) == PROTO_E_ARG &&
                   proto_tag(g_key, PROTO_DIR_MAC, f, NULL, 1, t1) == PROTO_E_ARG,
               "tag bad arguments");
    }
    expect(proto_has_tag(PT_DATA, 1) == 0 && proto_has_tag(PT_PING, 1) == 1 && proto_has_tag(PT_PING, 0) == 0 &&
               proto_has_tag(PT_AUTH, 0) == 0 && proto_frame_size(&h, 1) == 32u && proto_frame_size(&h, 0) == 24u &&
               proto_frame_size(NULL, 1) == 0u,
           "who has a tag");
}

/* ---- a million random frames ---- */

static size_t pick_len(uint8_t type)
{
    uint32_t r = rnd() % 4096u;
    size_t cap = proto_max_len(type);
    size_t n = (r < 4000u) ? (size_t)(rnd() % 49u) : (r < 4090u) ? (size_t)(rnd() % 1025u) : (size_t)(rnd() % (cap + 1u));
    return n > cap ? cap : n;
}

static void random_frames(unsigned long count)
{
    static uint8_t payload[PROTO_MAX_LEN_BULK];
    static uint8_t frame[PROTO_MAX_FRAME];
    static uint8_t copy[PROTO_MAX_FRAME];
    static const uint8_t k_types[] = {PT_HELLO, PT_AUTH, PT_PING, PT_STATUS, PT_FRAME, PT_DATA, PT_END, PT_OK, PT_ERR, 0x20, 0x33, 0xEE};
    unsigned long tagged = 0, untagged = 0, garbage_ok = 0;
    clock_t t0 = clock();

    for (unsigned long it = 0; it < count; it++) {
        uint8_t key[PROTO_KEY_LEN];
        ProtoHeader h, d;
        ProtoSeq tx, rx;
        const uint8_t *pl;
        size_t w = 0, used = 0;
        int authed = (rnd() % 8u) != 0u;
        uint8_t dir = (rnd() & 1u) ? PROTO_DIR_MAC : PROTO_DIR_CONSOLE;
        uint8_t other_dir = (dir == PROTO_DIR_MAC) ? PROTO_DIR_CONSOLE : PROTO_DIR_MAC;
        int has_tag;
        size_t len;

        for (unsigned i = 0; i < PROTO_KEY_LEN; i++) {
            key[i] = (uint8_t)rnd();
        }
        h.type = k_types[rnd() % sizeof k_types];
        h.flags = (uint16_t)rnd();
        h.seq = 0;
        len = pick_len(h.type);
        h.len = (uint32_t)len;
        for (size_t i = 0; i < len; i++) {
            payload[i] = (uint8_t)rnd();
        }
        tx.next = (rnd() & 1u) ? (uint64_t)rnd() : (uint64_t)(0xFFFFFFFFu - (rnd() % 3u));
        rx.next = tx.next;
        has_tag = proto_has_tag(h.type, authed);

        if (proto_encode(frame, sizeof frame, &w, dir, authed ? key : NULL, &tx, &h, payload) != PROTO_OK ||
            w != proto_frame_size(&h, authed)) {
            printf("FAIL frame %lu: encode\n", it);
            g_failed++;
            return;
        }
        if (proto_decode(frame, w, dir, authed ? key : NULL, &rx, &d, &pl, &used) != PROTO_OK || used != w ||
            d.type != h.type || d.flags != h.flags || d.len != h.len ||
            (len > 0u && memcmp(pl, payload, len) != 0) || rx.next != tx.next) {
            printf("FAIL frame %lu: decode of what was encoded\n", it);
            g_failed++;
            return;
        }
        if (has_tag) {
            int rc;
            size_t at = rnd() % w;
            tagged++;
            rx.next = tx.next - 1u;
            rc = proto_decode(frame, w, other_dir, key, &rx, &d, &pl, &used);
            if (rc != PROTO_E_TAG || rx.next != tx.next - 1u) {
                printf("FAIL frame %lu: wrong direction accepted\n", it);
                g_failed++;
                return;
            }
            memcpy(copy, frame, w);
            copy[at] ^= (uint8_t)(1u << (rnd() % 8u));
            rc = proto_decode(copy, w, dir, key, &rx, &d, &pl, &used);
            if (rc == PROTO_OK && !(at == 3u && d.type == PT_DATA)) { /* END->DATA: see tag_rules */
                printf("FAIL frame %lu: flipped bit at %lu accepted\n", it, (unsigned long)at);
                g_failed++;
                return;
            }
        } else {
            untagged++;
        }
        /* a header-shaped buffer with random fields: must come back as an error or a plain "need more" */
        {
            uint8_t g[PROTO_HEADER_LEN + 8u];
            int rc;
            for (size_t i = 0; i < sizeof g; i++) {
                g[i] = (uint8_t)rnd();
            }
            g[0] = 'M'; g[1] = '3'; g[2] = 3;
            if ((it & 3u) != 0u) {
                g[10] = 0; g[11] = 0; g[14] = 0; g[15] = 0; /* usually a plausible length and reserved bytes */
            }
            rc = proto_decode(g, sizeof g, dir, authed ? key : NULL, &rx, &d, &pl, &used);
            if (rc == PROTO_OK) {
                garbage_ok++;
            }
            if (rc == PROTO_NEED_MORE && used <= sizeof g) {
                printf("FAIL frame %lu: NEED_MORE for a buffer that is long enough\n", it);
                g_failed++;
                return;
            }
        }
    }
    g_checks += count;
    printf("random frames: %lu done (%lu tagged, %lu untagged), %lu garbage buffers accepted, %.1f s\n", count,
           tagged, untagged, garbage_ok, (double)(clock() - t0) / (double)CLOCKS_PER_SEC);
    if (tagged == 0u || untagged == 0u) {
        printf("FAIL the run did not cover both kinds\n");
        g_failed++;
    }
}

int main(void)
{
    unsigned long frames = 1000000ul;
    const char *e = getenv("MCP_FRAMES");
    if (e != NULL && atol(e) > 0) {
        frames = (unsigned long)atol(e);
    }
    init_key();
    vectors();
    caps_and_fields();
    sequence_rule();
    tag_rules();
    random_frames(frames);
    if (g_failed != 0) {
        printf("FAIL: %d failed of %lu checks\n", g_failed, g_checks);
        return 1;
    }
    printf("OK: %lu checks\n", g_checks);
    return 0;
}

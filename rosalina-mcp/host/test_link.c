/* SPDX-License-Identifier: GPL-3.0-or-later
 * M1b-1 "Sessions": the link-wide rules over the in-memory loopbacks of plat_posix.c. Roles and the fourth connection,
 * pairing by code (three wrong codes, an expired code, replace), QUIET, KEEP_AWAKE, NET_RELEASE, ARM and DISARM as plat
 * calls, and the sleep machine of PLAN 4.5 driven by a small simulation of the glue. Keys, codes and nonces here are
 * throwaway values made by the test.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "testmac.h"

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

#define NS 4
static Session g_s[NS];
static MacSide g_m[NS];
static CmdCtx g_c;
static uint8_t g_out[4096];

static void world(int have_key)
{
    int i;
    px_fake_reset();
    px.manual_time = 1;
    px.have_key = have_key;
    tm_key(px.key);
    cmd_init(&g_c, 3u, 17u, 1024u * 1024u, px.now_ms);
    g_c.allow_no_journal = 1; /* S7: these tests run S commands without a journal */
    for (i = 0; i < NS; i++) {
        memset(&g_s[i], 0, sizeof g_s[i]);
        mac_init(&g_m[i]);
    }
}

/* Admit connection i (loop PX_LOOP_BASE + i). 0 admitted, 1 refused. */
static int admit(int i)
{
    mac_init(&g_m[i]); /* a new connection: both sequences start at 0 */
    return session_open(&g_s[i], PX_LOOP_BASE + i, &g_c);
}

/* Send one frame on connection i and read what the console sends back. */
static int xchg(int i, uint8_t type, const uint8_t *p, size_t n, RFrame *f, int max, int *closed)
{
    size_t got;
    *closed = 0;
    expect(mac_feed(&g_m[i], g_s[i].conn, type, 0, p, n) == 0, "feed");
    got = pump_drain(&g_s[i], closed, g_out, sizeof g_out);
    return (got == 0u) ? 0 : mac_parse(&g_m[i], g_out, got, f, (size_t)max);
}

static unsigned err_of(const RFrame *f)
{
    return (f->h.type == PT_ERR && f->h.len == 6u) ? rd_u16(f->p) : 0u;
}

/* Admit connection i, HELLO, AUTH with the key of the world. 0, or -1. */
static int open_role(int i, unsigned role)
{
    int step = 0;
    if (admit(i) != 0) {
        return -1;
    }
    return loop_open(&g_s[i], &g_m[i], role, &step);
}

static void test_wrong_key_and_frames(void)
{
    RFrame f[4];
    int closed;
    int n;
    uint8_t raw[PROTO_MAX_FRAME];
    uint8_t hello = (uint8_t)PROTO_VERSION;
    uint8_t auth[49];
    size_t w;
    /* wrong key: the Mac's HMAC is made under another key */
    world(1);
    px.key[0] ^= 0x55u;
    expect(admit(0) == 0, "admit");
    n = xchg(0, PT_HELLO, &hello, 1, f, 4, &closed);
    expect(n == 1 && f[0].h.type == PT_HELLO_R, "hello");
    memset(auth, 0x42, sizeof auth);
    auth[0] = 1;
    n = xchg(0, PT_AUTH, auth, sizeof auth, f, 4, &closed);
    expect(n == 1 && err_of(&f[0]) == MCP_E_BAD_AUTH && closed, "wrong key: BAD_AUTH and close");
    expect(g_c.link.role_taken[1] == 0u, "a failed auth takes no role");
    world(1);
    px.key[5] ^= 1u;
    expect(open_role(0, 1u) == -1, "the handshake with the other key fails");
    expect(g_c.link.role_taken[1] == 0u, "still no role");
    /* replayed frame */
    world(1);
    expect(open_role(0, 1u) == 0, "open");
    w = mac_encode(&g_m[0], raw, sizeof raw, PT_PING, 0, NULL, 0);
    px_loop_feed(g_s[0].conn, raw, w);
    px_loop_feed(g_s[0].conn, raw, w);
    w = pump_drain(&g_s[0], &closed, g_out, sizeof g_out);
    n = mac_parse(&g_m[0], g_out, w, f, 4);
    expect(n == 2 && f[0].h.type == PT_OK && err_of(&f[1]) == MCP_E_BAD_FRAME && closed, "replayed frame: OK, then BAD_FRAME and close");
    /* a frame played back to its sender: the console's own OK, sent to the console */
    world(1);
    expect(open_role(0, 1u) == 0, "open");
    n = xchg(0, PT_PING, NULL, 0, f, 4, &closed);
    expect(n == 1 && f[0].h.type == PT_OK, "ping");
    {
        ProtoSeq t;
        ProtoHeader h;
        proto_seq_init(&t);
        t.next = g_m[0].tx.next;
        h.type = PT_PING; h.seq = 0; h.len = 0; h.flags = 0;
        expect(proto_encode(raw, sizeof raw, &w, PROTO_DIR_CONSOLE, g_m[0].key, &t, &h, NULL) == PROTO_OK, "console-direction frame");
        px_loop_feed(g_s[0].conn, raw, w);
        w = pump_drain(&g_s[0], &closed, g_out, sizeof g_out);
        n = mac_parse(&g_m[0], g_out, w, f, 4);
        expect(n == 1 && err_of(&f[0]) == MCP_E_BAD_FRAME && closed, "a frame played back to its sender: BAD_FRAME and close");
    }
    /* sequence gap: the next number skipped */
    world(1);
    expect(open_role(0, 1u) == 0, "open");
    g_m[0].tx.next += 1u;
    n = xchg(0, PT_PING, NULL, 0, f, 4, &closed);
    expect(n == 1 && err_of(&f[0]) == MCP_E_BAD_FRAME && closed, "sequence gap: BAD_FRAME and close");
    /* a sequence that went back */
    world(1);
    expect(open_role(0, 1u) == 0, "open");
    (void)xchg(0, PT_PING, NULL, 0, f, 4, &closed);
    g_m[0].tx.next -= 1u;
    n = xchg(0, PT_PING, NULL, 0, f, 4, &closed);
    expect(n == 1 && err_of(&f[0]) == MCP_E_BAD_FRAME && closed, "sequence repeated: BAD_FRAME and close");
}

static uint8_t g_pl[64];

static size_t with_op(const uint8_t *args, size_t n)
{
    memset(g_pl, 0xC3, 16u); /* a throwaway op id: M1b-2 checks it, this slice skips it */
    memcpy(g_pl + 16, args, n);
    return 16u + n;
}

static void test_roles_and_connections(void)
{
    RFrame f[4];
    int closed;
    int n;
    int i = 0;
    size_t w;
    uint8_t hello = (uint8_t)PROTO_VERSION;
    uint8_t auth[49];
    /* bad role: 0 and 4 */
    for (i = 0; i < 2; i++) {
        world(1);
        expect(admit(0) == 0, "admit");
        (void)xchg(0, PT_HELLO, &hello, 1, f, 4, &closed);
        memset(auth, 3, sizeof auth);
        auth[0] = (i == 0) ? 0u : 4u;
        n = xchg(0, PT_AUTH, auth, sizeof auth, f, 4, &closed);
        expect(n == 1 && err_of(&f[0]) == MCP_E_BAD_FRAME && closed, "bad role: BAD_FRAME and close");
    }
    /* three roles at once, then a fourth connection */
    world(1);
    expect(open_role(0, 1u) == 0 && open_role(1, 2u) == 0 && open_role(2, 3u) == 0, "three roles open");
    expect(g_c.link.conns == 3u && g_c.link.role_taken[1] && g_c.link.role_taken[2] && g_c.link.role_taken[3], "link state");
    expect(admit(3) == 1, "a fourth connection is refused");
    w = px_loop_take(PX_LOOP_BASE + 3, g_out, sizeof g_out);
    {
        MacSide raw;
        mac_init(&raw);
        n = mac_parse(&raw, g_out, w, f, 4);
        expect(n == 1 && err_of(&f[0]) == MCP_E_BUSY && f[0].h.seq == 0u, "fourth connection: untagged ERR BUSY");
    }
    expect(g_c.link.conns == 3u, "the refused connection holds no slot");
    n = xchg(1, PT_PING, NULL, 0, f, 4, &closed);
    expect(n == 1 && f[0].h.type == PT_OK, "the three still work");
    session_wipe(&g_s[1]);
    expect(g_c.link.conns == 2u && g_c.link.role_taken[2] == 0u, "wipe gives the slot and the role back");
    session_wipe(&g_s[1]);
    expect(g_c.link.conns == 2u, "wipe twice counts once");
    expect(admit(3) == 0, "a slot is free again");
    /* S5: a connection that completes AUTH for a role that is taken replaces the older holder */
    world(1);
    g_c.auto_worker = 0; /* the command stays queued until a worker step */
    px.arm_enabled = 1;
    px.peer_addr[PX_CONNS + 0] = 0x0A00002Au;
    expect(open_role(0, 1u) == 0, "control");
    {
        uint8_t bits = 1;
        size_t pl = with_op(&bits, 1u);
        int qs = 0;
        unsigned u;
        expect(mac_feed(&g_m[0], g_s[0].conn, CMD_T_ARM, 0, g_pl, pl) == 0, "feed ARM");
        (void)session_pump(&g_s[0]); /* queued, the worker has not run */
        for (u = 0; u < 8u; u++) {
            qs += (g_c.pend[u].state == PEND_QUEUED) ? 1 : 0;
        }
        expect(qs == 1, "A has a queued command");
    }
    expect(admit(1) == 0, "second admitted");
    {
        int step = 0;
        int k;
        unsigned u;
        int left = 0;
        expect(loop_open(&g_s[1], &g_m[1], 1u, &step) == 0, "second control: admitted at AUTH, it replaces the first");
        expect(g_c.link.role_taken[1] == 1u && g_s[1].holds_role == 1 && g_s[0].holds_role == 0, "the second holds the role, the first does not");
        for (u = 0; u < 8u; u++) {
            left += (g_c.pend[u].state != PEND_FREE) ? 1 : 0;
        }
        expect(left == 0, "the replaced holder's queued command was removed (cmd_session_gone)");
        expect(g_c.link.conns == 1u, "the old connection no longer counts");
        k = session_pump(&g_s[0]);
        expect(k == 1, "the next pump of the replaced connection ends it");
    }
    n = xchg(1, PT_PING, NULL, 0, f, 4, &closed);
    expect(n == 1 && f[0].h.type == PT_OK && !closed, "the new holder works");
    session_wipe(&g_s[0]);
    expect(g_c.link.role_taken[1] == 1u, "wiping the replaced one does not free the new holder's role");
    session_wipe(&g_s[1]);
    expect(g_c.link.role_taken[1] == 0u, "the role is free after the holder ends");
    expect(admit(2) == 0 && loop_open(&g_s[2], &g_m[2], 1u, &i) == 0, "a new control connection can take it");
}

/* S4: all three slots in use and one has not finished AUTH: the oldest such connection is closed to make room. */
static void test_preauth_eviction(void)
{
    int closed;
    RFrame f[4];
    int n;
    world(1);
    expect(admit(0) == 0, "pre-auth 0");
    px.now_ms += 1000u;
    expect(admit(1) == 0, "pre-auth 1");
    px.now_ms += 1000u;
    expect(admit(2) == 0, "pre-auth 2");
    expect(g_c.link.conns == 3u, "three in use");
    expect(session_open(&g_s[3], PX_LOOP_BASE + 3, &g_c) == 2, "a fourth: full, but one is pre-auth: 2");
    expect(session_oldest_preauth(&g_c) == &g_s[0], "the oldest pre-auth is connection 0");
    session_wipe(&g_s[0]);
    memset(&g_s[0], 0, sizeof g_s[0]);
    expect(g_c.link.conns == 2u, "closing it frees the slot");
    mac_init(&g_m[3]);
    expect(session_open(&g_s[3], PX_LOOP_BASE + 3, &g_c) == 0, "the fourth is admitted");
    {
        int step = 0;
        expect(loop_open(&g_s[3], &g_m[3], 1u, &step) == 0, "and it completes HELLO and AUTH");
    }
    n = xchg(3, PT_PING, NULL, 0, f, 4, &closed);
    expect(n == 1 && f[0].h.type == PT_OK, "the fourth works");
    /* now 1 and 2 are still pre-auth and the oldest is 1 */
    expect(session_oldest_preauth(&g_c) == &g_s[1], "the next oldest is connection 1");
}

static void test_busy_reply_bytes(void)
{
    RFrame f[4];
    int closed;
    int n;
    uint8_t hello = (uint8_t)PROTO_VERSION;
    uint8_t auth[49];
    uint8_t k[32];
    uint8_t mac[32];
    HmacCtx c;
    world(1);
    expect(open_role(0, 1u) == 0 && admit(1) == 0, "setup");
    n = xchg(1, PT_HELLO, &hello, 1, f, 4, &closed);
    expect(n == 1 && f[0].h.len == 31u, "hello");
    tm_key(k);
    auth[0] = 1;
    memcpy(auth + 1, TM_NM, 16u);
    (void)hmac_init(&c, k, 32u);
    (void)hmac_update(&c, (const uint8_t *)"M3-auth-v1", 10u);
    (void)hmac_update(&c, f[0].p + 15, 16u);
    (void)hmac_update(&c, TM_NM, 16u);
    (void)hmac_update(&c, auth, 1u);
    (void)hmac_final(&c, mac);
    memcpy(auth + 17, mac, 32u);
    n = xchg(1, PT_AUTH, auth, sizeof auth, f, 4, &closed);
    expect(n == 1 && f[0].h.type == PT_AUTH_R && !closed, "S5: role taken: the newer connection replaces it, AUTH_R follows");
    expect(g_s[0].holds_role == 0 && g_s[1].holds_role == 1, "roles moved");
    /* the other two roles are still free for a Mac with the key */
    expect(open_role(2, 2u) == 0, "bulk is free");
}

/* ---- pairing by code ------------------------------------------------------------------------------------------- */

static const uint8_t CODE_SRC[5] = { 0x11, 0x22, 0x33, 0x44, 0x55 };

static void hm(const uint8_t *key, size_t kl, const uint8_t *a, size_t al, const uint8_t *b, size_t bl, uint8_t out[32])
{
    HmacCtx c;
    (void)hmac_init(&c, key, kl);
    (void)hmac_update(&c, a, al);
    (void)hmac_update(&c, b, bl);
    (void)hmac_final(&c, out);
}

/* One pairing attempt on connection i with the code text given: HELLO, PAIR_BEGIN, PAIR_FINISH carrying key kn. Returns
 * the type of the last reply (PT_PAIR_OK, PT_ERR) and the ERR code in *err; *closed as seen. */
static int pair_try(int i, const char *code, const uint8_t kn[32], unsigned *err, int *closed)
{
    RFrame f[4];
    uint8_t hello = (uint8_t)PROTO_VERSION;
    uint8_t nn[32];
    uint8_t pk[32];
    uint8_t mask[32];
    uint8_t tag[32];
    uint8_t fin[64];
    uint8_t want[32];
    unsigned j;
    int n;
    *err = 0;
    if (admit(i) != 0) {
        return -1;
    }
    n = xchg(i, PT_HELLO, &hello, 1, f, 4, closed);
    if (n != 1 || f[0].h.type != PT_HELLO_R) {
        return -1;
    }
    n = xchg(i, PT_PAIR_BEGIN, TM_NM, 16, f, 4, closed);
    if (n != 1 || f[0].h.type != PT_PAIR_R || f[0].h.len != 16u) {
        *err = (n == 1) ? err_of(&f[0]) : 0u;
        return (n == 1) ? (int)f[0].h.type : -1;
    }
    memcpy(nn, TM_NM, 16u);
    memcpy(nn + 16, f[0].p, 16u);
    {
        uint8_t lbl_nn[10 + 32];
        memcpy(lbl_nn, "M3-pair-v1", 10u);
        memcpy(lbl_nn + 10, nn, 32u);
        hm((const uint8_t *)code, 8u, lbl_nn, sizeof lbl_nn, NULL, 0, pk);
    }
    hm(pk, 32u, (const uint8_t *)"wrap", 4u, NULL, 0, mask);
    for (j = 0; j < 32u; j++) {
        fin[j] = (uint8_t)(kn[j] ^ mask[j]);
    }
    {
        uint8_t tw[3 + 32];
        memcpy(tw, "tag", 3u);
        memcpy(tw + 3, fin, 32u);
        hm(pk, 32u, tw, sizeof tw, NULL, 0, tag);
    }
    memcpy(fin + 32, tag, 32u);
    n = xchg(i, PT_PAIR_FINISH, fin, sizeof fin, f, 4, closed);
    if (n != 1) {
        return -1;
    }
    if (f[0].h.type == PT_PAIR_OK) {
        uint8_t pn[6 + 16];
        memcpy(pn, "paired", 6u);
        memcpy(pn + 6, TM_NM, 16u);
        hm(kn, 32u, pn, sizeof pn, NULL, 0, want);
        expect(f[0].h.len == 32u && memcmp(f[0].p, want, 32u) == 0, "PAIR_OK is HMAC(K, paired || Nm)");
    }
    *err = err_of(&f[0]);
    return (int)f[0].h.type;
}

static void code_text(char out[9])
{
    memset(out, 0, 9u);
    expect(link_code_text(&g_c, out) == 1, "a code is active");
}

static void test_pairing(void)
{
    char code[9];
    char old[9];
    unsigned err;
    int closed;
    int t;
    uint8_t kn[32];
    uint8_t zero[32] = { 0 };
    unsigned j;
    for (j = 0; j < 32u; j++) {
        kn[j] = (uint8_t)j; /* the throwaway key the tests pair; it is also the key tm_key gives the handshake helper */
    }
    /* no code on the page: PAIR_BEGIN is UNSUPPORTED, as before */
    world(0);
    {
        RFrame f[2];
        uint8_t hello = (uint8_t)PROTO_VERSION;
        int n;
        expect(admit(0) == 0, "admit");
        (void)xchg(0, PT_HELLO, &hello, 1, f, 2, &closed);
        n = xchg(0, PT_PAIR_BEGIN, TM_NM, 16, f, 2, &closed);
        expect(n == 1 && err_of(&f[0]) == MCP_E_UNSUPPORTED && !closed, "no code: PAIR_BEGIN UNSUPPORTED");
        n = xchg(0, PT_PAIR_FINISH, zero, 32, f, 2, &closed);
        expect(n == 1 && err_of(&f[0]) == MCP_E_UNSUPPORTED && !closed, "no code: PAIR_FINISH UNSUPPORTED");
    }
    /* a good pairing: code from known random bytes, key stored, code cleared, AUTH with the new key works */
    world(0);
    px_random_queue(CODE_SRC, 5u);
    expect(link_code_new(&g_c) == 0, "code made");
    code_text(code);
    expect(strlen(code) == 8u && strspn(code, "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567") == 8u, "8 base32 characters");
    {
        RFrame f[2];
        uint8_t hello = (uint8_t)PROTO_VERSION;
        int n;
        expect(admit(1) == 0, "admit");
        n = xchg(1, PT_HELLO, &hello, 1, f, 2, &closed);
        expect(n == 1 && (rd_u16(f[0].p + 9) & MCP_SF_CODE_SHOWN) != 0u && (rd_u16(f[0].p + 9) & MCP_SF_PAIRED) == 0u,
               "HELLO_R: bit 3 set, bit 0 clear");
        session_wipe(&g_s[1]);
    }
    t = pair_try(0, code, kn, &err, &closed);
    expect(t == PT_PAIR_OK && !closed, "right code: PAIR_OK, connection stays");
    expect(px.have_key && memcmp(px.key, kn, 32u) == 0 && px.key_writes == 1u, "K stored");
    expect(g_c.link.code_active == 0, "code cleared");
    expect(link_code_text(&g_c, code) == 0, "no code text any more");
    {
        RFrame f[2];
        uint8_t auth[49];
        uint8_t mac[32];
        uint8_t kk[32];
        HmacCtx c;
        /* AUTH on the same connection, with the key just stored */
        tm_key(kk);
        auth[0] = 1;
        memcpy(auth + 1, TM_NM, 16u);
        (void)hmac_init(&c, kk, 32u);
        (void)hmac_update(&c, (const uint8_t *)"M3-auth-v1", 10u);
        (void)hmac_update(&c, g_s[0].nc, 16u);
        (void)hmac_update(&c, TM_NM, 16u);
        (void)hmac_update(&c, auth, 1u);
        (void)hmac_final(&c, mac);
        memcpy(auth + 17, mac, 32u);
        j = (unsigned)xchg(0, PT_AUTH, auth, sizeof auth, f, 2, &closed);
        expect(j == 1u && f[0].h.type == PT_AUTH_R && g_s[0].state == SESS_AUTHED, "AUTH on the pairing connection works");
    }
    /* the code cannot be used again */
    t = pair_try(1, code, kn, &err, &closed);
    expect(t == PT_ERR && err == MCP_E_UNSUPPORTED, "cleared code: PAIR_BEGIN UNSUPPORTED");
    /* three wrong codes: each BAD_AUTH + close; the third replaces the code */
    world(0);
    px_random_queue(CODE_SRC, 5u);
    expect(link_code_new(&g_c) == 0, "code made");
    code_text(old);
    t = pair_try(0, "AAAAAAAA", kn, &err, &closed);
    expect(t == PT_ERR && err == MCP_E_BAD_AUTH && closed, "wrong code 1: BAD_AUTH and close");
    code_text(code);
    expect(strcmp(code, old) == 0 && g_c.link.code_wrong == 1u, "code unchanged after one");
    session_wipe(&g_s[0]);
    t = pair_try(0, "BBBBBBBB", kn, &err, &closed);
    expect(t == PT_ERR && err == MCP_E_BAD_AUTH && closed, "wrong code 2");
    code_text(code);
    expect(strcmp(code, old) == 0 && g_c.link.code_wrong == 2u, "code unchanged after two");
    session_wipe(&g_s[0]);
    t = pair_try(0, "CCCCCCCC", kn, &err, &closed);
    expect(t == PT_ERR && err == MCP_E_BAD_AUTH && closed, "wrong code 3");
    code_text(code);
    expect(strcmp(code, old) != 0 && g_c.link.code_wrong == 0u && g_c.link.codes_made == 2u, "the third wrong code replaced the code");
    expect(px.key_writes == 0u && !px.have_key, "no key stored by wrong codes");
    session_wipe(&g_s[0]);
    t = pair_try(0, old, kn, &err, &closed);
    expect(t == PT_ERR && err == MCP_E_BAD_AUTH, "the replaced code no longer works");
    session_wipe(&g_s[0]);
    t = pair_try(0, code, kn, &err, &closed);
    expect(t == PT_PAIR_OK, "the new code works");
    /* a code works once per attempt budget: two wrong, then the right one still pairs */
    world(0);
    px_random_queue(CODE_SRC, 5u);
    (void)link_code_new(&g_c);
    code_text(code);
    (void)pair_try(0, "AAAAAAAA", kn, &err, &closed);
    session_wipe(&g_s[0]);
    (void)pair_try(0, "AAAAAAAA", kn, &err, &closed);
    session_wipe(&g_s[0]);
    t = pair_try(0, code, kn, &err, &closed);
    expect(t == PT_PAIR_OK, "two wrong then the right code pairs");
    /* an expired code: 5 minutes */
    world(0);
    px_random_queue(CODE_SRC, 5u);
    (void)link_code_new(&g_c);
    code_text(old);
    px.now_ms += PAIR_CODE_TTL_MS - 1u;
    expect(link_code_check(&g_c) == 0, "4 min 59 s: valid");
    px.now_ms += 2u;
    t = pair_try(0, old, kn, &err, &closed);
    expect(t == PT_ERR && err == MCP_E_BAD_AUTH && closed, "expired code: BAD_AUTH and close");
    code_text(code);
    expect(strcmp(code, old) != 0 && g_c.link.codes_made == 2u && px.key_writes == 0u, "expired: a new code, no key");
    px.now_ms += PAIR_CODE_TTL_MS + 5u;
    expect(link_code_check(&g_c) == 1 && g_c.link.codes_made == 3u, "the page's clock replaces an expired code");
    /* expired between PAIR_R and PAIR_FINISH */
    world(0);
    px_random_queue(CODE_SRC, 5u);
    (void)link_code_new(&g_c);
    code_text(old);
    {
        RFrame f[2];
        uint8_t hello = (uint8_t)PROTO_VERSION;
        uint8_t fin[64];
        int n;
        expect(admit(0) == 0, "admit");
        (void)xchg(0, PT_HELLO, &hello, 1, f, 2, &closed);
        n = xchg(0, PT_PAIR_BEGIN, TM_NM, 16, f, 2, &closed);
        expect(n == 1 && f[0].h.type == PT_PAIR_R, "PAIR_R");
        px.now_ms += PAIR_CODE_TTL_MS + 1u;
        memset(fin, 0, sizeof fin);
        n = xchg(0, PT_PAIR_FINISH, fin, sizeof fin, f, 2, &closed);
        expect(n == 1 && err_of(&f[0]) == MCP_E_BAD_AUTH && closed, "expired before FINISH: BAD_AUTH");
    }
    /* FINISH without BEGIN, BEGIN twice, wrong lengths: BAD_FRAME and close, no attempt counted */
    world(0);
    px_random_queue(CODE_SRC, 5u);
    (void)link_code_new(&g_c);
    {
        RFrame f[2];
        uint8_t hello = (uint8_t)PROTO_VERSION;
        uint8_t fin[64] = { 0 };
        int n;
        expect(admit(0) == 0, "admit");
        (void)xchg(0, PT_HELLO, &hello, 1, f, 2, &closed);
        n = xchg(0, PT_PAIR_FINISH, fin, sizeof fin, f, 2, &closed);
        expect(n == 1 && err_of(&f[0]) == MCP_E_BAD_FRAME && closed, "FINISH before BEGIN: BAD_FRAME");
        session_wipe(&g_s[0]);
        expect(admit(0) == 0, "admit");
        (void)xchg(0, PT_HELLO, &hello, 1, f, 2, &closed);
        n = xchg(0, PT_PAIR_BEGIN, TM_NM, 15, f, 2, &closed);
        expect(n == 1 && err_of(&f[0]) == MCP_E_BAD_FRAME && closed, "BEGIN of 15 bytes: BAD_FRAME");
        session_wipe(&g_s[0]);
        expect(admit(0) == 0, "admit");
        (void)xchg(0, PT_HELLO, &hello, 1, f, 2, &closed);
        (void)xchg(0, PT_PAIR_BEGIN, TM_NM, 16, f, 2, &closed);
        n = xchg(0, PT_PAIR_BEGIN, TM_NM, 16, f, 2, &closed);
        expect(n == 1 && err_of(&f[0]) == MCP_E_BAD_FRAME && closed, "BEGIN twice: BAD_FRAME");
        session_wipe(&g_s[0]);
        expect(admit(0) == 0, "admit");
        (void)xchg(0, PT_HELLO, &hello, 1, f, 2, &closed);
        (void)xchg(0, PT_PAIR_BEGIN, TM_NM, 16, f, 2, &closed);
        n = xchg(0, PT_PAIR_FINISH, fin, 63, f, 2, &closed);
        expect(n == 1 && err_of(&f[0]) == MCP_E_BAD_FRAME && closed && g_c.link.code_wrong == 0u, "FINISH of 63 bytes: BAD_FRAME, no attempt used");
        session_wipe(&g_s[0]);
        expect(admit(0) == 0, "admit");
        n = xchg(0, PT_PAIR_BEGIN, TM_NM, 16, f, 2, &closed); /* before HELLO */
        expect(n == 1 && err_of(&f[0]) == MCP_E_BAD_FRAME && closed, "PAIR_BEGIN before HELLO: BAD_FRAME");
    }
    /* a failing key write: IO, nothing stored, the code stays valid */
    world(0);
    px_random_queue(CODE_SRC, 5u);
    (void)link_code_new(&g_c);
    code_text(code);
    px.key_write_fail = 1;
    t = pair_try(0, code, kn, &err, &closed);
    expect(t == PT_ERR && err == MCP_E_IO && closed && !px.have_key && g_c.link.code_active && g_c.link.code_wrong == 0u,
           "key write fails: IO, nothing stored, code stays");
    px.key_write_fail = 0;
    session_wipe(&g_s[0]);
    t = pair_try(0, code, kn, &err, &closed);
    expect(t == PT_PAIR_OK, "then the same code pairs");
    /* a random failure: no code */
    world(0);
    px_random_queue(CODE_SRC, 5u);
    (void)link_code_new(&g_c);
    link_code_clear(&g_c);
    expect(link_code_text(&g_c, code) == 0, "cleared by the page");
}

/* One Mac replaces another: the older session ends at its next pump. */
static void test_pair_replaces(void)
{
    RFrame f[2];
    unsigned err;
    int closed;
    int t;
    int n;
    uint8_t kn[32];
    unsigned j;
    char code[9];
    for (j = 0; j < 32u; j++) {
        kn[j] = (uint8_t)(0xA0u + j);
    }
    world(1);
    expect(open_role(0, 1u) == 0, "first Mac is in");
    px_random_queue(CODE_SRC, 5u);
    (void)link_code_new(&g_c);
    code_text(code);
    t = pair_try(1, code, kn, &err, &closed);
    expect(t == PT_PAIR_OK && memcmp(px.key, kn, 32u) == 0, "second Mac pairs over the first key");
    n = xchg(0, PT_PING, NULL, 0, f, 2, &closed);
    expect(n == 0 && closed, "the session made under the old key ends");
}

/* ---- QUIET, KEEP_AWAKE, NET_RELEASE, ARM, DISARM ----------------------------------------------------------------- */

static void test_link_commands(void)
{
    RFrame f[2];
    int closed;
    int n;
    uint8_t a[4];
    size_t pl;
    uint32_t t0;
    /* QUIET */
    world(1);
    expect(open_role(0, 1u) == 0, "control");
    wr_u32(a, 5000u);
    n = xchg(0, CMD_T_QUIET, a, 4, f, 2, &closed);
    expect(n == 1 && f[0].h.type == PT_OK && px.quiet_ms == 5000u && px.quiet_calls == 1u && g_c.link.quiet_on, "QUIET 5000: plat_quiet(5000), OK");
    expect(g_c.link.quiet_until_ms == px.now_ms + 5000u, "quiet deadline");
    wr_u32(a, 0u);
    n = xchg(0, CMD_T_QUIET, a, 4, f, 2, &closed);
    expect(n == 1 && f[0].h.type == PT_OK && px.quiet_ms == 0u && !g_c.link.quiet_on, "QUIET 0 ends it");
    wr_u32(a, 3600001u);
    n = xchg(0, CMD_T_QUIET, a, 4, f, 2, &closed);
    expect(n == 1 && err_of(&f[0]) == MCP_E_TOO_BIG && !closed && !g_c.link.quiet_on, "N1: QUIET over 3600000 ms: TOO_BIG");
    wr_u32(a, 3600000u);
    n = xchg(0, CMD_T_QUIET, a, 4, f, 2, &closed);
    expect(n == 1 && f[0].h.type == PT_OK && g_c.link.quiet_on, "QUIET 3600000: OK");
    n = xchg(0, CMD_T_QUIET, a, 3, f, 2, &closed);
    expect(n == 1 && err_of(&f[0]) == MCP_E_BAD_FRAME && closed, "QUIET of 3 bytes: BAD_FRAME and close");
    /* KEEP_AWAKE */
    world(1);
    expect(open_role(0, 1u) == 0, "control");
    wr_u16(a, 31u);
    n = xchg(0, CMD_T_KEEP_AWAKE, a, 2, f, 2, &closed);
    expect(n == 1 && err_of(&f[0]) == MCP_E_TOO_BIG && !closed && px.keep_calls == 0u && !g_c.link.keep_on, "KEEP_AWAKE 31: TOO_BIG, nothing called");
    wr_u16(a, 30u);
    n = xchg(0, CMD_T_KEEP_AWAKE, a, 2, f, 2, &closed);
    expect(n == 1 && f[0].h.type == PT_OK && px.keep_min == 30u && g_c.link.keep_on, "KEEP_AWAKE 30: OK");
    expect(link_hold_mask(&g_c.link, px.now_ms + 30u * 60000u - 1u, 0) & HOLD_KEEP_AWAKE, "held to the last millisecond");
    expect(!(link_hold_mask(&g_c.link, px.now_ms + 30u * 60000u, 0) & HOLD_KEEP_AWAKE), "expired after 30 minutes");
    px.now_ms += 20u * 60000u;
    wr_u16(a, 10u);
    (void)xchg(0, PT_PING, NULL, 0, f, 2, &closed); /* keep the connection alive (60 s idle rule) */
    n = xchg(0, CMD_T_KEEP_AWAKE, a, 2, f, 2, &closed);
    expect(n == 1 && f[0].h.type == PT_OK && g_c.link.keep_until_ms == px.now_ms + 10u * 60000u, "a renewal moves the deadline");
    wr_u16(a, 0u);
    n = xchg(0, CMD_T_KEEP_AWAKE, a, 2, f, 2, &closed);
    expect(n == 1 && f[0].h.type == PT_OK && !g_c.link.keep_on && px.keep_min == 0u, "KEEP_AWAKE 0 ends it");
    /* NET_RELEASE */
    world(1);
    expect(open_role(0, 1u) == 0, "control");
    wr_u16(a, 0u);
    pl = with_op(a, 2u);
    n = xchg(0, CMD_T_NET_RELEASE, g_pl, pl, f, 2, &closed);
    expect(n == 1 && err_of(&f[0]) == MCP_E_BAD_FRAME && closed && px.release_calls == 0u, "NET_RELEASE 0: BAD_FRAME");
    world(1);
    expect(open_role(0, 1u) == 0, "control");
    wr_u16(a, 61u);
    pl = with_op(a, 2u);
    n = xchg(0, CMD_T_NET_RELEASE, g_pl, pl, f, 2, &closed);
    expect(n == 1 && err_of(&f[0]) == MCP_E_TOO_BIG && !closed && px.release_calls == 0u, "NET_RELEASE 61: TOO_BIG");
    n = xchg(0, CMD_T_NET_RELEASE, g_pl, 2, f, 2, &closed);
    expect(n == 1 && err_of(&f[0]) == MCP_E_BAD_FRAME && closed, "NET_RELEASE without an op id: BAD_FRAME");
    world(1);
    expect(open_role(0, 1u) == 0, "control");
    px.arm_enabled = 1;
    wr_u16(a, 5u);
    pl = with_op(a, 2u);
    t0 = px.now_ms;
    n = xchg(0, CMD_T_NET_RELEASE, g_pl, pl, f, 2, &closed);
    expect(n == 1 && f[0].h.type == PT_OK && closed, "NET_RELEASE 5: OK, then the connection closes");
    expect(px.release_calls == 1u && px.release_min == 5u && px.disarm_calls == 1u && px.arm_bits == 3u, "disarm, then release 5");
    expect(g_c.link.release_on && g_c.link.release_until_ms == t0 + 5u * 60000u, "release deadline");
    /* ARM / DISARM */
    world(1);
    expect(open_role(0, 1u) == 0, "control");
    a[0] = 3;
    n = xchg(0, CMD_T_ARM, a, 1, f, 2, &closed);
    expect(n == 1 && err_of(&f[0]) == MCP_E_UNSUPPORTED && !closed && px.arm_calls == 0u, "no arming in this build: ARM UNSUPPORTED (any payload)");
    n = xchg(0, CMD_T_DISARM, g_pl, 17, f, 2, &closed);
    expect(n == 1 && err_of(&f[0]) == MCP_E_UNSUPPORTED && !closed, "DISARM UNSUPPORTED");
    world(1);
    px.arm_enabled = 1;
    px.peer_addr[PX_CONNS + 0] = 0x0A00002Au;
    px.arm_result.state[0] = 1;
    px.arm_result.state[1] = 3;
    px.arm_result.code[1] = -7;
    expect(open_role(0, 1u) == 0, "control");
    a[0] = 3;
    pl = with_op(a, 1u);
    n = xchg(0, CMD_T_ARM, g_pl, pl, f, 2, &closed);
    expect(n == 1 && f[0].h.type == PT_OK && f[0].h.len == CMD_ARM_REPLY_LEN && !closed, "ARM: OK of 10 bytes");
    if (n == 1 && f[0].h.len == CMD_ARM_REPLY_LEN) {
        expect(f[0].p[0] == 1 && rd_u32(f[0].p + 1) == 0u && f[0].p[5] == 3 && (int32_t)rd_u32(f[0].p + 6) == -7, "per-service state and code");
    }
    expect(px.arm_calls == 1u && px.arm_bits == 3u && px.arm_peer == 0x0A00002Au, "plat_arm got the bits and the control address");
    a[0] = 4;
    pl = with_op(a, 1u);
    n = xchg(0, CMD_T_ARM, g_pl, pl, f, 2, &closed);
    expect(n == 1 && err_of(&f[0]) == MCP_E_BAD_FRAME && closed && px.arm_calls == 1u, "ARM bit 4: BAD_FRAME");
    world(1);
    px.arm_enabled = 1;
    expect(open_role(0, 1u) == 0, "control");
    a[0] = 0;
    pl = with_op(a, 1u);
    n = xchg(0, CMD_T_DISARM, g_pl, pl, f, 2, &closed);
    expect(n == 1 && err_of(&f[0]) == MCP_E_BAD_FRAME && closed, "DISARM with no bits: BAD_FRAME");
    world(1);
    px.arm_enabled = 1;
    expect(open_role(0, 1u) == 0, "control");
    a[0] = 2;
    pl = with_op(a, 1u);
    n = xchg(0, CMD_T_DISARM, g_pl, pl, f, 2, &closed);
    expect(n == 1 && f[0].h.type == PT_OK && px.disarm_calls == 1u && px.arm_bits == 2u && px.arm_calls == 0u, "DISARM debugger");
    /* ARM needs the peer address */
    world(1);
    px.arm_enabled = 1;
    px.peer_fail = 1;
    expect(open_role(0, 1u) == 0, "control");
    a[0] = 1;
    pl = with_op(a, 1u);
    n = xchg(0, CMD_T_ARM, g_pl, pl, f, 2, &closed);
    expect(n == 1 && err_of(&f[0]) == MCP_E_BUSY && rd_u32(f[0].p + 2) == 1u && px.arm_calls == 0u, "N2: no control address: ARM is BUSY with detail 1, plat_arm not called");
}

/* M5-1: the fake's model of the two services, ARM / DISARM answers that follow it, and STATUS bytes 110 and 111 */
static int status_arm(uint8_t *b110, uint8_t *b111, size_t *len)
{
    RFrame f[2];
    int closed;
    int n = xchg(0, PT_STATUS, NULL, 0, f, 2, &closed);
    if (n != 1 || f[0].h.type != PT_OK || f[0].h.len < 72u) {
        return -1;
    }
    *len = f[0].h.len;
    *b110 = (f[0].h.len > 110u) ? f[0].p[110] : 0xEEu; /* 0xEE: not carried */
    *b111 = (f[0].h.len > 111u) ? f[0].p[111] : 0xEEu;
    return 0;
}

static int arm_cmd(uint8_t type, uint8_t bits, RFrame *f)
{
    int closed;
    size_t pl = with_op(&bits, 1u);
    return xchg(0, type, g_pl, pl, f, 2, &closed);
}

static void test_arm_model(void)
{
    RFrame f[2];
    uint8_t b110 = 0, b111 = 0;
    size_t len = 0;
    int n;
    /* the model: off -> ARM -> 2 -> DISARM -> 0 */
    world(1);
    px.arm_enabled = 1;
    px.arm_model = 1;
    px.peer_addr[PX_CONNS + 0] = 0x0A00002Au;
    expect(open_role(0, 1u) == 0, "control");
    expect(status_arm(&b110, &b111, &len) == 0 && len == CMD_STATUS_LEN && b110 == 0u && b111 == 0u, "STATUS before ARM: both off");
    n = arm_cmd(CMD_T_ARM, 3u, f);
    expect(n == 1 && f[0].h.type == PT_OK && f[0].h.len == CMD_ARM_REPLY_LEN && f[0].p[0] == 1u && f[0].p[5] == 1u, "ARM 3: both started (1)");
    expect(status_arm(&b110, &b111, &len) == 0 && b110 == 2u && b111 == 2u, "ARM sets bytes 110 and 111 to 2");
    n = arm_cmd(CMD_T_ARM, 1u, f);
    expect(n == 1 && f[0].p[0] == 2u && f[0].p[5] == 0u, "ARM input again: already on (2), the debugger not asked (0)");
    expect(status_arm(&b110, &b111, &len) == 0 && b110 == 2u && b111 == 2u, "still 2 and 2");
    n = arm_cmd(CMD_T_DISARM, 3u, f);
    expect(n == 1 && f[0].h.type == PT_OK && f[0].p[0] == 1u && f[0].p[5] == 1u, "DISARM 3: both stopped (1)");
    expect(status_arm(&b110, &b111, &len) == 0 && b110 == 0u && b111 == 0u, "DISARM sets bytes 110 and 111 to 0");
    n = arm_cmd(CMD_T_DISARM, 2u, f);
    expect(n == 1 && f[0].p[0] == 0u && f[0].p[5] == 2u, "DISARM of a service that is off: not ours (2)");
    /* a service on by hand stays 1; DISARM says not ours */
    world(1);
    px.arm_enabled = 1;
    px.arm_model = 1;
    px.arm_cur[0] = 1u;
    px.peer_addr[PX_CONNS + 0] = 0x0A00002Au;
    expect(open_role(0, 1u) == 0, "control");
    expect(status_arm(&b110, &b111, &len) == 0 && b110 == 1u && b111 == 0u, "input by hand reads 1");
    n = arm_cmd(CMD_T_ARM, 3u, f);
    expect(n == 1 && f[0].p[0] == 2u && f[0].p[5] == 1u, "ARM: input already on (2), the debugger started (1)");
    expect(status_arm(&b110, &b111, &len) == 0 && b110 == 1u && b111 == 2u, "a read while armed: input 1 (by hand), debugger 2");
    n = arm_cmd(CMD_T_DISARM, 3u, f);
    expect(n == 1 && f[0].p[0] == 2u && f[0].p[5] == 1u, "DISARM: input not ours (2), the debugger stopped (1)");
    expect(status_arm(&b110, &b111, &len) == 0 && b110 == 1u && b111 == 0u, "the by-hand service stays 1");
    /* --arm-state forces the answer, the model still moves */
    world(1);
    px.arm_enabled = 1;
    px.arm_model = 1;
    px.arm_force = 1;
    px.arm_result.state[1] = 2u;
    px.peer_addr[PX_CONNS + 0] = 0x0A00002Au;
    expect(open_role(0, 1u) == 0, "control");
    n = arm_cmd(CMD_T_ARM, 3u, f);
    expect(n == 1 && f[0].p[0] == 0u && f[0].p[5] == 2u, "forced reply: input 0, debugger 2");
    expect(status_arm(&b110, &b111, &len) == 0 && b110 == 2u && b111 == 2u, "the model moved all the same");
    /* the byte switches and the short STATUS */
    world(1);
    px.arm_enabled = 1;
    px.arm_model = 1;
    px.arm_byte_set[0] = 1;
    px.arm_byte_val[0] = 0xFFu;
    px.arm_byte_set[1] = 1;
    px.arm_byte_val[1] = 7u;
    expect(open_role(0, 1u) == 0, "control");
    expect(status_arm(&b110, &b111, &len) == 0 && b110 == 0xFFu && b111 == 7u, "--arm-byte-*: always the forced value (0xFF, and out of range)");
    g_c.test_status_len = 110u;
    expect(status_arm(&b110, &b111, &len) == 0 && len == 110u && b110 == 0xEEu && b111 == 0xEEu, "--status-len 110: neither byte is carried");
    g_c.test_status_len = 111u;
    expect(status_arm(&b110, &b111, &len) == 0 && len == 111u && b110 == 0xFFu && b111 == 0xEEu, "--status-len 111: byte 110 carried, 111 not");
    /* a build without arming: 0xFF in both */
    world(1);
    expect(open_role(0, 1u) == 0, "control");
    expect(status_arm(&b110, &b111, &len) == 0 && len == CMD_STATUS_LEN && b110 == 0xFFu && b111 == 0xFFu, "no arming: bytes 110 and 111 read 0xFF");
}

static void test_roles_for_commands(void)
{
    RFrame f[2];
    int closed;
    int n;
    unsigned role;
    uint8_t a[4] = { 0, 0, 0, 0 };
    static const uint8_t types[] = { CMD_T_QUIET, CMD_T_KEEP_AWAKE, CMD_T_NET_RELEASE, CMD_T_ARM, CMD_T_DISARM, PT_STATUS };
    unsigned i;
    for (role = 2u; role <= 3u; role++) {
        world(1);
        px.arm_enabled = 1;
        expect(open_role(0, role) == 0, "open");
        for (i = 0; i < sizeof types; i++) {
            n = xchg(0, types[i], g_pl, 0, f, 2, &closed);
            expect(n == 1 && err_of(&f[0]) == MCP_E_UNSUPPORTED && !closed, "a non-control role: UNSUPPORTED");
        }
        n = xchg(0, PT_PING, a, 0, f, 2, &closed);
        expect(n == 1 && f[0].h.type == PT_OK, "PING for any role");
        expect(px.quiet_calls == 0u && px.keep_calls == 0u && px.release_calls == 0u && px.arm_calls == 0u && px.disarm_calls == 0u,
               "nothing reached plat");
    }
}

/* ---- the sleep machine, driven by a small simulation of the glue ----------------------------------------------- */

/* The glue as the plan states it: the handler (Rosalina's main thread), mcp_net, and the system. Time is in ms; every
 * call of sim_run advances it one millisecond at a time and raises SE_TICK each millisecond (mcp_net's loop). */
typedef struct {
    SleepState st;
    LinkState *link;
    int soc;            /* miniSocEnabled */
    int listening;      /* the link accepts connections */
    int input_dbg;      /* input or debugger on */
    uint32_t now;
    int td_running;     /* mcp_net is inside its teardown */
    uint32_t td_done;   /* when it finishes */
    uint32_t td_len;    /* how long a teardown takes (a fake delay: SELFTEST 5) */
    unsigned starts;    /* how many times SLA_START_LINK ran */
    unsigned stay_ups;
    unsigned teardowns;
    uint32_t waited;    /* ms the handler waited in the last query */
} Sim;

static void sim_apply(Sim *m, uint32_t actions)
{
    if (actions & SLA_START_LINK) {
        m->starts++;
        m->soc = 1;
        m->listening = 1;
        m->td_running = 0;
    }
    if (actions & SLA_TEARDOWN) {
        m->teardowns++;
        m->td_running = 1;
        m->td_done = m->now + m->td_len;
    }
    if (actions & SLA_STAY_UP) {
        m->stay_ups++;
    }
}

static SleepOut sim_event(Sim *m, SleepEvent ev)
{
    SleepIn in;
    SleepOut out;
    in.ev = ev;
    in.now_ms = m->now;
    in.hold_mask = link_hold_mask(m->link, m->now, m->input_dbg);
    in.soc_enabled = m->soc;
    expect(sleep_step(&m->st, &in, &out) == 0, "sleep_step ok");
    sim_apply(m, out.actions);
    return out;
}

/* One millisecond passes: mcp_net finishes a teardown that is due; the 10 s timer is polled. */
static void sim_ms(Sim *m)
{
    m->now++;
    if (m->td_running && m->now >= m->td_done) {
        m->td_running = 0;
        m->soc = 0;
        m->listening = 0;
    }
    (void)sim_event(m, SE_TICK);
}

static void sim_run(Sim *m, uint32_t ms)
{
    uint32_t i;
    for (i = 0; i < ms; i++) {
        sim_ms(m);
    }
}

/* A sleep query. job_at: if non-zero, a bulk job starts that many ms after the query (before step 3 when it is 1 to 3).
 * Returns the reply the handler gives PTM (SR_ALLOW or SR_DENY). */
static SleepReply sim_query(Sim *m, uint32_t job_at)
{
    SleepOut o = sim_event(m, SE_QUERY);
    uint32_t t0 = m->now;
    m->waited = 0;
    if (o.reply != SR_NONE) {
        return o.reply;
    }
    expect((o.actions & (SLA_SIGNAL_NET | SLA_WAIT_300)) == (SLA_SIGNAL_NET | SLA_WAIT_300), "step 2 asks for a signal and a 300 ms wait");
    for (;;) {
        sim_ms(m);
        if (job_at != 0u && m->now - t0 == job_at) {
            m->link->bulk_running = 1;
        }
        if (m->now - t0 == 3u) { /* mcp_net wakes within a few ms */
            (void)sim_event(m, SE_NET_WOKE);
        }
        if ((m->now - t0 >= 3u && !m->td_running && m->st.phase != SL_TEARDOWN) || (m->now - t0) >= 300u ||
            (m->now - t0 >= 3u && !m->td_running && m->teardowns > 0u && !m->soc)) {
            break;
        }
        if (m->now - t0 >= 3u && !m->td_running && m->stay_ups > 0u) {
            break;
        }
    }
    m->waited = m->now - t0;
    o = sim_event(m, SE_STEP4);
    return o.reply;
}

static void sim_init(Sim *m, LinkState *l, uint32_t td_len)
{
    memset(m, 0, sizeof *m);
    sleep_init(&m->st);
    m->link = l;
    m->soc = 1;
    m->listening = 1;
    m->now = 100000u;
    m->td_len = td_len;
}

static LinkState g_ls;

/* N3: a burst of small frames: one pump runs 64 and returns through pump_tail; the rest wait for the next pump. */
static void test_frame_burst(void)
{
    static RFrame fr[80];
    static uint8_t big[16384];
    unsigned i;
    size_t got;
    int n;
    world(1);
    expect(open_role(0, 1u) == 0, "control");
    for (i = 0; i < 70u; i++) {
        expect(mac_feed(&g_m[0], g_s[0].conn, PT_PING, 0, NULL, 0u) == 0, "feed PING");
    }
    expect(session_pump(&g_s[0]) == 0, "one pump");
    got = px_loop_take(g_s[0].conn, big, sizeof big);
    n = mac_parse(&g_m[0], big, got, fr, 80u);
    expect(n == 64, "N3: one pump answers 64 frames and goes on to pump_tail");
    expect(session_pump(&g_s[0]) == 0, "the next pump");
    got = px_loop_take(g_s[0].conn, big, sizeof big);
    n = mac_parse(&g_m[0], big, got, fr, 80u);
    expect(n == 6, "the other 6 follow");
}

static void test_hold_mask(void)
{
    LinkState l;
    uint32_t now = 1000000u;
    memset(&l, 0, sizeof l);
    expect(link_hold_mask(&l, now, 0) == 0u, "no reason");
    expect(link_hold_mask(&l, now, 1) == HOLD_INPUT_DEBUGGER, "input or debugger");
    l.bulk_running = 1;
    expect(link_hold_mask(&l, now, 0) == HOLD_BULK, "bulk job");
    l.bulk_running = 0;
    l.keep_on = 1;
    l.keep_until_ms = now + 1u;
    expect(link_hold_mask(&l, now, 0) == HOLD_KEEP_AWAKE, "keep awake");
    l.keep_until_ms = now;
    expect(link_hold_mask(&l, now, 0) == 0u, "keep awake over");
    l.keep_until_ms = now - 5u;
    expect(link_hold_mask(&l, now, 0) == 0u, "keep awake long over");
    l.control_seen = 1;
    l.control_last_ms = now - 59999u;
    expect(link_hold_mask(&l, now, 0) == HOLD_CONTROL_RECENT, "control within 60 s");
    l.control_last_ms = now - 60000u;
    expect(link_hold_mask(&l, now, 0) == 0u, "control 60 s ago");
    expect(link_hold_mask(NULL, now, 1) == HOLD_INPUT_DEBUGGER, "NULL link");
    /* the clock wraps */
    l.keep_on = 0;
    l.control_last_ms = 0xFFFFFF00u;
    expect(link_hold_mask(&l, 0x000000FFu, 0) == HOLD_CONTROL_RECENT, "wrap-safe");
    /* S1: only the AUTH refreshes the control hold; a control connection that PINGs every 10 s does not keep the console awake */
    world(1);
    expect(open_role(0, 1u) == 0, "control authenticated");
    {
        RFrame f[2];
        int closed = 0;
        unsigned t;
        int n = 0;
        expect(link_hold_mask(&g_c.link, px.now_ms, 0) & HOLD_CONTROL_RECENT, "just authenticated: held");
        for (t = 0; t < 7u; t++) { /* 70 s */
            px.now_ms += 10000u;
            n = xchg(0, PT_PING, NULL, 0, f, 2, &closed);
            expect(n == 1 && f[0].h.type == PT_OK && !closed, "PING answered");
        }
        expect(!(link_hold_mask(&g_c.link, px.now_ms, 0) & HOLD_CONTROL_RECENT), "61 s after AUTH with PINGs every 10 s: no CONTROL_RECENT");
    }
}

static void test_sleep_holds(void)
{
    Sim m;
    uint32_t reasons[4] = { HOLD_INPUT_DEBUGGER, HOLD_BULK, HOLD_KEEP_AWAKE, HOLD_CONTROL_RECENT };
    unsigned i;
    for (i = 0; i < 4u; i++) {
        memset(&g_ls, 0, sizeof g_ls);
        sim_init(&m, &g_ls, 20u);
        m.link->control_seen = 0;
        if (reasons[i] == HOLD_INPUT_DEBUGGER) {
            m.input_dbg = 1;
        } else if (reasons[i] == HOLD_BULK) {
            g_ls.bulk_running = 1;
        } else if (reasons[i] == HOLD_KEEP_AWAKE) {
            g_ls.keep_on = 1;
            g_ls.keep_until_ms = m.now + 1800000u;
        } else {
            g_ls.control_seen = 1;
            g_ls.control_last_ms = m.now - 10u;
        }
        expect(sim_query(&m, 0) == SR_DENY, "a hold reason: deny");
        expect(m.teardowns == 0u && m.soc && m.listening && m.st.phase == SL_IDLE && m.waited == 0u, "nothing torn down, no wait");
        sim_run(&m, 15000u);
        expect(m.starts == 0u && m.listening, "no restart: nothing was stopped");
    }
    /* the same reasons gone: allow, and the link comes back at the wake */
    memset(&g_ls, 0, sizeof g_ls);
    sim_init(&m, &g_ls, 20u);
    expect(sim_query(&m, 0) == SR_ALLOW, "no hold reason, quick teardown: allow");
    expect(m.teardowns == 1u && !m.soc && !m.listening && m.st.phase == SL_ALLOWED && m.waited < 300u, "network is down, under 300 ms");
    sim_run(&m, 15000u);
    expect(m.starts == 0u && !m.listening, "allowed: nothing restarts the link by itself");
    (void)sim_event(&m, SE_WAKE);
    expect(m.starts == 1u && m.listening && m.soc && m.st.phase == SL_IDLE, "wake: the link starts again");
    (void)sim_event(&m, SE_WAKE);
    expect(m.starts == 1u, "a second wake starts nothing");
    /* the control hold lapses after 60 s */
    memset(&g_ls, 0, sizeof g_ls);
    sim_init(&m, &g_ls, 20u);
    g_ls.control_seen = 1;
    g_ls.control_last_ms = m.now;
    expect(sim_query(&m, 0) == SR_DENY, "authenticated just now: deny");
    sim_run(&m, 60001u);
    expect(sim_query(&m, 0) == SR_ALLOW, "60 s later: allow");
    /* nothing running at all: with the network already down, allow without a teardown */
    memset(&g_ls, 0, sizeof g_ls);
    sim_init(&m, &g_ls, 20u);
    m.soc = 0;
    m.listening = 0;
    expect(sim_query(&m, 0) == SR_ALLOW && m.teardowns == 0u && m.st.phase == SL_IDLE, "network already down: allow, no teardown");
    sim_run(&m, 20000u);
    expect(m.starts == 0u, "and nothing starts it");
}

static void test_sleep_slow_and_races(void)
{
    Sim m;
    /* slow teardown: the handler waits 300 ms, finds miniSocEnabled still true, denies; the teardown goes on */
    memset(&g_ls, 0, sizeof g_ls);
    sim_init(&m, &g_ls, 500u);
    expect(sim_query(&m, 0) == SR_DENY, "slow teardown: deny");
    expect(m.waited >= 299u && m.waited <= 301u, "the handler waited 300 ms and no longer");
    expect(m.st.phase == SL_DENIED_TEARDOWN && m.soc && m.teardowns == 1u, "denied in teardown, the teardown goes on");
    sim_run(&m, 250u);
    expect(!m.soc && !m.listening, "the teardown finished");
    (void)sim_event(&m, SE_DENIED);
    expect(m.starts == 1u && m.listening && m.st.phase == SL_IDLE, "the DENIED notification starts the link again");
    sim_run(&m, 12000u);
    expect(m.starts == 1u, "and the timer adds no second start");
    /* a job that starts between steps 1 and 3: the teardown is not done, the job lives, the answer is deny */
    memset(&g_ls, 0, sizeof g_ls);
    sim_init(&m, &g_ls, 20u);
    expect(sim_query(&m, 2u) == SR_DENY, "job between step 1 and 3: deny");
    expect(m.stay_ups == 1u && m.teardowns == 0u && m.soc && m.listening && g_ls.bulk_running, "STAY_UP: link and job untouched");
    expect(m.st.phase == SL_IDLE, "back to idle");
    sim_run(&m, 15000u);
    expect(m.starts == 0u && m.listening, "no restart needed");
    /* a job that starts after step 3 began (the teardown owns the sockets by then): M2-2 S2, step 4 now rechecks the hold and denies
     * (it allowed here before, following miniSocEnabled alone); the 10 s window of step 4a is armed */
    memset(&g_ls, 0, sizeof g_ls);
    sim_init(&m, &g_ls, 20u);
    expect(sim_query(&m, 10u) == SR_DENY, "job after step 3: the teardown already ran, step 4 sees the hold: deny");
    expect(m.teardowns == 1u && m.stay_ups == 0u && m.st.phase == SL_DENIED_TEARDOWN, "teardown ran, the 4a window is armed");
    /* second query during the teardown: still going on -> deny again, the timer keeps its time; later, down -> allow */
    memset(&g_ls, 0, sizeof g_ls);
    sim_init(&m, &g_ls, 600u);
    expect(sim_query(&m, 0) == SR_DENY && m.st.phase == SL_DENIED_TEARDOWN, "first query: deny");
    {
        uint32_t at = m.st.restart_at_ms;
        sim_run(&m, 50u);
        expect(sim_query(&m, 0) == SR_DENY && m.waited == 0u, "second query, teardown still going: deny at once");
        expect(m.st.phase == SL_DENIED_TEARDOWN && m.st.restart_at_ms == at && m.teardowns == 1u, "no second teardown, same restart time");
    }
    sim_run(&m, 300u);
    expect(!m.soc, "the teardown is over");
    expect(sim_query(&m, 0) == SR_ALLOW && m.st.phase == SL_ALLOWED && m.waited == 0u, "third query finds the network down: allow");
    sim_run(&m, 15000u);
    expect(m.starts == 0u && !m.listening, "allowed: the 10 s restart is cancelled");
    (void)sim_event(&m, SE_WAKE);
    expect(m.starts == 1u && m.listening, "wake restarts it");
    /* the system did not sleep after an allow (another module denied): the notification brings the link back */
    memset(&g_ls, 0, sizeof g_ls);
    sim_init(&m, &g_ls, 20u);
    expect(sim_query(&m, 0) == SR_ALLOW, "allow");
    (void)sim_event(&m, SE_DENIED);
    expect(m.starts == 1u && m.listening, "allowed, but the system stayed awake: link restarts");
}

/* S6: mcp_net wakes after step 4 already answered deny: the teardown still runs, and the next query finds it down. */
static void test_sleep_late_wake(void)
{
    Sim m;
    uint32_t t0;
    SleepOut o;
    memset(&g_ls, 0, sizeof g_ls);
    sim_init(&m, &g_ls, 20u);
    t0 = m.now;
    o = sim_event(&m, SE_QUERY);
    expect(o.reply == SR_NONE && (o.actions & SLA_SIGNAL_NET), "query: signal mcp_net");
    sim_run(&m, 300u);
    o = sim_event(&m, SE_STEP4);
    expect(o.reply == SR_DENY && m.soc && m.st.phase == SL_DENIED_TEARDOWN, "mcp_net did not wake in 300 ms: deny");
    sim_run(&m, 100u);
    (void)sim_event(&m, SE_NET_WOKE);
    expect(m.teardowns == 1u && m.st.phase == SL_DENIED_TEARDOWN, "the late wake tears down, the phase stays");
    sim_run(&m, 50u);
    expect(!m.soc, "teardown done");
    expect(sim_query(&m, 0) == SR_ALLOW, "a second query after the teardown: allow");
    /* no second query: the link listens again within 11 s of the first query */
    memset(&g_ls, 0, sizeof g_ls);
    sim_init(&m, &g_ls, 20u);
    t0 = m.now;
    (void)sim_event(&m, SE_QUERY);
    sim_run(&m, 300u);
    (void)sim_event(&m, SE_STEP4);
    sim_run(&m, 100u);
    (void)sim_event(&m, SE_NET_WOKE);
    while (m.starts == 0u && (m.now - t0) < 20000u) {
        sim_ms(&m);
    }
    expect(m.starts == 1u && m.listening && (m.now - t0) <= 11000u, "no second query: START_LINK within 11 s");
    /* a hold reason that appeared meanwhile ends the teardown instead */
    memset(&g_ls, 0, sizeof g_ls);
    sim_init(&m, &g_ls, 20u);
    (void)sim_event(&m, SE_QUERY);
    sim_run(&m, 300u);
    (void)sim_event(&m, SE_STEP4);
    g_ls.bulk_running = 1;
    (void)sim_event(&m, SE_NET_WOKE);
    expect(m.teardowns == 0u && m.stay_ups == 1u && m.st.phase == SL_IDLE, "late wake with a job: stay up");
}

/* M2-2 S2: step 4 is the real recheck. A hold that appears between SE_QUERY (step 1) and SE_STEP4 denies and arms the 10 s window of
 * step 4a; with no hold the same sequence allows. The sim computes the hold itself at every event, so this proves the core rule
 * (on_step4 denies on a hold); that the glue's hold_now() passes the real hold at SE_STEP4 is proven only at H1b-4. */
static void test_sleep_step4_hold(void)
{
    Sim m;
    uint32_t t0;
    SleepOut o;
    memset(&g_ls, 0, sizeof g_ls);
    sim_init(&m, &g_ls, 20u);
    t0 = m.now;
    (void)sim_event(&m, SE_QUERY);
    sim_run(&m, 3u);
    (void)sim_event(&m, SE_NET_WOKE);
    sim_run(&m, 50u);
    expect(!m.soc && m.st.phase == SL_TEARDOWN, "torn down, step 4 not yet asked");
    g_ls.bulk_running = 1; /* a job began after step 3 */
    o = sim_event(&m, SE_STEP4);
    expect(o.reply == SR_DENY && m.st.phase == SL_DENIED_TEARDOWN, "a hold between the query and step 4: deny, the 4a window armed");
    while (m.starts == 0u && (m.now - t0) < 20000u) {
        sim_ms(&m);
    }
    expect(m.starts == 1u && (m.now - t0) >= SLEEP_DENIED_WINDOW_MS && (m.now - t0) <= 11000u, "the link starts again after the 10 s window");
    memset(&g_ls, 0, sizeof g_ls);
    sim_init(&m, &g_ls, 20u);
    (void)sim_event(&m, SE_QUERY);
    sim_run(&m, 3u);
    (void)sim_event(&m, SE_NET_WOKE);
    sim_run(&m, 50u);
    o = sim_event(&m, SE_STEP4);
    expect(o.reply == SR_ALLOW && m.st.phase == SL_ALLOWED, "no hold at step 4: allow, as before");
}

static void test_sleep_deny_no_second_query(void)
{
    Sim m;
    uint32_t t0;
    /* "deny, then no second query": no notification, no query. Listening again within 11 s of the query. */
    memset(&g_ls, 0, sizeof g_ls);
    sim_init(&m, &g_ls, 700u);
    t0 = m.now;
    expect(sim_query(&m, 0) == SR_DENY, "deny in teardown");
    while (m.starts == 0u && (m.now - t0) < 20000u) {
        sim_ms(&m);
    }
    expect(m.listening && (m.now - t0) <= 11000u, "listening again within 11 s of the query");
    expect(m.now - t0 >= SLEEP_DENIED_WINDOW_MS, "not before the 10 s");
    expect(m.starts == 1u && m.soc && m.st.phase == SL_IDLE, "started once");
    sim_run(&m, 30000u);
    expect(m.starts == 1u, "no further start");
    /* the same with a teardown that never finishes inside the window: the start still fires on time */
    memset(&g_ls, 0, sizeof g_ls);
    sim_init(&m, &g_ls, 9000u);
    t0 = m.now;
    expect(sim_query(&m, 0) == SR_DENY, "deny, 9 s teardown");
    while (m.starts == 0u && (m.now - t0) < 20000u) {
        sim_ms(&m);
    }
    expect(m.starts == 1u && (m.now - t0) <= 11000u, "START_LINK within 11 s");
    /* the 32-bit clock wrapping inside the window */
    memset(&g_ls, 0, sizeof g_ls);
    sim_init(&m, &g_ls, 700u);
    m.now = 0xFFFFFFFFu - 4000u;
    t0 = m.now;
    expect(sim_query(&m, 0) == SR_DENY, "deny near the wrap");
    while (m.starts == 0u && (uint32_t)(m.now - t0) < 20000u) {
        sim_ms(&m);
    }
    expect(m.starts == 1u && (uint32_t)(m.now - t0) <= 11000u, "restart across the wrap");
}

static void test_sleep_edges(void)
{
    SleepState st;
    SleepIn in;
    SleepOut out;
    Sim m;
    sleep_init(&st);
    memset(&in, 0, sizeof in);
    in.ev = SE_QUERY;
    expect(sleep_step(NULL, &in, &out) == -1 && out.reply == SR_NONE, "NULL state");
    expect(sleep_step(&st, NULL, &out) == -1, "NULL input");
    expect(sleep_step(&st, &in, NULL) == -1, "NULL output");
    in.ev = (SleepEvent)0;
    expect(sleep_step(&st, &in, &out) == -1 && out.actions == 0u, "event 0");
    in.ev = (SleepEvent)99;
    expect(sleep_step(&st, &in, &out) == -1, "event 99");
    /* noise events in idle do nothing */
    memset(&g_ls, 0, sizeof g_ls);
    sim_init(&m, &g_ls, 20u);
    (void)sim_event(&m, SE_DENIED);
    (void)sim_event(&m, SE_NET_WOKE);
    (void)sim_event(&m, SE_TICK);
    (void)sim_event(&m, SE_WAKE);
    expect(m.starts == 0u && m.teardowns == 0u && m.st.phase == SL_IDLE, "stray events in idle do nothing");
    /* STEP4 with the network still up and no teardown: deny */
    expect(sim_event(&m, SE_STEP4).reply == SR_DENY, "STEP4 with the network up: deny");
}

int main(void)
{
    test_wrong_key_and_frames();
    test_roles_and_connections();
    test_preauth_eviction();
    test_busy_reply_bytes();
    test_pairing();
    test_pair_replaces();
    test_link_commands();
    test_arm_model();
    test_roles_for_commands();
    test_hold_mask();
    test_frame_burst();
    test_sleep_holds();
    test_sleep_slow_and_races();
    test_sleep_late_wake();
    test_sleep_step4_hold();
    test_sleep_deny_no_second_query();
    test_sleep_edges();
    if (g_failed != 0) {
        printf("test_link: %d FAILED of %lu checks\n", g_failed, g_checks);
        return 1;
    }
    printf("test_link: %lu checks ok\n", g_checks);
    return 0;
}

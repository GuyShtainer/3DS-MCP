/* SPDX-License-Identifier: GPL-3.0-or-later
 * The fake console end to end: start the fakeconsole binary as a child with --port 0, read the port it prints, and do
 * HELLO, auth, PING, STATUS and SHOT against it over a real loopback TCP socket, then the strip, split and BAD_FB
 * variants. Usage: test_fakeconsole <path of the fakeconsole binary>. Exit 1 on a failure, 77 when it cannot start the
 * child (the test did not run).
 */
#include <stdio.h>
#include <time.h>
#include <stdlib.h>
#include <string.h>

#include "testmac.h"
#include "../src/core/cmd_fs.h"
#include "../src/core/cmd_shot.h"

#ifdef _WIN32
#define POPEN _popen
#define PCLOSE _pclose
#else
#define POPEN popen
#define PCLOSE pclose
#endif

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

static const char *KEY_HEX = "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f";

static FILE *start(const char *bin, const char *opts, unsigned *port)
{
    char cmd[600];
    char line[128];
    FILE *p;
    size_t i;
    char inner[560];
    snprintf(inner, sizeof inner, "\"%s\" --port 0 --once --idle-s 20 --key-hex %s %s 2>&1", bin, KEY_HEX, opts);
#ifdef _WIN32
    for (i = 0; inner[i] != '\0' && inner[i] != ' '; i++) {
        if (inner[i] == '/') {
            inner[i] = '\\';
        }
    }
    snprintf(cmd, sizeof cmd, "\"%s\"", inner); /* cmd.exe /c strips one outer pair of quotes */
#else
    (void)i;
    snprintf(cmd, sizeof cmd, "%s", inner);
#endif
    p = POPEN(cmd, "r");
    if (p == NULL) {
        return NULL;
    }
    if (fgets(line, sizeof line, p) == NULL || sscanf(line, "port %u", port) != 1 || *port == 0u) {
        (void)PCLOSE(p);
        return NULL;
    }
    return p;
}

/* Read exactly n bytes with a 10 s patience. */
static void dump_child(FILE *p)
{
    char line[256];
    int n = 0;
    while (n++ < 40 && fgets(line, sizeof line, p) != NULL) {
        printf("child: %s", line);
    }
}

static int recv_n(PxSock s, uint8_t *b, size_t n)
{
    size_t got = 0;
    while (got < n) {
        long r;
        if (px_wait_readable(s, 10000u) != 1) {
            return -1;
        }
        r = px_sock_recv(s, b + got, n - got);
        if (r <= 0) {
            return -1;
        }
        got += (size_t)r;
    }
    return 0;
}

/* One console frame, whole (header, payload, tag when keyed), into buf; parsed into f. 0 or -1. */
static int recv_frame(PxSock s, MacSide *m, uint8_t *buf, size_t cap, RFrame *f)
{
    ProtoHeader hh;
    size_t total;
    size_t used = 0;
    if (cap < 16u || recv_n(s, buf, 16u) != 0 || proto_header_decode(buf, &hh) != PROTO_OK) {
        return -1;
    }
    total = proto_frame_size(&hh, m->keyed); /* the tag is there or not by frame type (PROTOCOL.md section 2) */
    if (total < 16u || total > cap) {
        return -1;
    }
    if (recv_n(s, buf + 16, total - 16u) != 0) {
        return -1;
    }
    if (proto_decode(buf, total, PROTO_DIR_CONSOLE, m->keyed ? m->key : NULL, &m->rx, &f->h, &f->p, &used) != PROTO_OK) {
        return -1;
    }
    return 0;
}

static int send_frame(PxSock s, MacSide *m, uint8_t type, uint16_t flags, const uint8_t *p, size_t n)
{
    uint8_t buf[PROTO_MAX_FRAME];
    size_t w = mac_encode(m, buf, sizeof buf, type, flags, p, n);
    return (w != 0u && px_sock_send(s, buf, w) == (long)w) ? 0 : -1;
}

static uint8_t g_fb[1u << 16];

static unsigned g_hello_build; /* the HELLO_R of the last handshake: build (offset 1) and capability bits (offset 11) */
static uint32_t g_hello_caps;

static int handshake_role(PxSock s, MacSide *m, int *paired, uint8_t role)
{
    RFrame f;
    uint8_t hello = (uint8_t)PROTO_VERSION;
    uint8_t auth[49];
    uint8_t k[32];
    uint8_t mac[32];
    HmacCtx c;
    tm_key(k);
    if (send_frame(s, m, PT_HELLO, 0, &hello, 1) != 0 || recv_frame(s, m, g_fb, sizeof g_fb, &f) != 0 ||
        f.h.type != PT_HELLO_R || f.h.len != 31u) {
        return -1;
    }
    *paired = (rd_u16(f.p + 9) & MCP_SF_PAIRED) != 0u;
    g_hello_build = rd_u16(f.p + 1);
    g_hello_caps = rd_u32(f.p + 11);
    auth[0] = role;
    memcpy(auth + 1, TM_NM, 16u);
    (void)hmac_init(&c, k, 32u);
    (void)hmac_update(&c, (const uint8_t *)"M3-auth-v1", 10u);
    (void)hmac_update(&c, f.p + 15, 16u);
    (void)hmac_update(&c, TM_NM, 16u);
    (void)hmac_update(&c, auth, 1u);
    (void)hmac_final(&c, mac);
    memcpy(auth + 17, mac, 32u);
    {
        uint8_t nc[16];
        memcpy(nc, f.p + 15, 16u);
        if (send_frame(s, m, PT_AUTH, 0, auth, sizeof auth) != 0 || recv_frame(s, m, g_fb, sizeof g_fb, &f) != 0 ||
            f.h.type != PT_AUTH_R) {
            return -1;
        }
        (void)hmac_init(&c, k, 32u);
        (void)hmac_update(&c, (const uint8_t *)"M3-sess-v1", 10u);
        (void)hmac_update(&c, nc, 16u);
        (void)hmac_update(&c, TM_NM, 16u);
        (void)hmac_final(&c, m->key);
        m->keyed = 1;
    }
    return 0;
}

static int handshake(PxSock s, MacSide *m, int *paired)
{
    return handshake_role(s, m, paired, 1u);
}

typedef struct {
    int err;
    unsigned nscreens;
    uint8_t flags0;
    size_t data;
    uint16_t end_flags;
    int ended;
} ShotOut;

static ShotOut shoot(PxSock s, MacSide *m, unsigned scr, uint16_t flags)
{
    ShotOut o;
    RFrame f;
    uint8_t req[4];
    static uint8_t buf[PROTO_MAX_FRAME];
    memset(&o, 0, sizeof o);
    req[0] = (uint8_t)scr; req[1] = 0; req[2] = 0; req[3] = 1;
    if (send_frame(s, m, CMD_T_SHOT, flags, req, 4) != 0 || recv_frame(s, m, buf, sizeof buf, &f) != 0) {
        o.err = -1;
        return o;
    }
    if (f.h.type == PT_ERR) {
        o.err = (int)rd_u16(f.p);
        return o;
    }
    o.nscreens = f.h.len / SHOT_HDR_LEN;
    o.flags0 = f.p[8];
    for (;;) {
        if (recv_frame(s, m, buf, sizeof buf, &f) != 0) {
            o.err = -2;
            return o;
        }
        if (f.h.type == PT_DATA) {
            o.data += f.h.len;
        } else if (f.h.type == PT_END) {
            o.end_flags = f.h.flags;
            o.ended = (rd_u64(f.p) == o.data);
            return o;
        } else {
            o.err = -3;
            return o;
        }
    }
}

static void run_variant(const char *bin, const char *opts, unsigned scr, uint16_t flags, int want_err, size_t want_data,
                        uint8_t want_flag, const char *what)
{
    unsigned port = 0;
    FILE *p = start(bin, opts, &port);
    PxSock s;
    MacSide m;
    int paired = 0;
    ShotOut o;
    if (p == NULL) {
        printf("test_fakeconsole: cannot start %s\n", bin);
        exit(77);
    }
    s = px_connect(port);
    expect(s != PX_NOSOCK, what);
    if (s == PX_NOSOCK) {
        (void)PCLOSE(p);
        return;
    }
    mac_init(&m);
    expect(handshake(s, &m, &paired) == 0 && paired, "handshake with the fake");
    o = shoot(s, &m, scr, flags);
    expect(o.err == want_err, what);
    if (g_failed != 0) {
        px_close(s);
        dump_child(p);
        (void)PCLOSE(p);
        return;
    }
    if (want_err == 0) {
        expect(o.data == want_data && o.ended && (o.flags0 & want_flag) == want_flag, what);
    }
    px_close(s);
    (void)PCLOSE(p);
}

/* S3: --reboot-fails: the reset call returns an error. The fake keeps listening (the glue brings the link back), the
 * boot count is unchanged, and a second connection works. */
static void test_reboot_fails(const char *bin)
{
    unsigned port = 0;
    FILE *p = start(bin, "--max-conns 2 --reboot-fails", &port);
    PxSock s;
    MacSide m;
    RFrame f;
    int paired = 0;
    uint8_t pl[17];
    static uint8_t buf[PROTO_MAX_FRAME];
    if (p == NULL) {
        printf("test_fakeconsole: cannot start %s\n", bin);
        exit(77);
    }
    s = px_connect(port);
    mac_init(&m);
    expect(s != PX_NOSOCK && handshake(s, &m, &paired) == 0, "S3: first connection");
    memset(pl, 0x5A, 16u);
    wr_u32(pl, 7u);
    wr_u32(pl + 4, 0u);
    pl[16] = 1; /* force */
    expect(send_frame(s, &m, CMD_T_REBOOT, 0, pl, sizeof pl) == 0 && recv_frame(s, &m, buf, sizeof buf, &f) == 0 &&
               f.h.type == PT_OK, "S3: REBOOT answers OK");
    px_close(s);
    s = px_connect(port);
    mac_init(&m);
    expect(s != PX_NOSOCK && handshake(s, &m, &paired) == 0, "S3: the fake still listens, a new connection works");
    expect(send_frame(s, &m, PT_STATUS, 0, NULL, 0) == 0 && recv_frame(s, &m, buf, sizeof buf, &f) == 0 &&
               f.h.type == PT_OK && f.h.len == CMD_STATUS_LEN && rd_u32(f.p + 26) == 7u,
           "S3: STATUS gives the same boot count (the reset failed)");
    px_close(s);
    if (g_failed != 0) {
        dump_child(p);
    }
    (void)PCLOSE(p);
}

/* REBOOT flags 2 (power off): HELLO has capability bit 21, the request answers OK, then nothing answers and the fake ends. */
static void test_power_off(const char *bin)
{
    unsigned port = 0;
    FILE *p = start(bin, "--max-conns 2", &port);
    PxSock s;
    MacSide m;
    RFrame f;
    int paired = 0;
    uint8_t pl[17];
    uint8_t d[16];
    static uint8_t buf[PROTO_MAX_FRAME];
    if (p == NULL) {
        printf("test_fakeconsole: cannot start %s\n", bin);
        exit(77);
    }
    s = px_connect(port);
    mac_init(&m);
    expect(s != PX_NOSOCK && handshake(s, &m, &paired) == 0, "power off: connection");
    expect((g_hello_caps & (1u << 21)) != 0u, "power off: HELLO_R sets capability bit 21");
    memset(pl, 0x5A, 16u);
    wr_u32(pl, 7u);
    wr_u32(pl + 4, 0u);
    pl[16] = 2;
    expect(send_frame(s, &m, CMD_T_REBOOT, 0, pl, sizeof pl) == 0 && recv_frame(s, &m, buf, sizeof buf, &f) == 0 &&
               f.h.type == PT_OK, "power off: REBOOT flags 2 answers OK");
    if (px_wait_readable(s, 10000u) == 1) {
        (void)px_sock_recv(s, d, sizeof d); /* the old link closes */
    }
    px_close(s);
    plat_sleep_ms(1000u); /* the link closes right after OK, before the call: let the fake act, or a restart would pass too */
    s = px_connect(port);
    mac_init(&m);
    expect(s == PX_NOSOCK || handshake(s, &m, &paired) != 0, "power off: nothing answers afterwards");
    if (s != PX_NOSOCK) {
        px_close(s);
    }
    if (g_failed != 0) {
        dump_child(p);
    }
    expect(PCLOSE(p) == 0, "power off: the fake ended with exit code 0");
}

/* M5-1: the arming switches. STATUS bytes 110 and 111 from --arm-hand, --arm-byte-*, and the cut of --status-len. */
static void arm_status(const char *bin, const char *opts, size_t *len, int *b110, int *b111)
{
    unsigned port = 0;
    FILE *p = start(bin, opts, &port);
    PxSock s;
    MacSide m;
    RFrame f;
    int paired = 0;
    static uint8_t buf[PROTO_MAX_FRAME];
    *len = 0;
    *b110 = -1;
    *b111 = -1;
    if (p == NULL) {
        printf("test_fakeconsole: cannot start %s\n", bin);
        exit(77);
    }
    s = px_connect(port);
    mac_init(&m);
    if (s != PX_NOSOCK && handshake(s, &m, &paired) == 0 && send_frame(s, &m, PT_STATUS, 0, NULL, 0) == 0 &&
        recv_frame(s, &m, buf, sizeof buf, &f) == 0 && f.h.type == PT_OK) {
        *len = f.h.len;
        *b110 = (f.h.len > 110u) ? (int)f.p[110] : -2;
        *b111 = (f.h.len > 111u) ? (int)f.p[111] : -2;
    }
    px_close(s);
    (void)PCLOSE(p);
}

static void test_arm_switches(const char *bin)
{
    size_t len;
    int b110, b111;
    arm_status(bin, "--arm", &len, &b110, &b111);
    expect(len == CMD_STATUS_LEN && b110 == 0 && b111 == 0, "M5-1: --arm alone: both services off (0)");
    arm_status(bin, "--arm --arm-hand 1", &len, &b110, &b111);
    expect(b110 == 1 && b111 == 0, "M5-1: --arm-hand 1: input by hand (1)");
    arm_status(bin, "--arm --arm-hand 3", &len, &b110, &b111);
    expect(b110 == 1 && b111 == 1, "M5-1: --arm-hand 3: both by hand");
    arm_status(bin, "--arm --arm-byte-input 255 --arm-byte-debugger 7", &len, &b110, &b111);
    expect(b110 == 255 && b111 == 7, "M5-1: --arm-byte-*: the forced values, 0xFF and out of range");
    arm_status(bin, "--arm --arm-byte-input 0 --arm-hand 3", &len, &b110, &b111);
    expect(b110 == 0 && b111 == 1, "M5-1: --arm-byte-input 0 overrides the model, the other stays");
    arm_status(bin, "--arm --arm-hand 3 --status-len 110", &len, &b110, &b111);
    expect(len == 110u && b110 == -2 && b111 == -2, "M5-1: --status-len 110: neither byte carried");
    arm_status(bin, "--arm --arm-hand 3 --status-len 111", &len, &b110, &b111);
    expect(len == 111u && b110 == 1 && b111 == -2, "M5-1: --status-len 111: byte 110 carried, 111 not");
    arm_status(bin, "", &len, &b110, &b111);
    expect(len == CMD_STATUS_LEN && b110 == 255 && b111 == 255, "M5-1: no --arm: both read 0xFF");
}

#ifdef MCP_RADIO
/* ---- WO-1 S4, S5, S6: the --radio switches, end to end. One RADIO_OFF of `secs` seconds on a fresh fake, then the reconnect after it. ---- */
typedef struct {
    int started;
    uint8_t type;       /* the answer to RADIO_OFF: PT_OK or PT_ERR */
    unsigned err;       /* PT_ERR: the code */
    uint32_t detail;    /* PT_ERR: the detail */
    int cut;            /* the connection was closed after the answer (an OK carries `post`) */
    int back;           /* a new connection was made and STATUS read after the off */
    uint8_t b130, b131;
    uint32_t b132, boot;
} RadioRun;

static unsigned g_reconnect_wait_ms; /* S4: the client waits this long after the off's OK before it tries again */
static unsigned g_off_rounds = 1u;    /* R6: how many offs in a row on the same fake */

static int status_bytes(PxSock s, MacSide *m, RadioRun *r)
{
    RFrame f;
    static uint8_t buf[PROTO_MAX_FRAME];
    if (send_frame(s, m, PT_STATUS, 0, NULL, 0) != 0 || recv_frame(s, m, buf, sizeof buf, &f) != 0 || f.h.type != PT_OK || f.h.len < 136u) {
        return -1;
    }
    r->boot = rd_u32(f.p + 26);
    r->b130 = f.p[130];
    r->b131 = f.p[131];
    r->b132 = rd_u32(f.p + 132);
    return 0;
}

static void radio_run(const char *bin, const char *opts, uint32_t secs, RadioRun *r)
{
    unsigned port = 0;
    char o[300];
    FILE *p;
    PxSock s;
    MacSide m;
    RFrame f;
    int paired = 0;
    uint8_t pl[20];
    uint8_t b1[16];
    unsigned k;
    unsigned round;
    time_t t0;
    static uint8_t buf[PROTO_MAX_FRAME];
    memset(r, 0, sizeof *r);
    snprintf(o, sizeof o, "--radio --max-conns 4 %s", opts);
    p = start(bin, o, &port);
    if (p == NULL) {
        printf("test_fakeconsole: cannot start %s\n", bin);
        exit(77);
    }
    r->started = 1;
    s = px_connect(port);
    mac_init(&m);
    if (s == PX_NOSOCK || handshake(s, &m, &paired) != 0) {
        (void)PCLOSE(p);
        return;
    }
    for (round = 0; round < g_off_rounds; round++) {
        r->back = 0;
        memset(pl, 0, 16u);
        wr_u32(pl, 7u);
        wr_u32(pl + 8, 0x51525354u + secs + round);
        wr_u32(pl + 12, 0xC0DE0001u);
        wr_u32(pl + 16, secs);
        if (send_frame(s, &m, CMD_T_RADIO_OFF, 0, pl, 20u) != 0 || recv_frame(s, &m, buf, sizeof buf, &f) != 0) {
            px_close(s);
            (void)PCLOSE(p);
            return;
        }
        r->type = f.h.type;
        if (f.h.type == PT_ERR && f.h.len == 6u) {
            r->err = rd_u16(f.p);
            r->detail = rd_u32(f.p + 2);
            r->back = (status_bytes(s, &m, r) == 0); /* a refusal keeps the connection */
            px_close(s);
            (void)PCLOSE(p);
            return;
        }
        if (px_wait_readable(s, 10000u) == 1) {
            long n = px_sock_recv(s, b1, sizeof b1);
            r->cut = (n <= 0);
        }
        px_close(s);
        if (g_reconnect_wait_ms != 0u) {
            plat_sleep_ms(g_reconnect_wait_ms);
        }
        t0 = time(NULL);
        for (k = 0; k < 1500u && !r->back && time(NULL) - t0 < 45; k++) { /* up to 30 s (45 s wall cap: a refused connect takes 2 s on Windows): the listener is back only at the end of the off */
            s = px_connect(port);
            if (s != PX_NOSOCK) {
                mac_init(&m);
                if (handshake(s, &m, &paired) == 0 && status_bytes(s, &m, r) == 0) {
                    r->back = 1;
                } else {
                    px_close(s);
                }
            }
            if (!r->back) {
                plat_sleep_ms(20u);
            }
        }
        if (!r->back) {
            break;
        }
        if (round + 1u < g_off_rounds) { /* the next round starts on a fresh connection */
            px_close(s);
            s = px_connect(port);
            mac_init(&m);
            if (s == PX_NOSOCK || handshake(s, &m, &paired) != 0) {
                (void)PCLOSE(p);
                return;
            }
        }
    }
    if (r->back) {
        px_close(s);
    }
    (void)PCLOSE(p);
}

static void test_radio_switches(const char *bin)
{
    RadioRun r, now;
    radio_run(bin, "--fake-clock 10", 10u, &now);
    expect(now.type == PT_OK && now.cut && now.back && now.b130 == 1u && now.b131 == 1u && now.b132 >= 9000u,
           "S6: --radio alone: OK, the connection closes, the listener is back at the end: byte 130 = 1, 131 = 1, off_ms about the off");
    expect(now.back && now.boot == 7u && now.b130 == 1u && now.b131 == 1u, "S5: the first connection that gets in already sees the end of the off (a 3 s ASSOC lies before it; no connection during ON_CONFIRM, ASSOC or SETTLE)");
    radio_run(bin, "--fake-clock 10 --radio-land late", 10u, &r);
    expect(r.type == PT_OK && r.back && r.b130 == 1u && r.b131 == 1u && r.b132 + 1000u <= now.b132, "S6: --radio-land late: the byte falls about 2 s after the call: a shorter off_ms than 'now'");
    radio_run(bin, "--fake-clock 10 --radio-land never", 10u, &r);
    expect(r.type == PT_OK && r.back && r.b130 == 4u && r.b131 == 0u && r.b132 == 0u, "S6: --radio-land never: reason 4, no off confirmed, off_ms 0");
    radio_run(bin, "--fake-clock 10 --radio-hand-on-after 3", 20u, &r);
    expect(r.type == PT_OK && r.back && r.b130 == 2u && r.b131 == 1u, "S6: --radio-hand-on-after 3: reason 2 (the user turned it on), the off was confirmed");
    radio_run(bin, "--fake-clock 10 --radio-net-held", 10u, &r);
    expect(r.type == PT_OK && r.back && r.b130 == 7u && r.b131 == 0u, "S6: --radio-net-held: byte 130 = 7, nothing confirmed");
    radio_run(bin, "--fake-clock 10 --radio-park-timeout", 10u, &r);
    expect(r.type == PT_OK && r.back && r.b130 == 8u && r.b131 == 0u, "S6: --radio-park-timeout: byte 130 = 8");
    radio_run(bin, "--fake-clock 10 --radio-note-fail", 10u, &r);
    expect(r.type == PT_ERR && r.err == MCP_E_IO && r.back && r.b130 == 9u, "S6: --radio-note-fail: ERR IO, the connection stays, byte 130 = 9");
    radio_run(bin, "--fake-clock 10 --arm --radio-by-hand input", 10u, &r);
    expect(r.type == PT_ERR && r.err == MCP_E_BUSY && r.detail == 0x1D03u, "S6: --radio-by-hand input: BUSY 0x1D03");
    radio_run(bin, "--fake-clock 10 --arm --radio-by-hand debugger", 10u, &r);
    expect(r.type == PT_ERR && r.err == MCP_E_BUSY && r.detail == 0x1D03u, "S6: --radio-by-hand debugger: BUSY 0x1D03");
    radio_run(bin, "--fake-clock 10 --radio-forced", 10u, &r);
    expect(r.type == PT_ERR && r.err == MCP_E_BUSY && r.detail == 0x1D05u, "S6: --radio-forced: BUSY 0x1D05");
    radio_run(bin, "--fake-clock 10 --radio-reboot-after 3", 30u, &r);
    expect(r.type == PT_OK && r.back && r.boot == 8u && r.b130 == 5u && r.b131 == 0u && r.b132 == 0xFFFFFFFFu, "S6/N2: --radio-reboot-after 3: boot count 8, reason 5, this boot's count 0 and no length");
    radio_run(bin, "--fake-clock 10 --radio-on-fail 1", 10u, &r);
    expect(r.type == PT_OK && r.back && r.b130 == 1u && r.b132 >= 20000u, "S6: --radio-on-fail 1: the first on call fails, the retry brings it back 15 s later: a longer off_ms");
    g_reconnect_wait_ms = 2000u; /* the off is over at once in real time (--fake-clock: plat_sleep_ms only moves the fake clock), so the fake's 4 s idle count starts at once:
                                  * the client must come back inside it (a Mac with 5000 here found the fake gone) and still outside the 50 ms accept window.
                                  * --idle-s 4: the old rule (idle counted during the off) exits the fake after 4 s of fake loop waits, before the off ends; the fix counts from its end. */
    radio_run(bin, "--idle-s 4 --fake-clock 5", 20u, &r);
    g_reconnect_wait_ms = 0u;
    expect(r.type == PT_OK && r.back && r.b130 == 1u, "S4: an off longer than --idle-s: the fake is still there when the off ends (idle counts from its end)");
    g_off_rounds = 2u; /* R6: a second off after a scripted reboot gets its scripted reboot again */
    radio_run(bin, "--fake-clock 10 --max-conns 8 --radio-reboot-after 3", 30u, &r);
    g_off_rounds = 1u;
    expect(r.type == PT_OK && r.back && r.boot == 9u && r.b130 == 5u, "R6: --radio-reboot-after: the second off after the reboot reboots again (boot count 9, reason 5)");
}
#endif

/* N5 and S5: several connections at once. Control and bulk side by side; a second control replaces the first. */
static void test_many_connections(const char *bin)
{
    unsigned port = 0;
    FILE *p = start(bin, "--max-conns 3", &port);
    PxSock a;
    PxSock b;
    PxSock c;
    MacSide ma;
    MacSide mb;
    MacSide mc;
    RFrame f;
    int paired = 0;
    static uint8_t buf[PROTO_MAX_FRAME];
    if (p == NULL) {
        printf("test_fakeconsole: cannot start %s\n", bin);
        exit(77);
    }
    a = px_connect(port);
    mac_init(&ma);
    expect(a != PX_NOSOCK && handshake_role(a, &ma, &paired, 1u) == 0, "N5: control connected");
    b = px_connect(port);
    mac_init(&mb);
    expect(b != PX_NOSOCK && handshake_role(b, &mb, &paired, 2u) == 0, "N5: bulk connected while control is open");
    expect(send_frame(a, &ma, PT_PING, 0, NULL, 0) == 0 && recv_frame(a, &ma, buf, sizeof buf, &f) == 0 && f.h.type == PT_OK,
           "N5: control still works");
    expect(send_frame(b, &mb, PT_PING, 0, NULL, 0) == 0 && recv_frame(b, &mb, buf, sizeof buf, &f) == 0 && f.h.type == PT_OK,
           "N5: bulk works");
    c = px_connect(port);
    mac_init(&mc);
    expect(c != PX_NOSOCK && handshake_role(c, &mc, &paired, 1u) == 0, "S5: a second control authenticates and is admitted");
    expect(send_frame(c, &mc, PT_PING, 0, NULL, 0) == 0 && recv_frame(c, &mc, buf, sizeof buf, &f) == 0 && f.h.type == PT_OK,
           "S5: the new control works");
    expect(send_frame(a, &ma, PT_PING, 0, NULL, 0) != 0 || recv_frame(a, &ma, buf, sizeof buf, &f) != 0,
           "S5: the replaced control was closed");
    px_close(a);
    px_close(b);
    px_close(c);
    if (g_failed != 0) {
        dump_child(p);
    }
    (void)PCLOSE(p);
}

/* --- M6a: --fs-drop-at. An upload of 5 MiB is cut by the fake after 3 MiB of DATA; the part file stays and a resume on a new
 * connection finishes the file (WRITE_END is OK only when the console's SHA-256 of the whole file matches the declared one). */
static uint8_t dpat(uint64_t k)
{
    uint32_t x = (uint32_t)k * 2654435761u + 12345u;
    x ^= x >> 15;
    x *= 2246822519u;
    return (uint8_t)(x >> 24);
}

static unsigned g_opn;
static size_t op_pl(uint8_t *pl, const char *path)
{
    size_t n = strlen(path);
    memset(pl, 0, 16u);
    wr_u32(pl, 7u);
    wr_u32(pl + 8, ++g_opn);
    wr_u32(pl + 12, 0xC0DE0000u + g_opn);
    wr_u16(pl + 16, (uint16_t)n);
    memcpy(pl + 18, path, n);
    return 18u + n;
}

static void test_fs_drop(const char *bin)
{
    const uint64_t size = 5u * 1024u * 1024u;
    unsigned port = 0;
    FILE *p = start(bin, "--max-conns 2 --fs-drop-at 3145728", &port);
    PxSock s;
    MacSide m;
    RFrame f;
    int paired = 0;
    uint8_t pl[400];
    uint8_t chunk[16384];
    static uint8_t buf[PROTO_MAX_FRAME];
    uint8_t sha[32];
    uint64_t off, n_resume = 0;
    size_t k, w;
    Sha256Ctx c;
    if (p == NULL) {
        printf("test_fakeconsole: cannot start %s\n", bin);
        exit(77);
    }
    sha256_init(&c);
    for (off = 0; off < size; off += sizeof chunk) {
        for (k = 0; k < sizeof chunk; k++) {
            chunk[k] = dpat(off + k);
        }
        (void)sha256_update(&c, chunk, sizeof chunk);
    }
    (void)sha256_final(&c, sha);
    s = px_connect(port);
    mac_init(&m);
    expect(s != PX_NOSOCK && handshake_role(s, &m, &paired, 2u) == 0, "drop-at: bulk connected");
    w = op_pl(pl, "/3ds");
    expect(send_frame(s, &m, CMD_T_FS_MKDIR, 0, pl, w) == 0 && recv_frame(s, &m, buf, sizeof buf, &f) == 0 && f.h.type == PT_OK,
           "drop-at: MKDIR /3ds");
    w = op_pl(pl, "/3ds/dr.bin");
    wr_u64(pl + w, size);
    memcpy(pl + w + 8, sha, 32u);
    expect(send_frame(s, &m, CMD_T_FS_WRITE_BEGIN, 0, pl, w + 40u) == 0 && recv_frame(s, &m, buf, sizeof buf, &f) == 0 &&
               f.h.type == PT_OK && f.h.len == 40u && rd_u64(f.p) == 0u,
           "drop-at: WRITE_BEGIN OK, N = 0");
    for (off = 0; off < 3145728u + 65536u; off += sizeof chunk) {
        for (k = 0; k < sizeof chunk; k++) {
            chunk[k] = dpat(off + k);
        }
        if (send_frame(s, &m, PT_DATA, 0, chunk, sizeof chunk) != 0) {
            break; /* the fake already cut the connection */
        }
    }
    {
        uint8_t b1[16];
        long r = -1;
        if (px_wait_readable(s, 10000u) == 1) {
            r = px_sock_recv(s, b1, sizeof b1);
        }
        expect(r <= 0, "drop-at: the fake closed the connection after 3 MiB");
    }
    px_close(s);
    s = px_connect(port);
    mac_init(&m);
    expect(s != PX_NOSOCK && handshake_role(s, &m, &paired, 2u) == 0, "drop-at: new bulk connection");
    w = op_pl(pl, "/3ds/dr.bin");
    wr_u64(pl + w, size);
    memcpy(pl + w + 8, sha, 32u);
    if (send_frame(s, &m, CMD_T_FS_WRITE_BEGIN, FS_FLAG_RESUME, pl, w + 40u) == 0 && recv_frame(s, &m, buf, sizeof buf, &f) == 0 &&
        f.h.type == PT_OK && f.h.len == 40u) {
        n_resume = rd_u64(f.p);
    }
    expect(n_resume > 0u && n_resume < size && n_resume % (1024u * 1024u) == 0u, "drop-at: the part file was kept, resume N > 0");
    for (off = n_resume; off < size; off += sizeof chunk) {
        for (k = 0; k < sizeof chunk; k++) {
            chunk[k] = dpat(off + k);
        }
        if (send_frame(s, &m, PT_DATA, 0, chunk, sizeof chunk) != 0) {
            break;
        }
    }
    expect(send_frame(s, &m, CMD_T_FS_WRITE_END, 0, NULL, 0u) == 0 && recv_frame(s, &m, buf, sizeof buf, &f) == 0 &&
               f.h.type == PT_OK,
           "drop-at: WRITE_END OK after the resume (the SHA-256 of the whole file matched)");
    px_close(s);
    if (g_failed != 0) {
        dump_child(p);
    }
    (void)PCLOSE(p);
}

/* ---- AU2b: the update trial on the second binary (fakeconsole_au). Each scenario starts the fake with a fast clock
 * (--fake-clock 20: 5 ms of waiting is 100 ms of the console's time; the console's 60 s idle limit and 5 s auth limit run on that clock, so a wait is kept alive with PINGs), stages a module image over the real
 * socket, applies it (0x52), reboots (0x19), reconnects and reads the console back. The trial machinery is the real
 * src/core/trial.c; the fake only models the boot, the build number of a hash and the timer. ---- */
#define AU_IMG 0xE00u /* a module-sized image: above UPD_TINY (0xC00), a multiple of UPD_MEDIA */
#define AU_STATUS_LEN 154u
#define AU_T_APPLY 0x52u
#define AU_T_COMMIT 0x53u

static const char *g_au_bin;
static unsigned g_au_k = 4u; /* --fake-clock of the next au_open: 4 for the scenarios that do not wait, 20 for the ones that wait out a timer */

typedef struct {
    FILE *p;
    unsigned port;
    PxSock c; /* control */
    PxSock b; /* bulk */
    MacSide mc;
    MacSide mb;
    uint8_t img[AU_IMG];
    uint8_t sha[32];
} AuLink;

static const uint8_t AU_KEY[8] = { 0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88 };

static int au_exit_code(int st)
{
#ifdef _WIN32
    return st;
#else
    return (st >= 0 && (st & 0x7F) == 0) ? ((st >> 8) & 0xFF) : 1000;
#endif
}

static void au_mkimg(AuLink *a)
{
    size_t k;
    Sha256Ctx c;
    for (k = 0; k < AU_IMG; k++) {
        a->img[k] = (uint8_t)(k * 7u + 3u);
    }
    memcpy(a->img + 0x100, "NCCH", 4u);
    wr_u32(a->img + 0x104, AU_IMG / 0x200u);
    memset(a->img + 0x200, 0, 8u);
    memcpy(a->img + 0x200, "rosalina", 8u);
    sha256_init(&c);
    (void)sha256_update(&c, a->img, AU_IMG);
    (void)sha256_final(&c, a->sha);
}

/* One request, one answer; progress frames (0x73) are skipped. Returns the frame type, or -1 when the link is gone. */
static int au_xchg(PxSock s, MacSide *m, uint8_t type, uint16_t flags, const uint8_t *pl, size_t n, RFrame *f)
{
    static uint8_t rb[PROTO_MAX_FRAME];
    if (send_frame(s, m, type, flags, pl, n) != 0) {
        return -1;
    }
    for (;;) {
        if (recv_frame(s, m, rb, sizeof rb, f) != 0) {
            return -1;
        }
        if (f->h.type != PT_PROGRESS) {
            return (int)f->h.type;
        }
    }
}

/* The error code of a PT_ERR answer, 0 for OK, -1 for a lost link. */
static int au_code(PxSock s, MacSide *m, uint8_t type, const uint8_t *pl, size_t n)
{
    RFrame f;
    int t = au_xchg(s, m, type, 0, pl, n, &f);
    if (t == PT_OK) {
        return 0;
    }
    return (t == PT_ERR) ? (int)rd_u16(f.p) : -1;
}

static int au_open(AuLink *a, const char *opts)
{
    char o[300];
    memset(a, 0, sizeof *a);
    a->c = PX_NOSOCK;
    a->b = PX_NOSOCK;
    au_mkimg(a);
    snprintf(o, sizeof o, "--max-conns 20 --fake-clock %u --idle-s 3 %s", g_au_k, opts);
    a->p = start(g_au_bin, o, &a->port);
    return a->p != NULL ? 0 : -1;
}

/* (Re)connect control and bulk. The build and capability bits of the control HELLO stay in g_hello_*. */
static int au_connect_once(AuLink *a)
{
    int paired = 0;
    if (a->c != PX_NOSOCK) {
        px_close(a->c);
    }
    if (a->b != PX_NOSOCK) {
        px_close(a->b);
    }
    a->c = px_connect(a->port);
    mac_init(&a->mc);
    if (a->c == PX_NOSOCK || handshake_role(a->c, &a->mc, &paired, 1u) != 0) {
        return -1;
    }
    a->b = px_connect(a->port);
    mac_init(&a->mb);
    return (a->b != PX_NOSOCK && handshake_role(a->b, &a->mb, &paired, 2u) == 0) ? 0 : -1;
}

/* The Mac side retries a connect (the console's 5 s auth limit runs on the fast fake clock, so a slow PC can lose one try). The count of tries is printed when it was more than one. */
static int au_connect(AuLink *a)
{
    int t;
    for (t = 1; t <= 4; t++) {
        if (au_connect_once(a) == 0) {
            if (t > 1) {
                printf("info au_connect: succeeded on try %d\n", t);
            }
            return 0;
        }
        plat_sleep_ms(200u);
    }
    return -1;
}

static void au_close(AuLink *a, const char *what)
{
    if (a->c != PX_NOSOCK) {
        px_close(a->c);
    }
    if (a->b != PX_NOSOCK) {
        px_close(a->b);
    }
    a->c = PX_NOSOCK;
    a->b = PX_NOSOCK;
    if (g_failed != 0) {
        dump_child(a->p);
    }
    {
        int st = PCLOSE(a->p);
        expect(au_exit_code(st) == 0, what);
    }
    a->p = NULL;
}

/* STATUS into out (154 bytes); returns the length, 0 when the link is gone. */
static size_t au_status(AuLink *a, uint8_t *out, size_t cap)
{
    RFrame f;
    if (au_xchg(a->c, &a->mc, PT_STATUS, 0, NULL, 0, &f) != PT_OK || f.h.len > cap) {
        return 0;
    }
    memcpy(out, f.p, f.h.len);
    return f.h.len;
}

/* The staging of the image over the bulk link: SELF_UPDATE begin, one DATA frame, FS_WRITE_END. 0 when all three answered OK. */
static int au_stage(AuLink *a, unsigned build)
{
    uint8_t pl[60];
    RFrame f;
    memset(pl, 0x4D, 16u);
    wr_u32(pl, 7u);
    wr_u32(pl + 4, 0u);
    wr_u32(pl + 8, ++g_opn);
    wr_u32(pl + 12, 0xC0DE0000u + g_opn);
    wr_u64(pl + 16, AU_IMG);
    memcpy(pl + 24, a->sha, 32u);
    wr_u32(pl + 56, build);
    if (au_xchg(a->b, &a->mb, CMD_T_SELF_UPDATE, 0, pl, sizeof pl, &f) != PT_OK || f.h.len != 40u) {
        return -1;
    }
    if (send_frame(a->b, &a->mb, PT_DATA, 0, a->img, AU_IMG) != 0) {
        return -2;
    }
    return au_xchg(a->b, &a->mb, CMD_T_FS_WRITE_END, 0, NULL, 0u, &f) == PT_OK ? 0 : -3;
}

static int au_apply(AuLink *a)
{
    uint8_t pl[12];
    memcpy(pl, a->sha, 4u);
    memcpy(pl + 4, AU_KEY, 8u);
    return au_code(a->b, &a->mb, AU_T_APPLY, pl, sizeof pl);
}

static int au_commit(AuLink *a)
{
    return au_code(a->b, &a->mb, AU_T_COMMIT, a->sha, 4u);
}

/* The REBOOT (control, force) and the wait for the old link to close: the fake brings the console back with its next boot. */
static int au_reboot(AuLink *a)
{
    uint8_t pl[17];
    uint8_t d[16];
    int r;
    memset(pl, 0x5A, 16u);
    wr_u32(pl, 7u);
    wr_u32(pl + 4, 0u);
    wr_u32(pl + 8, ++g_opn);
    pl[16] = 1;
    r = au_code(a->c, &a->mc, CMD_T_REBOOT, pl, sizeof pl);
    if (px_wait_readable(a->c, 10000u) == 1) {
        (void)px_sock_recv(a->c, d, sizeof d);
    }
    return r;
}

/* Keep the control link alive with a PING every 400 ms of real time, `loops` times (20 console seconds per loop at --fake-clock 20).
 * Returns 0 when the link stayed up all the time, or the number of loops done (>= 1) when it was closed, -1 when it was closed at once. */
static int au_quiet(AuLink *a, unsigned loops)
{
    RFrame f;
    unsigned k;
    for (k = 0; k < loops; k++) {
        if (au_xchg(a->c, &a->mc, PT_PING, 0, NULL, 0, &f) != PT_OK) {
            return (int)k + 1;
        }
        plat_sleep_ms(400u);
    }
    return 0;
}

static int au_stage_apply_reboot(AuLink *a, unsigned build)
{
    return (au_connect(a) == 0 && au_stage(a, build) == 0 && au_apply(a) == 0 && au_reboot(a) == 0) ? 0 : -1;
}

#define ST_STATE 136
#define ST_RESULT 137
#define ST_BOOTS 138
#define ST_STUCK 139

/* The scenario most tests share: a fresh fake, build 5 on the card, build 6 staged, applied, rebooted, reconnected. */
static int au_pending(AuLink *a, const char *opts)
{
    int r[6];
    r[0] = au_open(a, opts);
    r[1] = (r[0] == 0) ? au_connect(a) : -9;
    r[2] = (r[1] == 0) ? au_stage(a, 6u) : -9;
    r[3] = (r[2] == 0) ? au_apply(a) : -9;
    r[4] = (r[3] == 0) ? au_reboot(a) : -9;
    r[5] = (r[4] == 0) ? au_connect(a) : -9;
    if (r[5] != 0) {
        printf("info au_pending: open %d connect %d stage %d apply %d reboot %d reconnect %d\n", r[0], r[1], r[2], r[3], r[4], r[5]);
        if (a->c != PX_NOSOCK) {
            px_close(a->c);
            a->c = PX_NOSOCK;
        }
        if (a->b != PX_NOSOCK) {
            px_close(a->b);
            a->b = PX_NOSOCK;
        }
        dump_child(a->p);
        printf("info au_pending: the fake ended with %d\n", au_exit_code(PCLOSE(a->p)));
        a->p = NULL;
    }
    return r[5] == 0 ? 0 : -1;
}

static void test_trials(const char *bin, const char *au)
{
    AuLink a;
    uint8_t st[256];
    uint8_t first[4];
    size_t n;
    ShotOut so;
    g_au_bin = au;

    /* B1: the happy path. */
    expect(au_open(&a, "--build 5") == 0, "B1: start fakeconsole_au");
    expect(au_connect(&a) == 0 && g_hello_build == 5u, "B1: HELLO says build 5 before the update");
    n = au_status(&a, st, sizeof st);
    expect(n == AU_STATUS_LEN && st[ST_STATE] == 0 && st[153] == 0xFF, "B1: STATUS is 154 bytes, no trial");
    memcpy(first, st + 148, 4u);
    expect(au_stage(&a, 6u) == 0, "B1: stage build 6");
    n = au_status(&a, st, sizeof st);
    expect(n == AU_STATUS_LEN && st[113] == 1 && memcmp(st + 114, a.sha, 4u) == 0, "B1: the stage is offered");
    expect(au_apply(&a) == 0, "B1: 0x52 answers OK");
    n = au_status(&a, st, sizeof st);
    expect(n == AU_STATUS_LEN && st[ST_STATE] == 1, "B1: state 1 (applied) before the reboot");
    expect(au_reboot(&a) == 0, "B1: REBOOT");
    expect(au_connect(&a) == 0 && g_hello_build == 6u, "B1: HELLO says build 6 after the reboot");
    n = au_status(&a, st, sizeof st);
    expect(n == AU_STATUS_LEN && st[ST_STATE] == 2 && st[ST_BOOTS] == 1 && memcmp(st + 148, a.sha, 4u) == 0 &&
               memcmp(st + 148, first, 4u) != 0,
           "B1: pending, one boot, running sha4 is the image (not the first module)");
    expect(au_commit(&a) == 0, "B1: 0x53 answers OK");
    n = au_status(&a, st, sizeof st);
    expect(n == AU_STATUS_LEN && st[ST_STATE] == 0 && st[ST_RESULT] == 1 && memcmp(st + 148, a.sha, 4u) == 0,
           "B1: committed: state 0, result 1, still the new module");
    au_close(&a, "B1: the program ends with exit 0");

    g_au_k = 50u;
    /* B2: no commit. The shot is refused, the link drops by itself at the deadline, the old module is back. */
    expect(au_pending(&a, "--build 5 --trial-health-fail") == 0, "B2: pending");
    so = shoot(a.c, &a.mc, 3, SHOT_END_HASH);
    expect(so.err == MCP_E_BAD_FB, "B2: --trial-health-fail: the SHOT is refused");
    {
        int w2 = au_quiet(&a, 100u);
        printf("info B2: link closed after %d loops\n", w2);
        /* The fake clock moves 50 x 50 ms = 2.5 s per pass of the console's loop, however long the pass really took, so the
         * console's time per 400 ms loop here depends on the Mac: 6.7 s when this was written (27 loops), 12.9 s on 2026-12-26
         * (14 loops, the same with the old code). At most 9 passes fit in one loop (22.5 s), so 180 s is never under 8 loops:
         * fewer means the link dropped before its deadline. */
        expect(w2 >= 8 && w2 <= 40, "B2: the link drops by itself at the 180 s deadline (8 to 40 loops)");
    }
    expect(au_connect(&a) == 0 && g_hello_build == 5u, "B2: HELLO says build 5 again");
    n = au_status(&a, st, sizeof st);
    printf("info B2: build %u len %u state %u result %u boots %u\n", g_hello_build, (unsigned)n, st[ST_STATE], st[ST_RESULT], st[ST_BOOTS]);
    expect(n == AU_STATUS_LEN && st[ST_RESULT] == 2 && memcmp(st + 148, first, 4u) == 0 && st[ST_STATE] != 2,
           "B2: result 2 (rolled back by the timer), running sha4 is the first module");
    au_close(&a, "B2: exit 0");

    g_au_k = 4u;
    /* B3: silence. The new module never comes up: the fake ends with exit 0 and nothing listens. */
    expect(au_open(&a, "--build 5 --trial-silence") == 0 && au_stage_apply_reboot(&a, 6u) == 0, "B3: start, stage, apply, reboot");
    {
        PxSock s3;
        int st3;
        plat_sleep_ms(500u); /* the old link is closed; the fake leaves its loop and its listener goes with it */
        s3 = px_connect(a.port);
        expect(s3 == PX_NOSOCK, "B3: a connect after the reboot is refused (the new module never came up)");
        if (s3 != PX_NOSOCK) {
            px_close(s3);
        }
        st3 = PCLOSE(a.p);
        a.p = NULL;
        expect(au_exit_code(st3) == 0, "B3: the program ended with exit 0");
    }

    /* B4: the apply reply is lost. */
    expect(au_open(&a, "--build 5 --drop-apply-reply applied") == 0 && au_connect(&a) == 0 && au_stage(&a, 6u) == 0, "B4a: staged");
    expect(au_apply(&a) == -1, "B4a: the link drops instead of the reply");
    expect(au_connect(&a) == 0, "B4a: reconnect");
    n = au_status(&a, st, sizeof st);
    expect(n == AU_STATUS_LEN && st[ST_STATE] == 1, "B4a: applied, reply lost: state 1");
    au_close(&a, "B4a: exit 0");
    expect(au_open(&a, "--build 5 --drop-apply-reply lost") == 0 && au_connect(&a) == 0 && au_stage(&a, 6u) == 0, "B4b: staged");
    expect(au_apply(&a) == -1, "B4b: the link drops");
    expect(au_connect(&a) == 0, "B4b: reconnect");
    n = au_status(&a, st, sizeof st);
    expect(n == AU_STATUS_LEN && st[ST_STATE] == 0 && st[113] == 1, "B4b: request lost: state 0, the stage is still offered");
    au_close(&a, "B4b: exit 0");

    g_au_k = 4u;
    /* B5: the commit reply is lost. */
    expect(au_pending(&a, "--build 5 --drop-commit-reply applied") == 0, "B5a: pending");
    expect(au_commit(&a) == -1, "B5a: the link drops instead of the reply");
    expect(au_connect(&a) == 0, "B5a: reconnect");
    n = au_status(&a, st, sizeof st);
    expect(n == AU_STATUS_LEN && st[ST_STATE] == 0 && st[ST_RESULT] == 1, "B5a: committed, reply lost: state 0, result 1");
    au_close(&a, "B5a: exit 0");
    expect(au_pending(&a, "--build 5 --drop-commit-reply lost") == 0, "B5b: pending");
    expect(au_commit(&a) == -1, "B5b: the link drops");
    expect(au_connect(&a) == 0, "B5b: reconnect");
    n = au_status(&a, st, sizeof st);
    expect(n == AU_STATUS_LEN && st[ST_STATE] == 2, "B5b: request lost: still pending (state 2)");
    au_close(&a, "B5b: exit 0");

    g_au_k = 50u;
    /* B6: stuck, no good copy. The link answers and the console never reboots by itself. */
    expect(au_open(&a, "--build 5 --trial-stuck") == 0 && au_connect(&a) == 0, "B6: start");
    n = au_status(&a, st, sizeof st);
    expect(n == AU_STATUS_LEN && st[ST_STATE] == 5 && st[ST_STUCK] == 4, "B6: state 5 (stuck), reason 4 (no good copy)");
    {
        uint32_t boot0 = rd_u32(st + 26);
        expect(au_quiet(&a, 65u) == 0, "B6: about 430 s of the console's clock pass (65 loops, B2's rate) and the link stays up");
        n = au_status(&a, st, sizeof st);
        expect(n == AU_STATUS_LEN && st[ST_STATE] == 5 && rd_u32(st + 26) == boot0, "B6: still stuck, same boot count, link answers");
    }
    au_close(&a, "B6: exit 0");

    g_au_k = 50u;
    /* B7: an application runs at the deadline: the console owes the rollback and does not reboot under it. */
    expect(au_pending(&a, "--build 5 --trial-health-fail --app-in-trial 00040000000AAA01") == 0, "B7: pending");
    {
        int k7;
        n = 0;
        for (k7 = 0; k7 < 40 && !(n == AU_STATUS_LEN && st[ST_STATE] == 3); k7++) { /* up to the deadline (27 loops) */
            if (au_quiet(&a, 1u) != 0) {
                break;
            }
            n = au_status(&a, st, sizeof st);
        }
        expect(n == AU_STATUS_LEN && st[ST_STATE] == 3, "B7: the deadline passes with a title running: state 3 (rollback owed)");
        expect(au_quiet(&a, 10u) == 0, "B7: 10 more loops (about 67 s) past the deadline: the link is still up");
    }
    n = au_status(&a, st, sizeof st);
    expect(n == AU_STATUS_LEN && st[ST_STATE] == 3, "B7: state 3 (rollback owed), no reboot");
    au_close(&a, "B7: exit 0");

    g_au_k = 4u;
    /* B8: the plain binary refuses the trial options. */
    {
        char cmd[400];
        char line[256];
        int said = 0;
        FILE *q;
        int stq;
        char inner[360];
        size_t ci;
        snprintf(inner, sizeof inner, "\"%s\" --port 0 --once --idle-s 2 --key-hex %s --build 5 2>&1", bin, KEY_HEX);
#ifdef _WIN32
        for (ci = 0; inner[ci] != '\0' && inner[ci] != ' '; ci++) {
            if (inner[ci] == '/') {
                inner[ci] = '\\';
            }
        }
        snprintf(cmd, sizeof cmd, "\"%s\"", inner);
#else
        (void)ci;
        snprintf(cmd, sizeof cmd, "%s", inner);
#endif
        q = POPEN(cmd, "r");
        expect(q != NULL, "B8: start");
        if (q != NULL) {
            while (fgets(line, sizeof line, q) != NULL) {
                if (strstr(line, "need the build with MCP_AUTO_UPDATE") != NULL) {
                    said = 1;
                }
            }
            stq = PCLOSE(q);
            expect(said && au_exit_code(stq) == 2, "B8: fakeconsole --build 5: refused with a message, exit 2");
        }
        {
            size_t len;
            int i110, i111;
            arm_status(bin, "", &len, &i110, &i111);
            expect(len == CMD_STATUS_LEN && len != AU_STATUS_LEN, "B8: the plain binary's STATUS length is as before (not 154)");
        }
    }

    g_au_k = 4u;
    /* B9: the binary matches the console's auto-update set (no launch layer): caps, STATUS tail, and 0x52 with a title running. */
    expect(au_open(&a, "--running-title 00040000000AAA01") == 0 && au_connect(&a) == 0, "B9: start with a title running");
    expect((g_hello_caps & (1u << 15)) == 0u && (g_hello_caps & (1u << 16)) != 0u, "B9: capability bit 15 clear, bit 16 set");
    n = au_status(&a, st, sizeof st);
    {
        unsigned k, ff = 1;
        for (k = 94; k <= 101; k++) {
            ff &= (n > k && st[k] == 0xFF);
        }
        expect(n == AU_STATUS_LEN && ff, "B9: STATUS bytes 94 to 101 are all 0xFF");
    }
    expect(au_stage(&a, 6u) == 0, "B9: stage");
    expect(au_apply(&a) == MCP_E_RUNNING_TITLE, "B9: 0x52 with a title running answers RUNNING_TITLE");
    n = au_status(&a, st, sizeof st);
    expect(n == AU_STATUS_LEN && st[ST_STATE] == 0, "B9: the state stays 0");
    au_close(&a, "B9: exit 0");
}

int main(int argc, char **argv)
{
    const char *bin = (argc > 1) ? argv[1] : "build/fakeconsole";
    const char *au_bin = (argc > 2) ? argv[2] : "build/fakeconsole_au";
    unsigned port = 0;
    FILE *p;
    PxSock s;
    MacSide m;
    RFrame f;
    int paired = 0;
    static uint8_t buf[PROTO_MAX_FRAME];
    if (px_net_startup() != 0) {
        printf("test_fakeconsole: no sockets\n");
        return 77;
    }
    p = start(bin, "", &port);
    if (p == NULL) {
        printf("test_fakeconsole: cannot start %s\n", bin);
        return 77;
    }
    s = px_connect(port);
    expect(s != PX_NOSOCK, "connect to the port the fake printed");
    if (s == PX_NOSOCK) {
        (void)PCLOSE(p);
        return 1;
    }
    mac_init(&m);
    expect(handshake(s, &m, &paired) == 0 && paired, "HELLO and auth");
    expect(send_frame(s, &m, PT_PING, 0, NULL, 0) == 0 && recv_frame(s, &m, buf, sizeof buf, &f) == 0 && f.h.type == PT_OK &&
               f.h.len == 0u, "PING");
    expect(send_frame(s, &m, PT_STATUS, 0, NULL, 0) == 0 && recv_frame(s, &m, buf, sizeof buf, &f) == 0 &&
               f.h.type == PT_OK && f.h.len == CMD_STATUS_LEN && rd_u32(f.p + 26) == 7u, "STATUS (boot count 7)");
    {
        ShotOut o = shoot(s, &m, 3, SHOT_END_HASH);
        expect(o.err == 0 && o.nscreens == 2u && o.data == 345600u && o.ended && (o.end_flags & SHOT_END_HASH) != 0u, "SHOT of both screens");
    }
    expect(send_frame(s, &m, PT_PING, 0, NULL, 0) == 0 && recv_frame(s, &m, buf, sizeof buf, &f) == 0 && f.h.type == PT_OK,
           "PING after the shot");
    expect(send_frame(s, &m, PT_BYE, 0, NULL, 0) == 0, "BYE");
    px_close(s);
    if (g_failed != 0) {
        dump_child(p);
    }
    (void)PCLOSE(p);

    run_variant(bin, "--menu", 3, 0, 0, 345600u, SHOT_F_STRIP, "menu open: strip route");
    run_variant(bin, "--free 1300000", 3, 0, 0, 345600u, SHOT_F_SPLIT, "small free memory: split route");
    run_variant(bin, "--top-addr 17FFFFFF", 1, 0, MCP_E_BAD_FB, 0, 0, "bad top address: BAD_FB");
    run_variant(bin, "--top-wide", 1, 0, 0, 384000u, 0, "wide top: 800 lines");
    run_variant(bin, "--fmt 0 --stride 1024", 2, 0, 0, 320u * 1024u, 0, "RGBA8 with a padded stride");

    test_reboot_fails(bin);
    test_power_off(bin);
    test_arm_switches(bin);
    test_many_connections(bin);
    test_fs_drop(bin);
    test_trials(bin, au_bin);
#ifdef MCP_RADIO
    test_radio_switches(bin);
#endif

    if (g_failed != 0) {
        printf("test_fakeconsole: %d FAILED of %lu checks\n", g_failed, g_checks);
        return 1;
    }
    printf("test_fakeconsole: %lu checks ok\n", g_checks);
    return 0;
}

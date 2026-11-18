/* SPDX-License-Identifier: GPL-3.0-or-later
 * Session: HELLO, auth by key, the frame loop. See session.h and PROTOCOL.md sections 2 and 3.
 */
#include "session.h"

#include <string.h>

#include "cmd.h"
#include "hmac.h"
#include "plat.h"

#define FRAMES_PER_PUMP 64u /* loop bound: a pump never runs more frames than this before it returns */
#define NONCE_LEN 16u
#define MAC_LEN 32u

static const uint8_t L_AUTH[] = { 'M', '3', '-', 'a', 'u', 't', 'h', '-', 'v', '1' };
static const uint8_t L_OK[] = { 'M', '3', '-', 'o', 'k', '-', 'v', '1' };
static const uint8_t L_SESS[] = { 'M', '3', '-', 's', 'e', 's', 's', '-', 'v', '1' };

void session_init(Session *s, int conn, struct CmdCtx *cmd)
{
    if (s == NULL) {
        return;
    }
    memset(s, 0, sizeof *s);
    s->conn = conn;
    s->state = SESS_NEW;
    s->cmd = cmd;
    proto_seq_init(&s->tx);
    proto_seq_init(&s->rx);
    s->start_ms = plat_now_ms();
    s->last_rx_ms = s->start_ms;
}

void session_wipe(Session *s)
{
    if (s != NULL) {
        hmac_wipe(s->key, sizeof s->key);
        s->have_key = 0;
    }
}

static int send_all(int conn, const uint8_t *buf, size_t len)
{
    size_t off = 0;
    uint32_t t0 = plat_now_ms();
    while (off < len) {
        size_t n = 0;
        int rc = plat_net_send(conn, buf + off, len - off, &n);
        if (rc != PLAT_OK) {
            return rc;
        }
        if (n > len - off) {
            return PLAT_E_IO;
        }
        off += n;
        if (n > 0u) {
            t0 = plat_now_ms();
        } else if ((uint32_t)(plat_now_ms() - t0) > MCP_SEND_STALL_MS) {
            return PLAT_E_IO; /* the peer stopped reading (PROTOCOL.md section 1) */
        } else {
            plat_sleep_ms(2u);
        }
    }
    return PLAT_OK;
}

int session_send(Session *s, uint8_t type, uint16_t flags, const uint8_t *payload, size_t len)
{
    ProtoHeader h;
    size_t w = 0;
    int rc;
    if (s == NULL || (payload == NULL && len > 0u) || len > PROTO_MAX_LEN_BULK) {
        return PROTO_E_ARG;
    }
    h.type = type;
    h.seq = 0;
    h.len = (uint32_t)len;
    h.flags = flags;
    rc = proto_encode(s->tx_buf, sizeof s->tx_buf, &w, PROTO_DIR_CONSOLE, s->have_key ? s->key : NULL, &s->tx, &h,
                      payload);
    if (rc != PROTO_OK) {
        return rc;
    }
    return send_all(s->conn, s->tx_buf, w);
}

int session_err(Session *s, unsigned code, uint32_t detail)
{
    uint8_t p[6];
    if (s == NULL) {
        return PROTO_E_ARG;
    }
    wr_u16(p, (uint16_t)code);
    wr_u32(p + 2, detail);
    if (s->cmd != NULL) {
        s->cmd->last_error = (uint16_t)code;
    }
    return session_send(s, PT_ERR, 0, p, sizeof p);
}

int session_ok(Session *s, const uint8_t *payload, size_t len)
{
    return session_send(s, PT_OK, 0, payload, len);
}

/* ERR then close: the connection ends whether or not the ERR could be sent. */
static int fail_close(Session *s, unsigned code, uint32_t detail)
{
    (void)session_err(s, code, detail);
    return 1;
}

static int do_hello(Session *s, const ProtoHeader *h, const uint8_t *p)
{
    uint8_t out[31];
    uint8_t key[PROTO_KEY_LEN];
    uint16_t flags = (s->cmd != NULL) ? s->cmd->state_flags : 0u;
    int rc;
    if (s->state != SESS_NEW || h->len != 1u) {
        return fail_close(s, MCP_E_BAD_FRAME, h->type);
    }
    if (p[0] < PROTO_VERSION) { /* the Mac's highest version is lower than the only one this console speaks */
        return fail_close(s, MCP_E_UNSUPPORTED, p[0]);
    }
    rc = plat_random(s->nc, sizeof s->nc);
    if (rc != PLAT_OK) {
        return fail_close(s, MCP_E_IO, (uint32_t)rc);
    }
    if (plat_key_read(key) == PLAT_OK) {
        flags |= MCP_SF_PAIRED;
    }
    hmac_wipe(key, sizeof key);
    out[0] = (uint8_t)PROTO_VERSION;
    wr_u16(out + 1, (uint16_t)MCP_BUILD_NUMBER);
    out[3] = (uint8_t)MCP_LUMA_MAJOR;
    out[4] = (uint8_t)MCP_LUMA_MINOR;
    out[5] = (uint8_t)MCP_LUMA_COMMIT0;
    out[6] = (uint8_t)MCP_LUMA_COMMIT1;
    out[7] = (uint8_t)MCP_LUMA_COMMIT2;
    out[8] = (uint8_t)MCP_LUMA_COMMIT3;
    wr_u16(out + 9, flags);
    wr_u32(out + 11, MCP_CAPS);
    memcpy(out + 15, s->nc, NONCE_LEN);
    if (session_send(s, PT_HELLO_R, 0, out, sizeof out) != 0) {
        return 1;
    }
    s->state = SESS_HELLO;
    return 0;
}

/* HMAC(K, label || a || b [|| role]) into out. */
static int mac3(const uint8_t k[PROTO_KEY_LEN], const uint8_t *label, size_t llen, const uint8_t *a, const uint8_t *b,
                const uint8_t *role, uint8_t out[MAC_LEN])
{
    HmacCtx c;
    int rc = hmac_init(&c, k, PROTO_KEY_LEN);
    rc |= hmac_update(&c, label, llen);
    rc |= hmac_update(&c, a, NONCE_LEN);
    rc |= hmac_update(&c, b, NONCE_LEN);
    if (role != NULL) {
        rc |= hmac_update(&c, role, 1u);
    }
    rc |= hmac_final(&c, out);
    return rc;
}

/* AUTH payload: role u8, Nm 16, HMAC 32. */
static int do_auth(Session *s, const ProtoHeader *h, const uint8_t *p)
{
    uint8_t k[PROTO_KEY_LEN];
    uint8_t want[MAC_LEN];
    uint8_t reply[MAC_LEN];
    uint8_t sess[MAC_LEN];
    const uint8_t *nm;
    int kr;
    int bad = 0;
    if (s->state != SESS_HELLO || h->len != 1u + NONCE_LEN + MAC_LEN || p[0] < MCP_ROLE_CONTROL ||
        p[0] > MCP_ROLE_STREAM) {
        return fail_close(s, MCP_E_BAD_FRAME, h->type);
    }
    nm = p + 1;
    kr = plat_key_read(k);
    if (kr == PLAT_E_NOENT) {
        (void)session_err(s, MCP_E_NOT_PAIRED, 0); /* nothing changed; pairing may follow on this connection */
        return 0;
    }
    if (kr != PLAT_OK) {
        return fail_close(s, MCP_E_IO, (uint32_t)kr);
    }
    bad |= mac3(k, L_AUTH, sizeof L_AUTH, s->nc, nm, p, want);
    if (bad != 0 || hmac_ct_equal(want, p + 1 + NONCE_LEN, MAC_LEN) == 0) {
        hmac_wipe(k, sizeof k);
        hmac_wipe(want, sizeof want);
        return fail_close(s, MCP_E_BAD_AUTH, 0);
    }
    bad |= mac3(k, L_OK, sizeof L_OK, nm, s->nc, NULL, reply);
    bad |= mac3(k, L_SESS, sizeof L_SESS, s->nc, nm, NULL, sess);
    hmac_wipe(k, sizeof k);
    hmac_wipe(want, sizeof want);
    if (bad != 0) {
        return fail_close(s, MCP_E_IO, 0);
    }
    if (session_send(s, PT_AUTH_R, 0, reply, sizeof reply) != 0) { /* still untagged: have_key is 0 */
        hmac_wipe(sess, sizeof sess);
        return 1;
    }
    memcpy(s->key, sess, PROTO_KEY_LEN);
    hmac_wipe(sess, sizeof sess);
    s->have_key = 1;
    s->role = p[0];
    s->state = SESS_AUTHED;
    return 0;
}

static int on_frame(Session *s, const ProtoHeader *h, const uint8_t *p)
{
    if (h->type == PT_BYE) {
        return 1;
    }
    if (s->state != SESS_AUTHED) {
        switch (h->type) {
        case PT_HELLO:
            return do_hello(s, h, p);
        case PT_AUTH:
            return do_auth(s, h, p);
        case PT_PAIR_BEGIN:
        case PT_PAIR_FINISH:
            return (session_err(s, MCP_E_UNSUPPORTED, h->type) != 0) ? 1 : 0;
        default:
            return fail_close(s, MCP_E_BAD_FRAME, h->type);
        }
    }
    switch (h->type) {
    case PT_HELLO:
    case PT_AUTH:
    case PT_PAIR_BEGIN:
    case PT_PAIR_FINISH:
    case PT_DATA:
        return fail_close(s, MCP_E_BAD_FRAME, h->type);
    default:
        return cmd_dispatch(s, h, p);
    }
}

static void drop_front(Session *s, size_t n)
{
    if (n >= s->rx_len) {
        s->rx_len = 0;
        return;
    }
    memmove(s->rx_buf, s->rx_buf + n, s->rx_len - n);
    s->rx_len -= n;
}

/* One frame from the front of rx_buf. 0 = none complete yet, 1 = handled (keep), 2 = close. */
static int step_frame(Session *s)
{
    ProtoHeader h;
    const uint8_t *payload = NULL;
    size_t consumed = 0;
    int rc;
    int act;
    rc = proto_decode(s->rx_buf, s->rx_len, PROTO_DIR_MAC, s->have_key ? s->key : NULL, &s->rx, &h, &payload,
                      &consumed);
    if (rc == PROTO_NEED_MORE) {
        if (consumed > sizeof s->rx_buf) { /* a frame this build never takes (a DATA from the Mac) */
            (void)session_err(s, MCP_E_BAD_FRAME, 0);
            return 2;
        }
        return 0;
    }
    if (rc != PROTO_OK) {
        (void)session_err(s, MCP_E_BAD_FRAME, (uint32_t)(-rc));
        return 2;
    }
    act = on_frame(s, &h, payload);
    drop_front(s, consumed);
    return (act != 0) ? 2 : 1;
}

int session_pump(Session *s)
{
    unsigned frames = 0;
    uint32_t now;
    if (s == NULL) {
        return 1;
    }
    for (;;) {
        size_t got = 0;
        int rc;
        int st;
        if (s->rx_len < sizeof s->rx_buf) {
            rc = plat_net_recv(s->conn, s->rx_buf + s->rx_len, sizeof s->rx_buf - s->rx_len, &got);
            if (rc != PLAT_OK) {
                return 1; /* closed by the peer, or a socket error */
            }
            if (got > sizeof s->rx_buf - s->rx_len) {
                return 1;
            }
            s->rx_len += got;
            if (got > 0u) {
                s->last_rx_ms = plat_now_ms();
            }
        }
        for (;;) {
            if (frames >= FRAMES_PER_PUMP) {
                return 0;
            }
            st = step_frame(s);
            if (st == 2) {
                return 1;
            }
            if (st == 0) {
                break;
            }
            frames++;
        }
        if (got == 0u) {
            break;
        }
    }
    now = plat_now_ms();
    if (s->state != SESS_AUTHED && (uint32_t)(now - s->start_ms) > MCP_AUTH_TIMEOUT_MS) {
        return 1;
    }
    if ((uint32_t)(now - s->last_rx_ms) > MCP_IDLE_TIMEOUT_MS) {
        return 1;
    }
    return 0;
}

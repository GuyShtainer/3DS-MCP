/* SPDX-License-Identifier: GPL-3.0-or-later
 * Session: HELLO, auth by key, the frame loop. See session.h and PROTOCOL.md sections 2 and 3.
 */
#include "session.h"

#include <string.h>

#include "b32.h"
#include "cmd.h"
#include "cmd_fs.h"
#include "cmd_stream.h"
#include "hmac.h"
#include "plat.h"
#include "sha256.h"
#include "shot_timing.h"

#define FRAMES_PER_PUMP 64u /* loop bound: a pump never runs more frames than this before it returns */
#define NONCE_LEN 16u
#define MAC_LEN 32u

const char mcp_build_marker[] __attribute__((used)) = MCP_BUILD_MARKER_TEXT;

static const uint8_t L_AUTH[] = { 'M', '3', '-', 'a', 'u', 't', 'h', '-', 'v', '1' };
static const uint8_t L_OK[] = { 'M', '3', '-', 'o', 'k', '-', 'v', '1' };
static const uint8_t L_SESS[] = { 'M', '3', '-', 's', 'e', 's', 's', '-', 'v', '1' };
static const uint8_t L_PAIR[] = { 'M', '3', '-', 'p', 'a', 'i', 'r', '-', 'v', '1' };

static LinkState *lk(const Session *s)
{
    return (s != NULL && s->cmd != NULL) ? &s->cmd->link : NULL;
}

void session_init(Session *s, int conn, struct CmdCtx *cmd)
{
    if (s == NULL) {
        return;
    }
    memset(s, 0, sizeof *s);
    s->conn = conn;
    s->state = SESS_NEW;
    s->cmd = cmd;
    s->key_gen = (cmd != NULL) ? cmd->link.key_gen : 0u;
    if (cmd != NULL) {
        s->serial = ++cmd->sess_serial;
        if (s->serial == 0u) {
            s->serial = ++cmd->sess_serial;
        }
    }
    proto_seq_init(&s->tx);
    proto_seq_init(&s->rx);
    s->start_ms = plat_now_ms();
    s->last_rx_ms = s->start_ms;
}

void session_wipe(Session *s)
{
    LinkState *l;
    unsigned k;
    if (s == NULL) {
        return;
    }
    if (s->cmd != NULL && s->serial != 0u && s->cmd->bsend.phase != BS_NONE && s->cmd->bsend.serial == s->serial) {
        bsend_end(s->cmd); /* S1-1: the owner of a burst or a send test ended: the arena goes back, the hold is dropped */
    }
    cmd_session_gone(s);
    l = lk(s);
    if (l != NULL) {
        if (s->holds_role && s->role >= MCP_ROLE_CONTROL && s->role <= MCP_ROLE_STREAM) {
            l->role_taken[s->role] = 0;
            if (s->role == MCP_ROLE_CONTROL) {
                l->control_addr_ok = 0;
                l->control_addr = 0;
            }
        }
        if (s->counted && l->conns > 0u) {
            l->conns--;
        }
        for (k = 0; k < LINK_MAX_CONNS; k++) {
            if (l->sess[k] == s) {
                l->sess[k] = NULL;
            }
        }
    }
    s->holds_role = 0;
    s->counted = 0;
    hmac_wipe(s->key, sizeof s->key);
    hmac_wipe(s->nm, sizeof s->nm);
    hmac_wipe(s->np, sizeof s->np);
    s->have_key = 0;
}

static int send_all(int conn, const uint8_t *buf, size_t len)
{
    size_t off = 0;
    uint32_t t0 = plat_now_ms();
    while (off < len) {
        size_t n = 0;
        uint64_t tk = st_recording() ? plat_ticks() : 0u;
        int rc = plat_net_send(conn, buf + off, len - off, &n);
        if (st_recording()) {
            st_send_call((uint32_t)(plat_ticks() - tk), n);
        }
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
            st_idle(2u);
            plat_sleep_ms(2u);
        }
    }
    return PLAT_OK;
}

/* The would-block rule (session.h). */
int session_send_judge(int32_t code, int writable, uint8_t *wb_run)
{
    if (wb_run == NULL) {
        return PLAT_E_INVAL;
    }
    if (writable < 0) { /* POLLERR, POLLHUP, POLLNVAL or a failed poll */
        *wb_run = 0;
        return PLAT_E_IO;
    }
    if (code >= 0) {
        *wb_run = 0;
        return (int)code;
    }
    if (code != NET_E_AGAIN) {
        *wb_run = 0;
        return PLAT_E_IO;
    }
    if (writable == 0) { /* the socket is full: nothing taken, the caller waits and tries again */
        *wb_run = 0;
        return 0;
    }
    if (*wb_run >= 1u) { /* the second would-block in a row while POLLOUT says writable: a fault */
        *wb_run = 0;
        return PLAT_E_IO;
    }
    *wb_run = 1u;
    return 0;
}

/* The 16 byte header of an untagged DATA frame of len bytes, taking the next sequence number. */
static int data_header(Session *s, uint32_t len, uint8_t hdr[PROTO_HEADER_LEN])
{
    ProtoHeader h;
    int rc;
    if (s->tx.next > 0xFFFFFFFFu) {
        return PROTO_E_SEQ;
    }
    h.type = PT_DATA;
    h.seq = (uint32_t)s->tx.next;
    h.len = len;
    h.flags = 0;
    rc = proto_header_encode(hdr, &h);
    if (rc == PROTO_OK) {
        s->tx.next++;
    }
    return rc;
}

int session_send_data_direct(Session *s, const uint8_t *payload, size_t len)
{
    uint8_t hdr[PROTO_HEADER_LEN];
    int rc;
    if (s == NULL || payload == NULL || len == 0u || len > PROTO_MAX_LEN_BULK || s->role == MCP_ROLE_STREAM) {
        return PROTO_E_ARG;
    }
    rc = data_header(s, (uint32_t)len, hdr);
    if (rc != PROTO_OK) {
        return rc;
    }
    rc = send_all(s->conn, hdr, sizeof hdr);
    return (rc != PLAT_OK) ? rc : send_all(s->conn, payload, len);
}

/* Lever s3 and s4 on this connection's socket; the codes go into the timing record. A refusal leaves the default. */
void session_apply_sockopts(Session *s)
{
    uint8_t lv = shot_levers();
    int32_t code = 0;
    int val;
    if (s == NULL) {
        return;
    }
    if ((lv & LEVER_S3) != 0u) {
        val = 1;
        (void)plat_net_setopt(s->conn, NET_LVL_TCP, NET_OPT_NODELAY, &val, sizeof val, &code); /* the code is logged below */
        st_opt(0, code);
    }
    if ((lv & LEVER_S4) != 0u) {
        val = NET_SNDBUF_BYTES;
        code = 0;
        (void)plat_net_setopt(s->conn, NET_LVL_SOCKET, NET_OPT_SNDBUF, &val, sizeof val, &code); /* ditto */
        st_opt(1, code);
    }
}

/* The fourth connection: one untagged ERR BUSY (the first frame of its direction, seq 0). Best effort. */
static void send_busy(int conn)
{
    uint8_t p[6];
    uint8_t out[PROTO_HEADER_LEN + sizeof p];
    ProtoHeader h;
    ProtoSeq tx;
    size_t w = 0;
    wr_u16(p, (uint16_t)MCP_E_BUSY);
    wr_u32(p + 2, 0u);
    h.type = PT_ERR;
    h.seq = 0;
    h.len = sizeof p;
    h.flags = 0;
    proto_seq_init(&tx);
    if (proto_encode(out, sizeof out, &w, PROTO_DIR_CONSOLE, NULL, &tx, &h, p) == PROTO_OK) {
        (void)send_all(conn, out, w);
    }
}

Session *session_oldest_preauth(const struct CmdCtx *cmd)
{
    Session *best = NULL;
    uint32_t now = plat_now_ms();
    unsigned k;
    if (cmd == NULL) {
        return NULL;
    }
    for (k = 0; k < LINK_MAX_CONNS; k++) {
        Session *v = cmd->link.sess[k];
        if (v != NULL && v->counted && !v->evicted && v->state != SESS_AUTHED &&
            (best == NULL || (uint32_t)(now - v->start_ms) > (uint32_t)(now - best->start_ms))) {
            best = v;
        }
    }
    return best;
}

int session_open(Session *s, int conn, struct CmdCtx *cmd)
{
    unsigned k;
    if (s == NULL || cmd == NULL) {
        return 1;
    }
    if (cmd->link.conns >= LINK_MAX_CONNS) {
        if (session_oldest_preauth(cmd) != NULL) {
            return 2; /* S4: full, but one has not finished AUTH: the glue closes and wipes it, then asks again */
        }
        send_busy(conn);
        return 1;
    }
    session_init(s, conn, cmd);
    s->counted = 1;
    cmd->link.conns++;
    for (k = 0; k < LINK_MAX_CONNS; k++) {
        if (cmd->link.sess[k] == NULL) {
            cmd->link.sess[k] = s;
            break;
        }
    }
    session_apply_sockopts(s);
    return 0;
}

int session_send(Session *s, uint8_t type, uint16_t flags, const uint8_t *payload, size_t len)
{
    ProtoHeader h;
    size_t w = 0;
    int rc;
    if (s == NULL || (payload == NULL && len > 0u) || len > PROTO_MAX_LEN_BULK) {
        return PROTO_E_ARG;
    }
    if (s->role == MCP_ROLE_STREAM && s->cmd != NULL && s->cmd->stream != NULL && stream_tx_finish(s->cmd, s) != 0) {
        return PLAT_E_IO; /* a half-sent stream frame could not be finished: close */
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
    if (lk(s) != NULL && lk(s)->code_active) {
        flags |= MCP_SF_CODE_SHOWN;
    }
    hmac_wipe(key, sizeof key);
    (void)*(const volatile char *)mcp_build_marker; /* keeps the marker in the link (n10) */
    out[0] = (uint8_t)PROTO_VERSION;
    wr_u16(out + 1, (uint16_t)MCP_BUILD_NUMBER);
    out[3] = (uint8_t)MCP_LUMA_MAJOR;
    out[4] = (uint8_t)MCP_LUMA_MINOR;
    out[5] = (uint8_t)MCP_LUMA_COMMIT0;
    out[6] = (uint8_t)MCP_LUMA_COMMIT1;
    out[7] = (uint8_t)MCP_LUMA_COMMIT2;
    out[8] = (uint8_t)MCP_LUMA_COMMIT3;
    wr_u16(out + 9, flags);
    wr_u32(out + 11, MCP_CAPS | ((s->cmd != NULL) ? s->cmd->caps_extra : 0u));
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

/* 0 when the role is free (now held by s); 1 when another connection holds it. The control connection also records
 * its address (the ARM filter) and starts the sleep hold of PLAN 4.5. */
static int claim_role(Session *s, uint8_t role)
{
    LinkState *l = lk(s);
    uint32_t addr = 0;
    if (l == NULL) {
        return 0;
    }
    if (role < MCP_ROLE_CONTROL || role > MCP_ROLE_STREAM) {
        return 1;
    }
    if (l->role_taken[role] != 0u) {
        /* S5: AUTH has proven the key, so the newer connection replaces the older holder (a Mac that came back with a new
         * socket while the console still holds the dead one). The old one is closed as if it had dropped: session_wipe
         * removes its queued command (a running one finishes, its reply is dropped); the glue's next pump of it ends it. */
        unsigned k;
        for (k = 0; k < LINK_MAX_CONNS; k++) {
            Session *v = l->sess[k];
            if (v != NULL && v != s && v->holds_role && v->role == role) {
                v->evicted = 1;
                session_wipe(v);
            }
        }
        if (l->role_taken[role] != 0u) {
            return 1; /* a holder the registry does not know (a session made by session_init): the old rule */
        }
    }
    l->role_taken[role] = 1u;
    s->holds_role = 1;
    s->role = role;
    s->key_gen = l->key_gen;
    if (role == MCP_ROLE_CONTROL) {
        l->control_addr_ok = (plat_net_peer(s->conn, &addr) == PLAT_OK);
        l->control_addr = l->control_addr_ok ? addr : 0u;
        l->control_seen = 1;
        l->control_last_ms = plat_now_ms();
    }
    return 0;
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
    if (claim_role(s, p[0]) != 0) { /* the key was right: now the role may be taken (one connection per role) */
        hmac_wipe(sess, sizeof sess);
        return fail_close(s, MCP_E_BUSY, p[0]);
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

/* ---- pairing by code (PROTOCOL.md 3.2, PLAN 8.3) ---------------------------------------------------------------- */

/* A fresh code from the console's random source. 0, or the plat_random error (then no code is active). */
static int code_make(LinkState *l)
{
    uint8_t r[5];
    int rc = plat_random(r, sizeof r);
    l->code_wrong = 0;
    if (rc != PLAT_OK || b32_encode(r, sizeof r, l->code, sizeof l->code, 0) != (long)PAIR_CODE_LEN) {
        l->code_active = 0;
        hmac_wipe(l->code, sizeof l->code);
        hmac_wipe(r, sizeof r);
        return (rc != PLAT_OK) ? rc : PLAT_E_IO;
    }
    hmac_wipe(r, sizeof r);
    l->code_active = 1;
    l->code_expires_ms = plat_now_ms() + PAIR_CODE_TTL_MS;
    l->codes_made++;
    return PLAT_OK;
}

int link_code_new(struct CmdCtx *c)
{
    return (c == NULL) ? PLAT_E_INVAL : code_make(&c->link);
}

void link_code_clear(struct CmdCtx *c)
{
    if (c != NULL) {
        c->link.code_active = 0;
        c->link.code_wrong = 0;
        hmac_wipe(c->link.code, sizeof c->link.code);
    }
}

int link_code_text(const struct CmdCtx *c, char text[PAIR_CODE_LEN])
{
    if (c == NULL || text == NULL || !c->link.code_active) {
        return 0;
    }
    memcpy(text, c->link.code, PAIR_CODE_LEN);
    return 1;
}

static int code_expired(const LinkState *l)
{
    return l->code_active && (int32_t)(plat_now_ms() - l->code_expires_ms) >= 0;
}

int link_code_check(struct CmdCtx *c)
{
    if (c == NULL || !code_expired(&c->link)) {
        return 0;
    }
    (void)code_make(&c->link); /* a failed make leaves no code active: the page shows none */
    return 1;
}

/* HMAC(key, a || b || c) into out; a part may be empty. */
static int hmac3(const uint8_t *key, size_t klen, const uint8_t *a, size_t alen, const uint8_t *b, size_t blen,
                 const uint8_t *c, size_t clen, uint8_t out[MAC_LEN])
{
    HmacCtx x;
    int rc = hmac_init(&x, key, klen);
    rc |= hmac_update(&x, a, alen);
    rc |= hmac_update(&x, b, blen);
    rc |= hmac_update(&x, c, clen);
    rc |= hmac_final(&x, out);
    return rc;
}

/* PAIR_BEGIN: Nm (16). Only while a code is active; with none the type is UNSUPPORTED (capability bit 2). */
static int do_pair_begin(Session *s, const ProtoHeader *h, const uint8_t *p)
{
    LinkState *l = lk(s);
    int rc;
    if (l == NULL || !l->code_active) {
        return (session_err(s, MCP_E_UNSUPPORTED, h->type) != 0) ? 1 : 0;
    }
    if (code_expired(l)) {
        (void)code_make(l);
        return fail_close(s, MCP_E_BAD_AUTH, 0);
    }
    if (s->state != SESS_HELLO || h->len != NONCE_LEN) {
        return fail_close(s, MCP_E_BAD_FRAME, h->type);
    }
    rc = plat_random(s->np, sizeof s->np);
    if (rc != PLAT_OK) {
        return fail_close(s, MCP_E_IO, (uint32_t)rc);
    }
    if (session_send(s, PT_PAIR_R, 0, s->np, sizeof s->np) != 0) {
        return 1;
    }
    memcpy(s->nm, p, NONCE_LEN);
    s->state = SESS_PAIRING;
    return 0;
}

/* A tag that did not verify: one of the three attempts; the third replaces the code. */
static int pair_wrong(Session *s, LinkState *l)
{
    l->code_wrong++;
    if (l->code_wrong >= PAIR_MAX_WRONG) {
        (void)code_make(l);
    }
    return fail_close(s, MCP_E_BAD_AUTH, 0);
}

/* The key K arrives wrapped: K = W xor HMAC(PK, "wrap"), under PK = HMAC(code, "M3-pair-v1" || Nm || Np). */
static int pair_unwrap(const Session *s, const LinkState *l, const uint8_t *w, const uint8_t *t, uint8_t k[PROTO_KEY_LEN])
{
    static const uint8_t wrap[] = { 'w', 'r', 'a', 'p' };
    static const uint8_t tag[] = { 't', 'a', 'g' };
    uint8_t pk[MAC_LEN];
    uint8_t mask[MAC_LEN];
    uint8_t want[MAC_LEN];
    uint8_t nn[2u * NONCE_LEN];
    unsigned i;
    int bad;
    memcpy(nn, s->nm, NONCE_LEN);
    memcpy(nn + NONCE_LEN, s->np, NONCE_LEN);
    bad = hmac3((const uint8_t *)l->code, PAIR_CODE_LEN, L_PAIR, sizeof L_PAIR, nn, sizeof nn, NULL, 0, pk);
    bad |= hmac3(pk, sizeof pk, tag, sizeof tag, w, MAC_LEN, NULL, 0, want);
    bad |= (hmac_ct_equal(want, t, MAC_LEN) == 0);
    bad |= hmac3(pk, sizeof pk, wrap, sizeof wrap, NULL, 0, NULL, 0, mask);
    for (i = 0; i < MAC_LEN; i++) {
        k[i] = (uint8_t)(w[i] ^ mask[i]);
    }
    hmac_wipe(pk, sizeof pk);
    hmac_wipe(mask, sizeof mask);
    hmac_wipe(want, sizeof want);
    return bad;
}

/* PAIR_FINISH: W (32), T (32). Store K, clear the code, answer PAIR_OK = HMAC(K, "paired" || Nm). */
static int do_pair_finish(Session *s, const ProtoHeader *h, const uint8_t *p)
{
    static const uint8_t paired[] = { 'p', 'a', 'i', 'r', 'e', 'd' };
    LinkState *l = lk(s);
    uint8_t k[PROTO_KEY_LEN];
    uint8_t ok[MAC_LEN];
    int rc;
    if (l == NULL || !l->code_active) {
        return (session_err(s, MCP_E_UNSUPPORTED, h->type) != 0) ? 1 : 0;
    }
    if (s->state != SESS_PAIRING || h->len != 2u * MAC_LEN) {
        return fail_close(s, MCP_E_BAD_FRAME, h->type);
    }
    if (code_expired(l)) {
        (void)code_make(l);
        return fail_close(s, MCP_E_BAD_AUTH, 0);
    }
    if (pair_unwrap(s, l, p, p + MAC_LEN, k) != 0) {
        hmac_wipe(k, sizeof k);
        return pair_wrong(s, l);
    }
    rc = plat_key_write(k);
    if (rc != PLAT_OK) {
        hmac_wipe(k, sizeof k);
        return fail_close(s, MCP_E_IO, (uint32_t)rc); /* nothing stored; the code and its attempts stay */
    }
    link_code_clear(s->cmd);
    l->key_gen++; /* a second Mac replaces the first: sessions made under the old key end at their next pump */
    s->key_gen = l->key_gen;
    s->state = SESS_HELLO; /* AUTH with the new key may follow on this connection */
    rc = hmac3(k, sizeof k, paired, sizeof paired, s->nm, NONCE_LEN, NULL, 0, ok);
    hmac_wipe(k, sizeof k);
    if (rc != 0) {
        return fail_close(s, MCP_E_IO, 0);
    }
    return (session_send(s, PT_PAIR_OK, 0, ok, sizeof ok) != 0) ? 1 : 0;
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
            return do_pair_begin(s, h, p);
        case PT_PAIR_FINISH:
            return do_pair_finish(s, h, p);
        default:
            return fail_close(s, MCP_E_BAD_FRAME, h->type);
        }
    }
    /* S1: no refresh of control_last_ms here. The sleep hold is "a control connection was AUTHENTICATED in the last 60 s"
     * (PLAN 4.5 step 1; claim_role sets it). A Mac that PINGs for hours must not keep a closed lid awake: KEEP_AWAKE is
     * the way to stay awake on purpose. */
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

/* M6a: the file side of DATA. A DATA frame has no tag, so its payload is streamed: the header is consumed at once and
 * data_left counts the payload bytes still to come. Bytes handed to cmd_fs_data leave rx_buf at once; bytes it did not take
 * stay at the front, and the pump stops decoding and reading for this session until a later call takes them.
 * Returns 0 = nothing more to do now (stalled or need more bytes), 1 = frame finished, 2 = close. */
static int take_data(Session *s)
{
    while (s->data_left > 0u && s->rx_len > 0u) {
        size_t n = (s->rx_len < s->data_left) ? s->rx_len : (size_t)s->data_left;
        long took;
        if (s->data_drop) {
            took = (long)n; /* a failed upload: the bytes go nowhere and nothing is answered */
        } else {
            took = cmd_fs_data(s->cmd, s->serial, s->rx_buf, n);
            if (took == CMD_FS_E_OVER || took == CMD_FS_E_NONE) {
                (void)session_err(s, MCP_E_BAD_FRAME, PT_DATA);
                return 2;
            }
            if (took == CMD_FS_E_FAILED) {
                unsigned code = 0u;
                uint32_t detail = 0u;
                cmd_fs_net_fail(s->cmd, s->serial, &code, &detail);
                s->data_drop = 1;
                (void)session_err(s, code != 0u ? code : MCP_E_IO, detail);
                continue; /* the rest of this frame is now dropped */
            }
            if (took < 0 || (size_t)took > n) {
                return 2;
            }
            if (took == 0) {
                return 0; /* the worker has to write a block first: offered again on the next pump */
            }
        }
        drop_front(s, (size_t)took);
        s->data_left -= (uint32_t)took;
        s->last_rx_ms = plat_now_ms(); /* a long stall that drains starts the idle clock again */
    }
    return (s->data_left == 0u) ? 1 : 0;
}

/* The header of a DATA frame at the front of rx_buf, when this connection may send one: a bulk session that owns a write
 * (or one whose upload failed). Anything else is left to the old path (BAD_FRAME). 0 = not this path, 1 = header taken,
 * 3 = need more bytes, 2 = close. */
static int open_data_frame(Session *s)
{
    ProtoHeader h;
    if (s->rx_len < PROTO_HEADER_LEN) { /* same as proto_decode's NEED_MORE for a short header */
        return (s->rx_len > 3u && s->rx_buf[3] == PT_DATA && s->state == SESS_AUTHED && s->role == MCP_ROLE_BULK) ? 3 : 0;
    }
    if (s->rx_buf[3] != PT_DATA || s->state != SESS_AUTHED || s->role != MCP_ROLE_BULK || s->cmd == NULL) {
        return 0;
    }
    if (!s->data_drop && !cmd_fs_owns_write(s->cmd, s->serial)) {
        return 0;
    }
    if (proto_header_decode(s->rx_buf, &h) != PROTO_OK || h.type != PT_DATA) {
        return 0;
    }
    if (proto_seq_take(&s->rx, h.seq) != PROTO_OK) {
        (void)session_err(s, MCP_E_BAD_FRAME, (uint32_t)(-PROTO_E_SEQ));
        return 2;
    }
    drop_front(s, PROTO_HEADER_LEN);
    s->data_left = h.len;
    return 1;
}

/* One frame from the front of rx_buf. 0 = none complete yet, 1 = handled (keep), 2 = close. */
static int step_frame(Session *s)
{
    ProtoHeader h;
    const uint8_t *payload = NULL;
    size_t consumed = 0;
    int rc;
    int act;
    if (s->data_left == 0u) {
        rc = open_data_frame(s);
        if (rc == 2) {
            return 2;
        }
        if (rc == 3) {
            return 0;
        }
        if (rc == 1) {
            rc = take_data(s);
            return rc == 2 ? 2 : (rc == 0 && s->data_left > 0u ? 0 : 1);
        }
    } else {
        rc = take_data(s);
        return rc == 2 ? 2 : (s->data_left > 0u ? 0 : 1);
    }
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
    if (s->data_drop) {
        /* One ERR per stopped upload: the DATA's ERR was the answer, so this transfer's FS_WRITE_END or ABORT gets none.
         * A PING is answered and keeps the drop (DATA may still be in flight behind it); any other command ends it. */
        if (h.type == CMD_T_FS_WRITE_END || h.type == CMD_T_ABORT) {
            s->data_drop = 0;
            drop_front(s, consumed);
            return 1;
        }
        if (h.type != PT_PING) {
            s->data_drop = 0;
        }
    }
    act = on_frame(s, &h, payload);
    drop_front(s, consumed);
    return (act != 0) ? 2 : 1;
}

/* M1b-2: run the worker when the caller has no second thread (CmdCtx.auto_worker), bounded. */
static void auto_work(Session *s)
{
#ifdef MCP_NO_AUTO_WORKER
    /* The console build: mcp_work is the only worker, so the worker's plat calls (ARM waits, installs) are not reachable
     * from mcp_net's call graph (M5-1 ruling 2026-11-23: the stack gate sees one worker thread). */
    (void)s;
#else
    unsigned n;
    if (s->cmd == NULL || !s->cmd->auto_worker) {
        return;
    }
    for (n = 0; n < 3u * CMD_PEND_MAX && cmd_worker_step(s->cmd) != 0; n++) {
    }
#endif
}

/* d3 (M1c-1 as-built): a run-out timer's flag is cleared once its deadline is due, so a stale deadline cannot read as live
 * again when the 32-bit clock wraps (49.7 days). A time left outside (0, cap] is treated the same (no setter makes one).
 * One lock for all three: the worker writes release_on (cmd_post_link) under it, and STATUS reads all three under it. */
static int timer_spent(int on, uint32_t until_ms, uint32_t now_ms, uint32_t cap_ms)
{
    int32_t left;
    if (!on) {
        return 0;
    }
    left = (int32_t)(until_ms - now_ms);
    return (left <= 0 || (uint32_t)left > cap_ms) ? 1 : 0;
}

void link_timers_expire(LinkState *l, uint32_t now_ms)
{
    if (l == NULL) {
        return;
    }
    plat_lock();
    if (timer_spent(l->quiet_on, l->quiet_until_ms, now_ms, QUIET_MAX_MS)) {
        l->quiet_on = 0;
    }
    if (timer_spent(l->keep_on, l->keep_until_ms, now_ms, KEEP_AWAKE_MAX_MIN * 60000u)) {
        l->keep_on = 0;
    }
    if (timer_spent(l->release_on, l->release_until_ms, now_ms, NET_RELEASE_MAX_MIN * 60000u)) {
        l->release_on = 0;
    }
    plat_unlock();
}

/* The socket test shared by the resumable senders (pull_download, bulk_send_pump). 1 = writable now; 0 = full, try next
 * pass; -1 = the peer has not read for MCP_SEND_STALL_MS: close. N-B1: a flag, not a time value (time 0 is a valid time). */
static int writable_or_stall(Session *s)
{
    uint32_t t;
    if (plat_net_writable(s->conn)) {
        s->pull_blocked = 0;
        return 1;
    }
    t = plat_now_ms();
    if (!s->pull_blocked) {
        s->pull_blocked = 1;
        s->pull_block_ms = t;
    } else if ((uint32_t)(t - s->pull_block_ms) > MCP_SEND_STALL_MS) {
        return -1;
    }
    return 0;
}

/* M6a: the download side of this session. Called from pump_tail on the bulk session: cmd_fs_pull hands over at most one chunk
 * per call (written in place after the header, so session_send adds no copy). A bounded number of frames per pump, so the
 * other sessions are served. 0 = fine, 1 = close. */
#define PULL_FRAMES_PER_PUMP 2u
static int pull_download(Session *s)
{
    unsigned k;
    if (!cmd_fs_owns_read(s->cmd, s->serial)) {
        /* M6 step 7 (N2): no download owned: no stall clock here, and a later download starts a fresh one. The flag is shared
         * with bulk_send_pump (a burst's clock): leave it alone while that sender runs. */
        if (!bulk_send_owns(s)) {
            s->pull_blocked = 0;
        }
        return 0;
    }
    for (k = 0; k < PULL_FRAMES_PER_PUMP; k++) {
        size_t n = 0;
        int w = writable_or_stall(s); /* the peer is not reading: do not wait in send_all, mcp_net serves the other sessions */
        if (w < 0) {
            return 1;
        }
        if (w == 0) {
            break;
        }
        uint64_t total = 0;
        uint8_t sha[SHA256_DIGEST_LEN];
        uint8_t end[8u + SHA256_DIGEST_LEN];
        int rc = cmd_fs_pull(s->cmd, s->serial, s->tx_buf + PROTO_HEADER_LEN, SESSION_DATA_CHUNK, &n, &total, sha);
        if (rc == PULL_DATA) {
            if (session_send(s, PT_DATA, 0, s->tx_buf + PROTO_HEADER_LEN, n) != 0) {
                return 1;
            }
            continue;
        }
        if (rc == PULL_END) {
            wr_u64(end, total);
            memcpy(end + 8, sha, SHA256_DIGEST_LEN);
            return (session_send(s, PT_END, 1u, end, sizeof end) != 0) ? 1 : 0; /* flag bit 0: the SHA-256 follows */
        }
        if (rc == PULL_FAIL) {
            unsigned code = 0u;
            uint32_t detail = 0u;
            cmd_fs_net_fail(s->cmd, s->serial, &code, &detail);
            (void)session_err(s, MCP_E_IO, detail); /* PROTOCOL 6.3: ERR IO, detail = the result code */
            return 0;
        }
        break; /* PULL_WAIT or PULL_NONE */
    }
    return 0;
}

/* ---- S1-1: the resumable bulk sender (SELFTEST 8 and 9) --------------------------------------------------------- */

int bulk_send_owns(const Session *s)
{
    return s != NULL && s->cmd != NULL && s->serial != 0u && s->cmd->bsend.phase != BS_NONE &&
           s->cmd->bsend.serial == s->serial;
}

/* The send test's DATA frame: n bytes of the pattern byte(i) = (i % 16384 * 7 + 3) & 0xFF, sent as one header and pieces of
 * the pattern block (c->strip is refilled each frame: a SHOT in strip mode shares it, one pass at a time). */
static int send_pattern(Session *s, uint32_t n)
{
    CmdCtx *c = s->cmd;
    uint8_t hdr[PROTO_HEADER_LEN];
    uint32_t j;
    uint32_t left = n;
    int rc;
    for (j = 0; j < CMD_STRIP_BYTES; j++) {
        c->strip[j] = (uint8_t)((j * 7u + 3u) & 0xFFu);
    }
    rc = data_header(s, n, hdr);
    if (rc == PROTO_OK) {
        rc = send_all(s->conn, hdr, sizeof hdr);
    }
    while (rc == PROTO_OK && left > 0u) {
        uint32_t piece = (left < CMD_STRIP_BYTES) ? left : CMD_STRIP_BYTES;
        (void)sha256_update(&c->bsend.sha, c->strip, piece);
        rc = send_all(s->conn, c->strip, piece);
        left -= piece;
    }
    return rc;
}

static int low_water(const CmdCtx *c)
{
    uint64_t f = 0;
    return plat_region_free(PLAT_REGION_SYSTEM, &f) == PLAT_OK && f < c->sys_floor;
}

/* One pass: a capture, or at most one DATA frame of 64 KB (one image's rest when that is less), or END. */
int bulk_send_pump(Session *s)
{
    CmdCtx *c;
    BulkSend *b;
    uint8_t end[8u + SHA256_DIGEST_LEN];
    uint32_t n;
    uint32_t seq;
    uint64_t t0;
    uint64_t t1;
    uint64_t t2;
    int w;
    int rc;
    if (!bulk_send_owns(s)) {
        return 0;
    }
    c = s->cmd;
    b = &c->bsend;
    if (low_water(c)) { /* a burst stops at once and frees its arena; frames already sent stay valid (PLAN 2.4) */
        c->low_memory = 1;
        bsend_end(c);
        return (session_err(s, MCP_E_LOW_MEMORY, 0) != 0) ? 1 : 0;
    }
    if (b->phase == BS_CAPTURE) {
        rc = bsend_capture(c);
        if (rc < 0) {
            bsend_end(c);
            return (session_err(s, (unsigned)(-rc), 0) != 0) ? 1 : 0;
        }
        if (rc == 1) {
            uint8_t ok[SHOT_HDR_LEN + 2u];
            bsend_burst_ok(b, ok);
            b->phase = BS_SEND;
            if (session_ok(s, ok, sizeof ok) != 0) {
                return 1;
            }
        }
        return 0;
    }
    if (b->off >= b->total) {
        wr_u64(end, b->total);
        (void)sha256_final(&b->sha, end + 8);
        bsend_end(c);
        return (session_send(s, PT_END, 1u, end, sizeof end) != 0) ? 1 : 0;
    }
    w = writable_or_stall(s);
    if (w < 0) {
        return 1; /* the peer stopped reading: the glue closes, session_wipe gives the arena back */
    }
    if (w == 0) {
        return 0;
    }
    n = (b->total - b->off > PROTO_MAX_LEN_BULK) ? PROTO_MAX_LEN_BULK : (uint32_t)(b->total - b->off);
    if (b->kind == SELFTEST_BURST) {
        uint32_t in_frame = b->frame_bytes - (uint32_t)(b->off % b->frame_bytes);
        if (n > in_frame) {
            n = in_frame;
        }
    }
    seq = (b->kind == SELFTEST_BURST) ? (uint32_t)(b->off / b->frame_bytes) : 0u;
    t0 = plat_ticks();
    if (b->kind == SELFTEST_BURST) {
        (void)sha256_update(&b->sha, b->arena + b->off, n);
        t1 = plat_ticks();
        rc = session_send_data_direct(s, b->arena + b->off, n);
    } else {
        t1 = t0; /* the pattern's hash is part of send_pattern */
        rc = send_pattern(s, n);
    }
    t2 = plat_ticks();
    if (rc != 0) {
        return 1;
    }
    if (b->kind == SELFTEST_BURST) {
        st_ring_add(seq, (uint32_t)(t1 - t0), (uint32_t)(t2 - t1));
    }
    b->off += n;
    return 0;
}

/* After the frames: the worker (if ours), the replies it left, the post step they allow, PROGRESS, then the clocks. A
 * connection with a command queued or running is not idle (PROTOCOL 6.4). */
static int pump_tail(Session *s)
{
    uint32_t now;
    int closing;
    if (s->state == SESS_AUTHED && s->cmd != NULL) {
        auto_work(s);
        closing = cmd_deliver(s);
        auto_work(s);
        if (closing != 0 || cmd_progress(s) != 0) {
            return 1;
        }
        if (s->role == MCP_ROLE_BULK && (pull_download(s) != 0 || bulk_send_pump(s) != 0)) {
            return 1;
        }
    }
    now = plat_now_ms();
    link_timers_expire(lk(s), now);
    if (s->state != SESS_AUTHED && (uint32_t)(now - s->start_ms) > MCP_AUTH_TIMEOUT_MS) {
        return 1;
    }
    /* Idle exemption only where the console holds things up: a download, or upload bytes received and not yet written.
     * An upload that waits for the Mac's bytes is idle like any connection (a silent Mac must not hold HOLD_BULK). */
    if (!cmd_outstanding(s) && !stream_owns(s->cmd, s) && !cmd_fs_owns_read(s->cmd, s->serial) && !bulk_send_owns(s) &&
        !(cmd_fs_owns_write(s->cmd, s->serial) && s->data_left > 0u && s->rx_len > 0u) &&
        (uint32_t)(now - s->last_rx_ms) > MCP_IDLE_TIMEOUT_MS) {
        return 1;
    }
    return 0;
}

int session_pump(Session *s)
{
    unsigned frames = 0;
    int full = 0;
    if (s == NULL || s->evicted) {
        return 1; /* S4 / S5: this connection was closed by the console; the glue closes the socket and wipes */
    }
    if (s->state == SESS_AUTHED && lk(s) != NULL && s->key_gen != lk(s)->key_gen) {
        return 1; /* pairing replaced the key: this session was made under the old one */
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
                full = 1; /* N3: go on to pump_tail, so a burst of small frames cannot hold back a reply or PROGRESS */
                break;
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
        if (got == 0u || full) {
            break;
        }
    }
    return pump_tail(s);
}

/* ---- the sleep handshake of PLAN 4.5: a pure function ------------------------------------------------------------ */

void sleep_init(SleepState *st)
{
    if (st != NULL) {
        st->phase = SL_IDLE;
        st->restart_at_ms = 0;
    }
}

static int due(uint32_t now_ms, uint32_t at_ms)
{
    return (int32_t)(now_ms - at_ms) >= 0;
}

uint32_t link_hold_mask(const LinkState *l, uint32_t now_ms, int input_or_debugger)
{
    uint32_t m = 0;
    if (input_or_debugger) {
        m |= HOLD_INPUT_DEBUGGER;
    }
    if (l == NULL) {
        return m;
    }
    if (l->bulk_running) {
        m |= HOLD_BULK;
    }
    if (l->send_active != 0u) {
        m |= HOLD_SEND;
    }
    /* a keep-awake holds only while its time left is in (0, the cap]: every setter caps it, so a larger "left" is a stale
     * deadline that wrapped (24.8 days past) and must not turn back into a sleep hold */
    if (l->keep_on && !due(now_ms, l->keep_until_ms) &&
        (uint32_t)(l->keep_until_ms - now_ms) <= KEEP_AWAKE_MAX_MIN * 60000u) {
        m |= HOLD_KEEP_AWAKE;
    }
    if (l->control_seen && (uint32_t)(now_ms - l->control_last_ms) < CONTROL_RECENT_MS) {
        m |= HOLD_CONTROL_RECENT;
    }
    return m;
}

/* A query. Step 1: a hold reason denies. With the network already down there is nothing to tear down: allow. Otherwise
 * step 2: ask mcp_net to tear down and wait (the reply comes with SE_STEP4). */
static void on_query(SleepState *st, const SleepIn *in, SleepOut *out)
{
    if (in->hold_mask != 0u) {
        out->reply = SR_DENY;
        return;
    }
    if (!in->soc_enabled) {
        out->reply = SR_ALLOW;
        if (st->phase == SL_TEARDOWN || st->phase == SL_DENIED_TEARDOWN) {
            st->phase = SL_ALLOWED; /* a query after a "deny" finds the network down: the pending restart is cancelled */
        }
        return;
    }
    if (st->phase == SL_TEARDOWN || st->phase == SL_DENIED_TEARDOWN) {
        out->reply = SR_DENY; /* the teardown is still going on; the restart timer keeps running */
        return;
    }
    st->phase = SL_TEARDOWN;
    out->actions = SLA_SIGNAL_NET | SLA_WAIT_300;
}

/* Step 4: allow only when miniSocEnabled is now false and no hold reason is set (M2-2 S2: the real recheck, taken now, after
 * the teardown); otherwise deny, let the teardown go on, and arm step 4a. */
static void on_step4(SleepState *st, const SleepIn *in, SleepOut *out)
{
    if (st->phase == SL_IDLE) { /* step 3 said STAY_UP: nothing was torn down */
        out->reply = in->soc_enabled ? SR_DENY : SR_ALLOW;
    } else if (st->phase == SL_TEARDOWN) {
        if (in->soc_enabled || in->hold_mask != 0u) {
            out->reply = SR_DENY;
            st->phase = SL_DENIED_TEARDOWN;
            st->restart_at_ms = in->now_ms + SLEEP_DENIED_WINDOW_MS;
        } else {
            out->reply = SR_ALLOW;
            st->phase = SL_ALLOWED;
        }
    }
}

int sleep_step(SleepState *st, const SleepIn *in, SleepOut *out)
{
    if (out != NULL) {
        out->reply = SR_NONE;
        out->actions = 0;
    }
    if (st == NULL || in == NULL || out == NULL || in->ev < SE_QUERY || in->ev > SE_WAKE) {
        return -1;
    }
    switch (in->ev) {
    case SE_QUERY:
        on_query(st, in, out);
        break;
    case SE_NET_WOKE: /* step 3: a hold reason that appeared since step 1 (a job began) stops the teardown */
        if (st->phase == SL_TEARDOWN || st->phase == SL_DENIED_TEARDOWN) {
            /* S6: a wake after step 4 (mcp_net was slow) still tears down, keeping the phase and restart_at_ms so step 4a
             * brings the link back if no sleep follows; a hold reason that appeared meanwhile ends it. */
            if (in->hold_mask != 0u) {
                st->phase = SL_IDLE;
                out->actions = SLA_STAY_UP;
            } else {
                out->actions = SLA_TEARDOWN;
            }
        }
        break;
    case SE_STEP4:
        on_step4(st, in, out);
        break;
    case SE_DENIED: /* the system did not sleep: bring the link back (4a), whichever way we had answered */
        if (st->phase == SL_DENIED_TEARDOWN || st->phase == SL_ALLOWED) {
            st->phase = SL_IDLE;
            out->actions = SLA_START_LINK;
        }
        break;
    case SE_TICK: /* the 10 s of step 4a, or any later call */
        if (st->phase == SL_DENIED_TEARDOWN && due(in->now_ms, st->restart_at_ms)) {
            st->phase = SL_IDLE;
            out->actions = SLA_START_LINK;
        }
        break;
    default: /* SE_WAKE (step 5); START_LINK is idempotent for the glue */
        if (st->phase != SL_IDLE) {
            st->phase = SL_IDLE;
            out->actions = SLA_START_LINK;
        }
        break;
    }
    return 0;
}

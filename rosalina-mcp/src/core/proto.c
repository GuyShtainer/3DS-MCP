/* SPDX-License-Identifier: GPL-3.0-or-later
 * Frame codec, see proto.h and PROTOCOL.md section 2.
 */
#include "proto.h"

#include <string.h>

#include "hmac.h"

static void put_u16(uint8_t *p, uint16_t v)
{
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
}

static void put_u32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
    p[2] = (uint8_t)(v >> 16);
    p[3] = (uint8_t)(v >> 24);
}

static uint16_t get_u16(const uint8_t *p)
{
    return (uint16_t)((uint16_t)p[0] | (uint16_t)((uint16_t)p[1] << 8));
}

static uint32_t get_u32(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static int dir_ok(uint8_t dir)
{
    return dir == PROTO_DIR_MAC || dir == PROTO_DIR_CONSOLE;
}

void proto_seq_init(ProtoSeq *s)
{
    if (s != NULL) {
        s->next = 0;
    }
}

int proto_seq_take(ProtoSeq *s, uint32_t seq)
{
    if (s == NULL) {
        return PROTO_E_ARG;
    }
    if (s->next > 0xFFFFFFFFu || (uint64_t)seq != s->next) {
        return PROTO_E_SEQ;
    }
    s->next++;
    return PROTO_OK;
}

uint32_t proto_max_len(uint8_t type)
{
    return (type == PT_DATA || type == PT_FRAME) ? PROTO_MAX_LEN_BULK : PROTO_MAX_LEN_CMD;
}

int proto_has_tag(uint8_t type, int authed)
{
    return (authed != 0 && type != PT_DATA) ? 1 : 0;
}

size_t proto_frame_size(const ProtoHeader *h, int authed)
{
    if (h == NULL || h->len > proto_max_len(h->type)) {
        return 0;
    }
    return (size_t)PROTO_HEADER_LEN + h->len + (proto_has_tag(h->type, authed) ? PROTO_TAG_LEN : 0u);
}

int proto_header_encode(uint8_t out[PROTO_HEADER_LEN], const ProtoHeader *h)
{
    if (out == NULL || h == NULL) {
        return PROTO_E_ARG;
    }
    if (h->len > proto_max_len(h->type)) {
        return PROTO_E_LEN;
    }
    out[0] = (uint8_t)'M';
    out[1] = (uint8_t)'3';
    out[2] = (uint8_t)PROTO_VERSION;
    out[3] = h->type;
    put_u32(out + 4, h->seq);
    put_u32(out + 8, h->len);
    put_u16(out + 12, h->flags);
    put_u16(out + 14, 0);
    return PROTO_OK;
}

int proto_header_decode(const uint8_t in[PROTO_HEADER_LEN], ProtoHeader *h)
{
    ProtoHeader t;
    if (in == NULL || h == NULL) {
        return PROTO_E_ARG;
    }
    if (in[0] != (uint8_t)'M' || in[1] != (uint8_t)'3') {
        return PROTO_E_MAGIC;
    }
    if (in[2] != (uint8_t)PROTO_VERSION) {
        return PROTO_E_VERSION;
    }
    t.type = in[3];
    t.seq = get_u32(in + 4);
    t.len = get_u32(in + 8);
    t.flags = get_u16(in + 12);
    if (t.len > proto_max_len(t.type)) {
        return PROTO_E_LEN;
    }
    if (get_u16(in + 14) != 0u) {
        return PROTO_E_RESERVED;
    }
    *h = t;
    return PROTO_OK;
}

int proto_tag(const uint8_t key[PROTO_KEY_LEN], uint8_t dir, const uint8_t header[PROTO_HEADER_LEN],
              const uint8_t *payload, size_t len, uint8_t out[PROTO_TAG_LEN])
{
    HmacCtx ctx;
    uint8_t mac[HMAC_SHA256_LEN];
    int rc = 0;
    if (key == NULL || header == NULL || out == NULL || !dir_ok(dir) || (payload == NULL && len > 0)) {
        return PROTO_E_ARG;
    }
    rc |= hmac_init(&ctx, key, PROTO_KEY_LEN);
    rc |= hmac_update(&ctx, &dir, 1);
    rc |= hmac_update(&ctx, header, PROTO_HEADER_LEN);
    rc |= hmac_update(&ctx, payload, len);
    rc |= hmac_final(&ctx, mac);
    if (rc != 0) {
        hmac_wipe(&ctx, sizeof ctx);
        hmac_wipe(mac, sizeof mac);
        return PROTO_E_ARG;
    }
    memcpy(out, mac, PROTO_TAG_LEN);
    hmac_wipe(mac, sizeof mac);
    return PROTO_OK;
}

int proto_encode(uint8_t *out, size_t cap, size_t *written, uint8_t dir, const uint8_t *key, ProtoSeq *tx,
                 const ProtoHeader *h, const uint8_t *payload)
{
    ProtoHeader w;
    size_t total;
    int rc;
    if (out == NULL || written == NULL || tx == NULL || h == NULL || !dir_ok(dir) ||
        (payload == NULL && h->len > 0)) {
        return PROTO_E_ARG;
    }
    if (h->len > proto_max_len(h->type)) {
        return PROTO_E_LEN;
    }
    if (tx->next > 0xFFFFFFFFu) {
        return PROTO_E_SEQ;
    }
    w = *h;
    w.seq = (uint32_t)tx->next;
    total = proto_frame_size(&w, key != NULL);
    if (total == 0u || total > cap) {
        return PROTO_E_SPACE;
    }
    rc = proto_header_encode(out, &w);
    if (rc != PROTO_OK) {
        return rc;
    }
    if (w.len > 0u && payload != out + PROTO_HEADER_LEN) { /* payload already built in place (a download chunk) */
        memcpy(out + PROTO_HEADER_LEN, payload, w.len);
    }
    if (proto_has_tag(w.type, key != NULL)) {
        rc = proto_tag(key, dir, out, out + PROTO_HEADER_LEN, w.len, out + PROTO_HEADER_LEN + w.len);
        if (rc != PROTO_OK) {
            return rc;
        }
    }
    tx->next++;
    *written = total;
    return PROTO_OK;
}

int proto_decode(const uint8_t *in, size_t n, uint8_t sender_dir, const uint8_t *key, ProtoSeq *rx,
                 ProtoHeader *h, const uint8_t **payload, size_t *consumed)
{
    ProtoHeader t;
    size_t total;
    int rc;
    if (in == NULL || rx == NULL || h == NULL || payload == NULL || consumed == NULL || !dir_ok(sender_dir)) {
        return PROTO_E_ARG;
    }
    if (n < PROTO_HEADER_LEN) {
        *consumed = PROTO_HEADER_LEN;
        return PROTO_NEED_MORE;
    }
    rc = proto_header_decode(in, &t);
    if (rc != PROTO_OK) {
        return rc;
    }
    total = proto_frame_size(&t, key != NULL);
    if (n < total) {
        *consumed = total;
        return PROTO_NEED_MORE;
    }
    if (proto_has_tag(t.type, key != NULL)) {
        uint8_t want[PROTO_TAG_LEN];
        rc = proto_tag(key, sender_dir, in, in + PROTO_HEADER_LEN, t.len, want);
        if (rc != PROTO_OK) {
            return rc;
        }
        if (hmac_ct_equal(want, in + PROTO_HEADER_LEN + t.len, PROTO_TAG_LEN) == 0) {
            return PROTO_E_TAG;
        }
    }
    rc = proto_seq_take(rx, t.seq);
    if (rc != PROTO_OK) {
        return rc;
    }
    *h = t;
    *payload = in + PROTO_HEADER_LEN;
    *consumed = total;
    return PROTO_OK;
}

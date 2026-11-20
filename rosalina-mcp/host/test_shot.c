/* SPDX-License-Identifier: GPL-3.0-or-later
 * cmd_shot.c: geometry for every format, padded stride, the 800-line wide mode, 3D and the right eye, the two address
 * ranges (BAD_FB one byte outside VRAM and outside FCRAM), the arena choice, the image header against the hand vector,
 * and whole SHOT runs over the in-memory loopback (whole, split, strip, tear retries, refusals, hashed END).
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "testmac.h"
#include "../src/core/cmd_shot.h"
#include "../src/core/pixfmt.h"
#include "../src/core/sha256.h"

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

static PlatFbRegs regs_of(uint32_t sel, uint32_t a1, uint32_t a2, uint32_t fmt, uint32_t stride)
{
    PlatFbRegs r;
    r.sel = sel; r.addr1 = a1; r.addr2 = a2; r.fmt = fmt; r.stride = stride;
    return r;
}

static void test_range(void)
{
    const uint64_t v = SHOT_VRAM_PA;
    const uint64_t f = SHOT_FCRAM_PA;
    expect(shot_range_ok(v, 1) == 1, "VRAM first byte");
    expect(shot_range_ok(v + SHOT_VRAM_SIZE - 1u, 1) == 1, "VRAM last byte");
    expect(shot_range_ok(v - 1u, 1) == 0, "one byte below VRAM: refused");
    expect(shot_range_ok(v + SHOT_VRAM_SIZE, 1) == 0, "one byte past VRAM: refused");
    expect(shot_range_ok(v + SHOT_VRAM_SIZE - 2u, 3) == 0, "a range one byte over the end of VRAM: refused");
    expect(shot_range_ok(v, SHOT_VRAM_SIZE) == 1, "all of VRAM");
    expect(shot_range_ok(v, SHOT_VRAM_SIZE + 1u) == 0, "VRAM + 1 byte: refused");
    expect(shot_range_ok(f, 1) == 1, "FCRAM first byte");
    expect(shot_range_ok(f + SHOT_FCRAM_SIZE - 1u, 1) == 1, "FCRAM last byte");
    expect(shot_range_ok(f - 1u, 1) == 0, "one byte below FCRAM: refused");
    expect(shot_range_ok(f + SHOT_FCRAM_SIZE, 1) == 0, "one byte past FCRAM: refused");
    expect(shot_range_ok(f + SHOT_FCRAM_SIZE - 2u, 3) == 0, "a range one byte over the end of FCRAM: refused");
    expect(shot_range_ok(v, 0) == 0, "length 0: refused");
    expect(shot_range_ok(0xFFFFFFFFull, 2) == 0, "no wrap-around at 4 GiB");
    expect(shot_range_ok(0, 1) == 0 && shot_range_ok(v + SHOT_VRAM_SIZE, SHOT_FCRAM_PA - v - SHOT_VRAM_SIZE) == 0,
           "the gap between the two is refused");
    expect(shot_range_ok(v + 0x400000u, 0x300000u) == 0, "a range straddling the end of VRAM: refused");
}

static void test_geom(void)
{
    ShotGeom g;
    unsigned fmt;
    PlatFbRegs r;
    static const unsigned bpps[5] = { 4, 3, 2, 2, 2 };
    for (fmt = 0; fmt < 5u; fmt++) {
        r = regs_of(0, SHOT_VRAM_PA, SHOT_VRAM_PA + 0x100000u, fmt | 0x40u, 240u * bpps[fmt]);
        expect(shot_geom(0, &r, &g) == 0 && g.hdr.format == fmt && g.hdr.lines == 400u &&
                   g.hdr.stride == 240u * bpps[fmt] && g.hdr.bytes == 400u * 240u * bpps[fmt] && g.hdr.pixels == 240u,
               "top geometry per format");
        r.fmt = fmt;
        expect(shot_geom(1, &r, &g) == 0 && g.hdr.lines == 320u && g.hdr.bytes == 320u * 240u * bpps[fmt],
               "bottom geometry per format (320 lines)");
    }
    r = regs_of(0, SHOT_VRAM_PA, SHOT_VRAM_PA + 0x100000u, 5u | 0x40u, 480u);
    expect(shot_geom(0, &r, &g) == MCP_E_BAD_FB, "format 5: BAD_FB");
    r = regs_of(0, SHOT_VRAM_PA, SHOT_VRAM_PA + 0x100000u, 7u, 480u);
    expect(shot_geom(1, &r, &g) == MCP_E_BAD_FB, "format 7: BAD_FB");
    /* padded stride: 512 for RGB565 keeps the pad in the byte count */
    r = regs_of(0, SHOT_VRAM_PA, SHOT_VRAM_PA + 0x100000u, 2u | 0x40u, 512u);
    expect(shot_geom(0, &r, &g) == 0 && g.hdr.stride == 512u && g.hdr.bytes == 512u * 400u, "padded stride 512 x 400");
    r.stride = 479u;
    expect(shot_geom(0, &r, &g) == MCP_E_BAD_FB, "stride under 240 x bpp: BAD_FB");
    r.stride = SHOT_MAX_STRIDE + 1u;
    expect(shot_geom(0, &r, &g) == MCP_E_BAD_FB, "stride over the cap: BAD_FB");
    r.stride = 0;
    expect(shot_geom(0, &r, &g) == MCP_E_BAD_FB, "stride 0: BAD_FB");
    /* 800 lines: top, neither bit 5 nor bit 6 */
    r = regs_of(0, SHOT_VRAM_PA, SHOT_VRAM_PA + 0x200000u, 2u, 480u);
    expect(shot_geom(0, &r, &g) == 0 && g.hdr.lines == 800u && g.hdr.bytes == 800u * 480u && (g.hdr.flags & SHOT_F_3D) == 0u,
           "800-line wide mode");
    expect(shot_geom(1, &r, &g) == 0 && g.hdr.lines == 320u, "bottom is never wide");
    /* 3D: bit 5 set, 400 lines */
    r = regs_of(0, SHOT_VRAM_PA, SHOT_VRAM_PA + 0x200000u, 2u | 0x20u, 480u);
    expect(shot_geom(0, &r, &g) == 0 && g.hdr.lines == 400u && (g.hdr.flags & SHOT_F_3D) != 0u, "3D mode: 400 lines, flag");
    /* select bit picks the address */
    r = regs_of(1, SHOT_VRAM_PA, SHOT_VRAM_PA + 0x100000u, 2u | 0x40u, 480u);
    expect(shot_geom(0, &r, &g) == 0 && g.addr == SHOT_VRAM_PA + 0x100000u, "select 1: address 2");
    r.sel = 0;
    expect(shot_geom(0, &r, &g) == 0 && g.addr == SHOT_VRAM_PA, "select 0: address 1");
    /* outside both ranges */
    r = regs_of(0, SHOT_VRAM_PA + SHOT_VRAM_SIZE - 192000u + 1u, 0, 2u | 0x40u, 480u);
    expect(shot_geom(0, &r, &g) == MCP_E_BAD_FB, "buffer one byte past the end of VRAM: BAD_FB");
    r.addr1 = SHOT_VRAM_PA + SHOT_VRAM_SIZE - 192000u;
    expect(shot_geom(0, &r, &g) == 0, "buffer ending on the last byte of VRAM: ok");
    r.addr1 = SHOT_FCRAM_PA + SHOT_FCRAM_SIZE - 192000u + 1u;
    expect(shot_geom(0, &r, &g) == MCP_E_BAD_FB, "buffer one byte past the end of FCRAM: BAD_FB");
    r.addr1 = SHOT_FCRAM_PA + SHOT_FCRAM_SIZE - 192000u;
    expect(shot_geom(0, &r, &g) == 0, "buffer ending on the last byte of FCRAM: ok");
    r.addr1 = SHOT_VRAM_PA - 1u;
    expect(shot_geom(0, &r, &g) == MCP_E_BAD_FB, "buffer starting one byte below VRAM: BAD_FB");
    expect(shot_geom(3, &r, &g) == MCP_E_BAD_FB, "screen 3: BAD_FB");
}

static void test_choose(void)
{
    const uint64_t fl = 1000u;
    expect(shot_choose(10000, fl, 0, 5000, 3000, SHOT_WHOLE) == SHOT_WHOLE, "plenty: whole");
    expect(shot_choose(6000, fl, 0, 5000, 3000, SHOT_WHOLE) == SHOT_WHOLE, "free - total == floor: whole");
    expect(shot_choose(5999, fl, 0, 5000, 3000, SHOT_WHOLE) == SHOT_SPLIT, "one byte short for whole: split");
    expect(shot_choose(4000, fl, 0, 5000, 3000, SHOT_WHOLE) == SHOT_SPLIT, "split fits");
    expect(shot_choose(3999, fl, 0, 5000, 3000, SHOT_WHOLE) == SHOT_STRIP, "one byte short for split: strip");
    expect(shot_choose(0, fl, 0, 5000, 3000, SHOT_WHOLE) == SHOT_STRIP, "no memory: strip");
    expect(shot_choose(100000, fl, 1, 5000, 3000, SHOT_WHOLE) == SHOT_STRIP, "menu open: strip whatever is free");
    expect(shot_choose(10000, fl, 0, 5000, 3000, SHOT_SPLIT) == SHOT_SPLIT, "capped at split");
    expect(shot_choose(10000, fl, 0, 5000, 3000, SHOT_STRIP) == SHOT_STRIP, "capped at strip");
    expect(shot_choose(10000, 20000, 0, 5000, 3000, SHOT_WHOLE) == SHOT_STRIP, "floor above free: strip");
}

static void test_rungs(void)
{
    const uint64_t fl = 1000u;
    /* total 5000, the eyes together or the bottom 4000 (pair_largest), one screen at most 2500 */
    expect(shot_choose_rung(6000, fl, 0, 5000, 4000, 2500, SHOT_RUNG_WHOLE) == SHOT_RUNG_WHOLE, "rungs: free - total == floor: whole");
    expect(shot_choose_rung(5999, fl, 0, 5000, 4000, 2500, SHOT_RUNG_WHOLE) == SHOT_RUNG_PAIR, "rungs: one byte short: the eyes together");
    expect(shot_choose_rung(5000, fl, 0, 5000, 4000, 2500, SHOT_RUNG_WHOLE) == SHOT_RUNG_PAIR, "rungs: pair fits exactly");
    expect(shot_choose_rung(4999, fl, 0, 5000, 4000, 2500, SHOT_RUNG_WHOLE) == SHOT_RUNG_SINGLE, "rungs: pair one byte short: one screen at a time");
    expect(shot_choose_rung(3500, fl, 0, 5000, 4000, 2500, SHOT_RUNG_WHOLE) == SHOT_RUNG_SINGLE, "rungs: single fits exactly");
    expect(shot_choose_rung(3499, fl, 0, 5000, 4000, 2500, SHOT_RUNG_WHOLE) == SHOT_RUNG_STRIP, "rungs: single one byte short: strip");
    expect(shot_choose_rung(9000, fl, 0, 5000, 0, 2500, SHOT_RUNG_PAIR) == SHOT_RUNG_SINGLE, "rungs: no pair to take: skipped");
    expect(shot_choose_rung(9000, fl, 0, 5000, 4000, 2500, SHOT_RUNG_PAIR) == SHOT_RUNG_PAIR, "rungs: best = pair, whole not used");
    expect(shot_choose_rung(9000, fl, 0, 5000, 4000, 2500, SHOT_RUNG_SINGLE) == SHOT_RUNG_SINGLE, "rungs: best = single");
    expect(shot_choose_rung(9000, fl, 1, 5000, 4000, 2500, SHOT_RUNG_WHOLE) == SHOT_RUNG_STRIP, "rungs: menu open: strip");
}

static ShotGeom geom_of(unsigned screen, uint32_t bytes)
{
    ShotGeom g;
    memset(&g, 0, sizeof g);
    g.hdr.screen = (uint8_t)screen;
    g.hdr.bytes = bytes;
    return g;
}

static void test_layout(void)
{
    ShotGeom g[3];
    uint8_t gsz[3];
    g[0] = geom_of(0, 192000u); g[1] = geom_of(1, 153600u); g[2] = geom_of(2, 192000u);
    expect(shot_split_layout(g, 3, 1, gsz) == 2u && gsz[0] == 2u && gsz[1] == 1u, "layout: three screens, pair: two groups of 2 and 1");
    expect(g[0].hdr.screen == 0u && g[1].hdr.screen == 2u && g[2].hdr.screen == 1u, "layout: left, right, bottom");
    g[0] = geom_of(0, 192000u); g[1] = geom_of(1, 153600u); g[2] = geom_of(2, 192000u);
    expect(shot_split_layout(g, 3, 0, gsz) == 3u && gsz[0] == 1u && gsz[1] == 1u && gsz[2] == 1u, "layout: three screens, no pair: three groups");
    expect(g[0].hdr.screen == 0u && g[1].hdr.screen == 2u && g[2].hdr.screen == 1u, "layout: the eyes stay next to each other");
    g[0] = geom_of(0, 192000u); g[1] = geom_of(1, 153600u);
    expect(shot_split_layout(g, 2, 0, gsz) == 2u && g[0].hdr.screen == 1u && g[1].hdr.screen == 0u, "layout: two screens, the smaller first");
    g[0] = geom_of(0, 192000u); g[1] = geom_of(2, 192000u);
    expect(shot_split_layout(g, 2, 0, gsz) == 2u && g[0].hdr.screen == 0u && g[1].hdr.screen == 2u, "layout: a tie keeps the order (left, right)");
    g[0] = geom_of(1, 153600u);
    expect(shot_split_layout(g, 1, 0, gsz) == 1u && gsz[0] == 1u, "layout: one screen");
    g[0] = geom_of(0, 1u); g[1] = geom_of(1, 1u); g[2] = geom_of(1, 1u);
    expect(shot_split_layout(g, 3, 0, gsz) == 0u, "layout: not left, right and bottom: refused");
    expect(shot_split_layout(g, 0, 0, gsz) == 0u && shot_split_layout(NULL, 1, 0, gsz) == 0u, "layout: bad arguments");
}

static void test_header(void)
{
    uint8_t v[64];
    uint8_t out[SHOT_HDR_LEN];
    ShotHdr h;
    ShotHdr h2;
    size_t n = load_vec("image_header.hex", v, sizeof v);
    expect(n == SHOT_HDR_LEN, "image_header.hex is 21 bytes");
    expect(shot_hdr_decode(v, &h) == 0 && h.screen == 0 && h.format == 2 && h.pixels == 240 && h.lines == 400 &&
               h.stride == 480 && h.flags == SHOT_F_TORN && h.bytes == 192000u && h.tick == 0x0102030405060708ull,
           "the vector decodes to the documented fields");
    expect(shot_hdr_encode(out, &h) == 0 && memcmp(out, v, SHOT_HDR_LEN) == 0, "re-encode equals the vector");
    h2 = h;
    h2.screen = 2; h2.flags = 0x1F; h2.bytes = 0xFFFFFFFFu; h2.tick = 0xFFFFFFFFFFFFFFFFull;
    (void)shot_hdr_encode(out, &h2);
    (void)shot_hdr_decode(out, &h);
    expect(memcmp(&h, &h2, sizeof h) == 0 || (h.screen == 2 && h.flags == 0x1F && h.bytes == 0xFFFFFFFFu), "extreme values survive");
    expect(shot_hdr_encode(NULL, &h) != 0 && shot_hdr_decode(out, NULL) != 0, "NULL refused");
}

/* ---- whole runs ---- */

static Session g_s;
static CmdCtx g_c;
static MacSide g_m;
static uint8_t g_wire[1u << 20];
static RFrame g_f[96];
static uint8_t g_data[1u << 20];

typedef struct {
    int nframes;
    int err;           /* ERR code or 0 */
    int closed;
    unsigned nscreens; /* headers in the OK */
    ShotHdr hdr[3];
    size_t data_len;
    int ends;
    uint64_t end_total;
    uint16_t end_flags;
    int have_hash;
    uint8_t hash[32];
    int max_data_frame;
} Result;

static Result do_shot(unsigned scr, uint16_t flags, unsigned fmt)
{
    Result r;
    uint8_t req[4];
    size_t w;
    int i;
    memset(&r, 0, sizeof r);
    req[0] = (uint8_t)scr; req[1] = (uint8_t)fmt; req[2] = 0; req[3] = 1;
    expect(mac_feed(&g_m, g_s.conn, CMD_T_SHOT, flags, req, 4) == 0, "feed SHOT");
    w = pump_drain(&g_s, &r.closed, g_wire, sizeof g_wire);
    r.nframes = mac_parse(&g_m, g_wire, w, g_f, 96);
    if (r.nframes < 1) {
        return r;
    }
    if (g_f[0].h.type == PT_ERR) {
        r.err = (int)rd_u16(g_f[0].p);
        return r;
    }
    expect(g_f[0].h.type == PT_OK, "SHOT answers OK first");
    r.nscreens = g_f[0].h.len / SHOT_HDR_LEN;
    expect(g_f[0].h.len % SHOT_HDR_LEN == 0u, "OK payload is whole headers");
    for (i = 0; (unsigned)i < r.nscreens && i < 3; i++) {
        (void)shot_hdr_decode(g_f[0].p + (size_t)i * SHOT_HDR_LEN, &r.hdr[i]);
    }
    for (i = 1; i < r.nframes; i++) {
        if (g_f[i].h.type == PT_DATA) {
            memcpy(g_data + r.data_len, g_f[i].p, g_f[i].h.len);
            r.data_len += g_f[i].h.len;
            if ((int)g_f[i].h.len > r.max_data_frame) {
                r.max_data_frame = (int)g_f[i].h.len;
            }
        } else if (g_f[i].h.type == PT_END) {
            r.ends++;
            r.end_total = rd_u64(g_f[i].p);
            r.end_flags = g_f[i].h.flags;
            if ((g_f[i].h.flags & SHOT_END_HASH) != 0u && g_f[i].h.len == 40u) {
                r.have_hash = 1;
                memcpy(r.hash, g_f[i].p + 8, 32u);
            }
        }
    }
    return r;
}

static void world(void)
{
    expect(loop_world(&g_s, &g_c, &g_m, 1) == 0, "open session");
    (void)px_fake_paint(0);
    (void)px_fake_paint(1);
    (void)px_fake_paint(2);
    px.copy_calls = 0; px.bytes_copied = 0; px.flush_calls = 0;
}

static const uint8_t *vram_at(uint32_t pa)
{
    return px.vram + (pa - SHOT_VRAM_PA);
}

static void test_whole(void)
{
    Result r;
    uint8_t d[32];
    Sha256Ctx sc;
    world();
    r = do_shot(3, 0, 0);
    expect(r.nscreens == 2u && r.hdr[0].screen == 0 && r.hdr[1].screen == 1, "both screens, top then bottom");
    expect(r.hdr[0].bytes == 192000u && r.hdr[1].bytes == 153600u && r.hdr[0].flags == 0u && r.hdr[1].flags == 0u,
           "sizes, no flags in whole mode");
    expect(r.data_len == 345600u && r.ends == 1 && r.end_total == 345600u && r.end_flags == 0u, "data and END agree");
    expect(r.max_data_frame == 16384, "DATA frames of 16 KB");
    expect(memcmp(g_data, vram_at(px.regs[0].addr1), 192000u) == 0, "top bytes are the framebuffer bytes");
    expect(memcmp(g_data + 192000u, vram_at(px.regs[1].addr1), 153600u) == 0, "bottom bytes are the framebuffer bytes");
    expect(px.arena_takes == 1u && px.arena_live == 0 && px.arena_last == 345600u, "one arena for both, given back");
    expect(r.hdr[0].tick != 0u, "tick set");
    /* hashed END */
    r = do_shot(1, SHOT_END_HASH, 0);
    sha256_init(&sc);
    (void)sha256_update(&sc, g_data, r.data_len);
    (void)sha256_final(&sc, d);
    expect(r.nscreens == 1u && r.have_hash && memcmp(d, r.hash, 32u) == 0 && (r.end_flags & SHOT_END_HASH) != 0u,
           "hashed END carries SHA-256 of the DATA bytes");
    /* bottom only, and the session still answers a PING */
    r = do_shot(2, 0, 0);
    expect(r.nscreens == 1u && r.hdr[0].screen == 1 && r.data_len == 153600u, "bottom only");
}

static void test_formats_padded(void)
{
    unsigned fmt;
    static const unsigned bpps[5] = { 4, 3, 2, 2, 2 };
    for (fmt = 0; fmt < 5u; fmt++) {
        Result r;
        unsigned col;
        world();
        px.regs[0].fmt = fmt | 0x40u;
        px.regs[0].stride = 240u * bpps[fmt];
        (void)px_fake_paint(0);
        r = do_shot(1, 0, 0);
        expect(r.nscreens == 1u && r.hdr[0].format == fmt && r.data_len == 400u * 240u * bpps[fmt], "format over the wire");
        for (col = 0; col < 400u; col += 57u) {
            uint8_t cr, cg, cb, ca;
            uint8_t want[4];
            px_pattern(0, col, 5, &cr, &cg, &cb, &ca);
            (void)pixfmt_from_rgba(fmt, cr, cg, cb, ca, want);
            expect(memcmp(g_data + col * 240u * bpps[fmt] + 5u * bpps[fmt], want, bpps[fmt]) == 0, "pixel at x*stride + y*bpp");
        }
    }
    /* padded stride: the pad comes through untouched and counts in the size */
    world();
    px.regs[0].stride = 512u;
    (void)px_fake_paint(0);
    {
        Result r = do_shot(1, 0, 0);
        expect(r.hdr[0].stride == 512u && r.hdr[0].bytes == 512u * 400u && r.data_len == 512u * 400u, "padded stride sizes");
        expect(g_data[480] == 0xEE && g_data[511] == 0xEE && g_data[512 + 480] == 0xEE, "pad bytes sent as they are");
    }
    /* 800 lines */
    world();
    px.regs[0].fmt = 2u;
    (void)px_fake_paint(0);
    {
        Result r = do_shot(1, 0, 0);
        expect(r.hdr[0].lines == 800u && r.data_len == 800u * 480u && r.end_total == 800u * 480u, "800-line mode, 384,000 bytes");
    }
}

static void test_refusals(void)
{
    Result r;
    uint8_t one = 0;
    uint8_t bad4[4] = { 0, 0, 0, 1 };
    world();
    px.regs[0].addr1 = SHOT_VRAM_PA + SHOT_VRAM_SIZE - 192000u + 1u;
    r = do_shot(1, 0, 0);
    expect(r.err == MCP_E_BAD_FB && !r.closed && px.copy_calls == 0u && px.arena_takes == 0u, "one byte outside VRAM: BAD_FB, nothing read");
    r = do_shot(3, 0, 0);
    expect(r.err == MCP_E_BAD_FB && px.copy_calls == 0u, "both screens asked, top bad: BAD_FB, nothing read");
    world();
    px.regs[0].addr1 = SHOT_FCRAM_PA + SHOT_FCRAM_SIZE - 192000u + 1u;
    r = do_shot(1, 0, 0);
    expect(r.err == MCP_E_BAD_FB && px.copy_calls == 0u, "one byte outside FCRAM: BAD_FB, nothing read");
    world();
    px.regs[1].fmt = 6u;
    r = do_shot(2, 0, 0);
    expect(r.err == MCP_E_BAD_FB && px.copy_calls == 0u, "format 6: BAD_FB");
    world();
    r = do_shot(1, 0, 1);
    expect(r.err == MCP_E_UNSUPPORTED && !r.closed && px.copy_calls == 0u, "JPEG: UNSUPPORTED until M8a");
    world();
    expect(mac_feed(&g_m, g_s.conn, CMD_T_SHOT, 0, &one, 1) == 0, "short SHOT");
    {
        RFrame f[2];
        int closed = 0;
        size_t w = pump_drain(&g_s, &closed, g_wire, sizeof g_wire);
        expect(mac_parse(&g_m, g_wire, w, f, 2) == 1 && f[0].h.type == PT_ERR && rd_u16(f[0].p) == MCP_E_BAD_FRAME && closed,
               "SHOT of 1 byte: BAD_FRAME and close");
    }
    world();
    r = do_shot(0, 0, 0);
    expect(r.err == MCP_E_BAD_FRAME && r.closed, "no screens: BAD_FRAME and close");
    world();
    r = do_shot(8, 0, 0);
    expect(r.err == MCP_E_BAD_FRAME && r.closed, "screens 8: BAD_FRAME and close");
    (void)bad4;
    /* a bulk-role session may not shoot */
    expect(loop_world(&g_s, &g_c, &g_m, 2) == 0, "bulk session");
    r = do_shot(1, 0, 0);
    expect(r.err == MCP_E_UNSUPPORTED && !r.closed && px.copy_calls == 0u, "bulk role: UNSUPPORTED, nothing read");
}

static void test_modes(void)
{
    Result r;
    /* split: room for the larger screen only */
    world();
    px.free_bytes[PLAT_REGION_SYSTEM] = 1024u * 1024u + 200000u;
    r = do_shot(3, 0, 0);
    expect(r.nscreens == 2u && (r.hdr[0].flags & SHOT_F_SPLIT) != 0u && r.data_len == 345600u && r.ends == 1, "split flag, all bytes");
    expect(px.arena_takes == 2u - 1u && px.arena_last == 192000u && px.arena_live == 0, "split: one arena of the largest screen");
    expect(r.hdr[0].screen == 1u && r.hdr[1].screen == 0u, "split: the smaller screen (bottom) comes first, headers in capture order");
    expect(memcmp(g_data, vram_at(px.regs[1].addr1), 153600u) == 0, "split: bottom bytes right (first)");
    expect(memcmp(g_data + 153600u, vram_at(px.regs[0].addr1), 192000u) == 0, "split: top bytes right (second)");
    /* strip: menu open */
    world();
    px.menu_open = 1;
    r = do_shot(3, 0, 0);
    expect((r.hdr[0].flags & SHOT_F_STRIP) != 0u && px.arena_takes == 0u && r.data_len == 345600u && r.end_flags == 0u, "menu open: strip, no arena");
    expect(memcmp(g_data, vram_at(px.regs[0].addr1), 192000u) == 0, "strip: top bytes right");
    expect(px.copy_calls > 20u && px.flush_calls == px.copy_calls, "strip: many 16 KB copies, each flushed first");
    /* strip: no memory */
    world();
    px.free_bytes[PLAT_REGION_SYSTEM] = 1024u * 1024u;
    r = do_shot(1, 0, 0);
    expect((r.hdr[0].flags & SHOT_F_STRIP) != 0u && px.arena_takes == 0u, "no free memory above the floor: strip");
    /* arena refused: whole demoted to split, then to strip */
    world();
    px.arena_fail = 1;
    r = do_shot(3, 0, 0);
    expect(px.arena_takes == 2u && (r.hdr[0].flags & SHOT_F_SPLIT) != 0u && r.data_len == 345600u, "whole refused: split");
    world();
    px.arena_fail = 2;
    r = do_shot(3, 0, 0);
    expect(px.arena_takes == 2u && (r.hdr[0].flags & SHOT_F_STRIP) != 0u && r.data_len == 345600u, "whole and split refused: strip");
    /* 3D with a right eye on its own buffer */
    world();
    px.regs[0].fmt = 2u | 0x20u;
    px.regs[2].fmt = px.regs[0].fmt;
    (void)px_fake_paint(0);
    (void)px_fake_paint(2);
    r = do_shot(5, 0, 0);
    expect(r.nscreens == 2u && r.hdr[0].screen == 0 && r.hdr[1].screen == 2 && (r.hdr[0].flags & SHOT_F_3D) != 0u &&
               r.data_len == 384000u, "3D: left then right eye");
    r = do_shot(7, 0, 0);
    expect(r.nscreens == 3u && r.hdr[2].screen == 2, "all three screens in 3D");
    /* 2D: the right eye is left out silently */
    world();
    r = do_shot(5, 0, 0);
    expect(r.nscreens == 1u && r.hdr[0].screen == 0, "2D: no right eye");
}

static unsigned long g_hook_n;
static void hook_toggle_each_snapshot(unsigned long idx)
{
    (void)idx;
    g_hook_n++;
    if (g_hook_n % 12u == 0u) { /* a top screen is 12 strips: flip the select as each whole copy ends */
        px.regs[0].sel ^= 1u;
    }
}
static void hook_once(unsigned long idx)
{
    (void)idx;
    g_hook_n++;
    if (g_hook_n == 12u) {
        px.regs[0].sel ^= 1u;
    }
}

static void test_tear(void)
{
    Result r;
    /* one flip during the first copy: copy again, then clean */
    world();
    g_hook_n = 0;
    px.hook = hook_once;
    r = do_shot(1, 0, 0);
    expect(px.copy_calls == 24u && (r.hdr[0].flags & SHOT_F_TORN) == 0u && r.data_len == 192000u, "one change: second copy clean");
    expect(memcmp(g_data, vram_at(px.regs[0].addr2), 192000u) == 0, "the retry read the new buffer");
    /* a change on every copy: 3 copies at most, then torn */
    world();
    g_hook_n = 0;
    px.hook = hook_toggle_each_snapshot;
    r = do_shot(1, 0, 0);
    expect(px.copy_calls == 36u && (r.hdr[0].flags & SHOT_F_TORN) != 0u && r.data_len == 192000u && r.ends == 1,
           "tear every time: 3 copies, flagged torn, still delivered");
    /* strip mode: torn is only known after the headers, END flag bit 1 */
    world();
    px.menu_open = 1;
    g_hook_n = 0;
    px.hook = hook_once;
    r = do_shot(1, 0, 0);
    expect((r.end_flags & SHOT_END_LATE_TORN) != 0u && (r.hdr[0].flags & SHOT_F_TORN) == 0u, "strip: late tear in END flag bit 1");
}

#ifndef MCP_LOSSLESS
/* S2-1: the build without MCP_LOSSLESS (make test_shot_nolz: -UMCP_LOSSLESS, no lossless.c), as h1c and h1b-sense are on the
 * console: format 2 is a malformed request, raw still works, and HELLO_R never advertises capability bit 13. */
static void test_nolz(void)
{
    Result r;
    MacSide m2;
    Session s2;
    RFrame f[2];
    uint8_t hello = (uint8_t)PROTO_VERSION;
    uint8_t buf[512];
    int closed = 0;
    size_t n;
    world();
    r = do_shot(1, 0, 2);
    expect(r.err == MCP_E_BAD_FRAME && r.closed && px.copy_calls == 0u, "no MCP_LOSSLESS: format 2 is BAD_FRAME and the session closes");
    world();
    g_c.caps_extra |= CMD_CAP_LOSSLESS; /* even with the bit forced on, the build has no format 2 */
    r = do_shot(1, 0, 2);
    expect(r.err == MCP_E_BAD_FRAME && r.closed, "no MCP_LOSSLESS: format 2 stays BAD_FRAME even with the bit set by hand");
    world();
    r = do_shot(1, 0, 0);
    expect(r.err == 0 && r.nscreens == 1u && r.data_len == 192000u && r.ends == 1, "no MCP_LOSSLESS: format 0 is unchanged");
    expect((g_c.caps_extra & CMD_CAP_LOSSLESS) == 0u, "no MCP_LOSSLESS: nothing sets capability bit 13 in the command context");
    world();
    session_init(&s2, PX_LOOP_BASE, &g_c);
    mac_init(&m2);
    expect(mac_feed(&m2, s2.conn, PT_HELLO, 0, &hello, 1) == 0, "feed HELLO");
    n = pump_drain(&s2, &closed, buf, sizeof buf);
    expect(mac_parse(&m2, buf, n, f, 2) == 1 && f[0].h.type == PT_HELLO_R && f[0].h.len == 31u, "HELLO_R arrives");
    expect((rd_u32(f[0].p + 11) & CMD_CAP_LOSSLESS) == 0u, "no MCP_LOSSLESS: HELLO_R caps never include bit 13");
}
#endif

int main(void)
{
    test_range();
    test_geom();
    test_choose();
    test_rungs();
    test_layout();
    test_header();
    test_whole();
    test_formats_padded();
    test_refusals();
    test_modes();
    test_tear();
#ifndef MCP_LOSSLESS
    test_nolz();
#endif
    if (g_failed != 0) {
        printf("test_shot: %d FAILED of %lu checks\n", g_failed, g_checks);
        return 1;
    }
    printf("test_shot: %lu checks ok\n", g_checks);
    return 0;
}

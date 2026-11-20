/* SPDX-License-Identifier: GPL-3.0-or-later
 * The lossless screenshot format (SHOT format 2, lossless.c and the glue in cmd_shot.c): byte-equal with the Python model
 * (tools/lossless_pregate.py, through the fixtures tools/gen_lossless_vectors.py writes), a reference decoder written here from
 * the opcode description (round trip), both depths, both screens, whole, split and strip runs, a padded stride, formats without
 * a coder (raw blocks), raw-fallback strips and the worst case, the missing capability bit, and the hashed END.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "testmac.h"
#include "../src/core/cmd_shot.h"
#include "../src/core/lossless.h"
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

#define MAXPIX 600000u
static uint8_t g_pix[2][MAXPIX];  /* [0] top, [1] bottom */
static uint8_t g_dec[MAXPIX];
static uint8_t g_wr[2][MAXPIX + 4096u];

/* ---- the generator, the twin of gen_pixels in tools/gen_lossless_vectors.py ---- */

static uint32_t g_xs;
static uint32_t xs_next(void)
{
    uint32_t x = g_xs;
    x ^= x << 13;
    x ^= x >> 17;
    x ^= x << 5;
    g_xs = x;
    return x;
}

static void gen_pixels(uint8_t *out, unsigned bpp, unsigned lines, unsigned mode, uint32_t seed)
{
    unsigned pal[8][3];
    unsigned base[3];
    unsigned i, ln, x;
    g_xs = seed != 0u ? seed : 1u;
    for (i = 0; i < 8u; i++) {
        pal[i][0] = xs_next() & 255u;
        pal[i][1] = xs_next() & 255u;
        pal[i][2] = xs_next() & 255u;
    }
    base[0] = xs_next() & 255u;
    base[1] = xs_next() & 255u;
    base[2] = xs_next() & 255u;
    for (ln = 0; ln < lines; ln++) {
        for (x = 0; x < 240u; x++) {
            unsigned m = (mode != 4u) ? mode : (ln / LZ_STRIP_LINES) % 4u;
            unsigned r, g, b;
            uint32_t v;
            if (m == 0u) {
                r = base[0]; g = base[1]; b = base[2];
                if (xs_next() % 97u == 0u) {
                    r = (r + 1u) & 255u;
                }
            } else if (m == 1u) {
                v = xs_next();
                r = v & 255u; g = (v >> 8) & 255u; b = (v >> 16) & 255u;
            } else if (m == 2u) {
                r = (x * 2u + ln) & 255u; g = (x + 3u * ln) & 255u; b = (x * 5u + ln * 7u) & 255u;
                if (xs_next() % 13u == 0u) {
                    b = (b + (xs_next() & 3u)) & 255u;
                }
            } else {
                const unsigned *c;
                v = xs_next();
                c = ((v & 7u) < 5u) ? pal[(v >> 3) & 7u] : pal[0];
                r = c[0]; g = c[1]; b = c[2];
            }
            if (bpp == 3u) {
                *out++ = (uint8_t)b; *out++ = (uint8_t)g; *out++ = (uint8_t)r;
            } else {
                unsigned w = ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3);
                *out++ = (uint8_t)(w & 255u); *out++ = (uint8_t)(w >> 8);
            }
        }
    }
}

/* ---- the encoder used directly: the wire of one screen of unpadded pixels ---- */

static size_t wire_direct(const uint8_t *pix, unsigned bpp, unsigned lines, uint8_t *out)
{
    size_t n = 0;
    unsigned l0;
    for (l0 = 0; l0 < lines; l0 += LZ_STRIP_LINES) {
        unsigned nl = (lines - l0 < LZ_STRIP_LINES) ? (lines - l0) : LZ_STRIP_LINES;
        uint32_t raw = nl * 240u * bpp;
        LzEnc e;
        unsigned l;
        int32_t len;
        lz_begin(&e, bpp, out + n + 3, raw - 3u);
        for (l = 0; l < nl; l++) {
            lz_line(&e, pix + (size_t)(l0 + l) * 240u * bpp);
        }
        len = lz_end(&e);
        if (len >= 0) {
            out[n] = 1u;
            out[n + 1] = (uint8_t)(len & 255);
            out[n + 2] = (uint8_t)(len >> 8);
            n += 3u + (size_t)len;
        } else {
            out[n] = 0u;
            memcpy(out + n + 1, pix + (size_t)l0 * 240u * bpp, raw);
            n += 1u + raw;
        }
    }
    return n;
}

/* ---- the reference decoder, from the opcode description (not from lossless.c) ---- */

/* Returns the bytes of pixels written, or (size_t)-1 on a malformed stream. */
static size_t ref_decode(const uint8_t *w, size_t wn, unsigned bpp, unsigned lines, uint8_t *out)
{
    size_t pos = 0, o = 0;
    unsigned l0;
    for (l0 = 0; l0 < lines; l0 += 16u) {
        unsigned nl = (lines - l0 < 16u) ? (lines - l0) : 16u;
        size_t raw = (size_t)nl * 240u * bpp;
        if (pos >= wn) {
            return (size_t)-1;
        }
        if (w[pos] == 0u) {
            if (wn - pos - 1u < raw) {
                return (size_t)-1;
            }
            memcpy(out + o, w + pos + 1, raw);
            pos += 1u + raw;
            o += raw;
        } else if (w[pos] == 1u) {
            size_t len, end, made = 0;
            unsigned idx[64][3];
            unsigned pr = 0, pg = 0, pb = 0;
            unsigned i;
            if (wn - pos < 3u) {
                return (size_t)-1;
            }
            len = (size_t)w[pos + 1] | ((size_t)w[pos + 2] << 8);
            pos += 3u;
            if (wn - pos < len) {
                return (size_t)-1;
            }
            end = pos + len;
            for (i = 0; i < 64u; i++) {
                idx[i][0] = idx[i][1] = idx[i][2] = 0u;
            }
            while (made < (size_t)nl * 240u) {
                unsigned r, g, b, c, run = 1u;
                if (pos >= end) {
                    return (size_t)-1;
                }
                c = w[pos++];
                r = pr; g = pg; b = pb;
                if (c == 0xFEu) {
                    if (bpp == 3u) {
                        if (end - pos < 3u) { return (size_t)-1; }
                        r = w[pos]; g = w[pos + 1]; b = w[pos + 2];
                        pos += 3u;
                    } else {
                        unsigned v;
                        if (end - pos < 2u) { return (size_t)-1; }
                        v = (unsigned)w[pos] | ((unsigned)w[pos + 1] << 8);
                        pos += 2u;
                        r = (v >> 11) & 31u; g = (v >> 5) & 63u; b = v & 31u;
                    }
                } else if (c == 0xFFu) {
                    return (size_t)-1; /* 0xFF is not an opcode (runs end at 0xFD, 0xFE is the raw pixel) */
                } else if (c >= 0xC0u) {
                    run = (c & 0x3Fu) + 1u; /* 110rrrrr: the field is run - 1 */
                } else if (c >= 0x80u) {
                    int dg = (int)(c & 63u) - 32;
                    unsigned d2;
                    if (pos >= end) { return (size_t)-1; }
                    d2 = w[pos++];
                    r = (unsigned)((int)pr + dg + (int)(d2 >> 4) - 8);
                    g = (unsigned)((int)pg + dg);
                    b = (unsigned)((int)pb + dg + (int)(d2 & 15u) - 8);
                } else if (c >= 0x40u) {
                    r = (unsigned)((int)pr + (int)((c >> 4) & 3u) - 2);
                    g = (unsigned)((int)pg + (int)((c >> 2) & 3u) - 2);
                    b = (unsigned)((int)pb + (int)(c & 3u) - 2);
                } else {
                    r = idx[c][0]; g = idx[c][1]; b = idx[c][2];
                }
                if (bpp == 3u) {
                    r &= 255u; g &= 255u; b &= 255u;
                }
                if (c >= 0x40u && (c < 0xC0u || c == 0xFEu)) { /* every opcode but index and run stores its pixel */
                    unsigned h = (r * 3u + g * 5u + b * 7u) & 63u;
                    idx[h][0] = r; idx[h][1] = g; idx[h][2] = b;
                }
                if (made + run > (size_t)nl * 240u) {
                    return (size_t)-1;
                }
                while (run-- != 0u) {
                    if (bpp == 3u) {
                        out[o++] = (uint8_t)b; out[o++] = (uint8_t)g; out[o++] = (uint8_t)r;
                    } else {
                        unsigned v = (r << 11) | (g << 5) | b;
                        out[o++] = (uint8_t)(v & 255u); out[o++] = (uint8_t)(v >> 8);
                    }
                    made++;
                }
                pr = r; pg = g; pb = b;
            }
            if (pos != end) {
                return (size_t)-1;
            }
        } else {
            return (size_t)-1;
        }
    }
    return (pos == wn) ? o : (size_t)-1;
}

static void sha_hex(const uint8_t *p, size_t n, char *hex)
{
    Sha256Ctx sc;
    uint8_t d[32];
    unsigned i;
    sha256_init(&sc);
    (void)sha256_update(&sc, p, n);
    (void)sha256_final(&sc, d);
    for (i = 0; i < 32u; i++) {
        sprintf(hex + 2u * i, "%02x", d[i]);
    }
}

/* ---- the harness (as test_shot.c) ---- */

static Session g_s;
static CmdCtx g_c;
static MacSide g_m;
static uint8_t g_wire[1u << 21];
static RFrame g_f[512];
static uint8_t g_data[1u << 21];

typedef struct {
    int nframes, err, closed;
    unsigned nscreens;
    ShotHdr hdr[3];
    size_t data_len;
    int ends;
    uint64_t end_total;
    uint16_t end_flags;
    int have_hash;
    uint8_t hash[32];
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
    r.nframes = mac_parse(&g_m, g_wire, w, g_f, 512);
    if (r.nframes < 1) {
        return r;
    }
    if (g_f[0].h.type == PT_ERR) {
        r.err = (int)rd_u16(g_f[0].p);
        return r;
    }
    expect(g_f[0].h.type == PT_OK, "SHOT answers OK first");
    r.nscreens = g_f[0].h.len / SHOT_HDR_LEN;
    for (i = 0; (unsigned)i < r.nscreens && i < 3; i++) {
        (void)shot_hdr_decode(g_f[0].p + (size_t)i * SHOT_HDR_LEN, &r.hdr[i]);
    }
    for (i = 1; i < r.nframes; i++) {
        if (g_f[i].h.type == PT_DATA) {
            memcpy(g_data + r.data_len, g_f[i].p, g_f[i].h.len);
            r.data_len += g_f[i].h.len;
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

static void world(int lossless_bit)
{
    expect(loop_world(&g_s, &g_c, &g_m, 1) == 0, "open session");
    if (lossless_bit) {
        g_c.caps_extra |= CMD_CAP_LOSSLESS;
    }
}

/* Put pixels (unpadded lines of 240 x bpp) into the screen's framebuffer: register format fmt, the given stride, pad bytes 0xEE. */
static void put_screen(unsigned scr, unsigned fmt, unsigned stride, const uint8_t *pix, unsigned lines)
{
    unsigned bpp = pixfmt_bpp(fmt);
    unsigned l;
    uint8_t *fb;
    px.regs[scr].fmt = fmt | (scr == 0u ? 0x40u : 0u);
    px.regs[scr].stride = stride;
    fb = px.vram + (px.regs[scr].addr1 - SHOT_VRAM_PA);
    for (l = 0; l < lines; l++) {
        memcpy(fb + (size_t)l * stride, pix + (size_t)l * 240u * bpp, 240u * bpp);
        memset(fb + (size_t)l * stride + 240u * bpp, 0xEE, stride - 240u * bpp);
    }
}

/* ---- the tests ---- */

static void test_cases_vs_model(void)
{
    FILE *f = fopen("lossless_vectors.txt", "r");
    char line[400];
    int n = 0;
    expect(f != NULL, "lossless_vectors.txt opens");
    while (f != NULL && fgets(line, sizeof line, f) != NULL) {
        char name[32], hex[128], mine[80];
        unsigned bpp, lines, mode;
        unsigned long seed, wl;
        size_t got;
        if (line[0] == '#') {
            continue;
        }
        if (sscanf(line, "%31s %u %u %u %lu %lu %127s", name, &bpp, &lines, &mode, &seed, &wl, hex) != 7) {
            expect(0, "vector line parses");
            continue;
        }
        gen_pixels(g_pix[0], bpp, lines, mode, (uint32_t)seed);
        got = wire_direct(g_pix[0], bpp, lines, g_wr[0]);
        sha_hex(g_wr[0], got, mine);
        printf("  %-8s %u bpp %3u lines: %7lu bytes (%5.1f%% of raw)\n", name, bpp, lines, (unsigned long)got,
               100.0 * (double)got / (double)((size_t)lines * 240u * bpp));
        expect(got == wl, name);
        expect(strcmp(mine, hex) == 0, "wire equals the model's, byte for byte (sha256)");
        expect(ref_decode(g_wr[0], got, bpp, lines, g_dec) == (size_t)lines * 240u * bpp &&
                   memcmp(g_dec, g_pix[0], (size_t)lines * 240u * bpp) == 0,
               "round trip through the reference decoder");
        n++;
    }
    if (f != NULL) {
        fclose(f);
    }
    expect(n == 14, "14 generated cases");
}

typedef struct {
    unsigned screen, bpp, lines;
    char name[9];
    size_t wlen;
    long off;
} Rec;
static Rec g_rec[64];
static unsigned g_nrec;
static uint8_t *g_bin;
static size_t g_binlen;

/* The committed lossless_scenes.sha pins every stored record (the .bin is generated, not committed): a drifted regeneration
 * fails here instead of silently becoming the new truth. */
static void check_scene_sums(void)
{
    FILE *f = fopen("lossless_scenes.sha", "r");
    char line[400];
    unsigned i = 0;
    expect(f != NULL, "lossless_scenes.sha opens");
    while (f != NULL && fgets(line, sizeof line, f) != NULL) {
        char name[32], hex[128], mine[80];
        unsigned screen, bpp, lines;
        unsigned long wl;
        if (line[0] == '#') {
            continue;
        }
        if (sscanf(line, "%u %u %u %31s %lu %127s", &screen, &bpp, &lines, name, &wl, hex) != 6) {
            expect(0, "scene sum line parses");
            continue;
        }
        if (i >= g_nrec) {
            expect(0, "scene sums: more lines than stored screens");
            break;
        }
        sha_hex(g_bin + g_rec[i].off, g_rec[i].wlen, mine);
        expect(g_rec[i].screen == screen && g_rec[i].bpp == bpp && g_rec[i].lines == lines && strcmp(g_rec[i].name, name) == 0 &&
                   g_rec[i].wlen == wl && strcmp(mine, hex) == 0,
               "scene record equals its committed length and sha256 (regenerate drift fails here)");
        i++;
    }
    if (f != NULL) {
        fclose(f);
    }
    expect(i == g_nrec, "one committed sum per stored screen");
}

static void load_bin(void)
{
    FILE *f = fopen("lossless_vectors.bin", "rb");
    size_t pos = 6;
    unsigned i, cnt;
    long sz;
    if (f == NULL) {
        printf("lossless_vectors.bin is missing: run python3 -I tools/gen_lossless_vectors.py first\n");
    }
    expect(f != NULL, "lossless_vectors.bin opens");
    if (f == NULL) {
        return;
    }
    fseek(f, 0, SEEK_END);
    sz = ftell(f);
    fseek(f, 0, SEEK_SET);
    g_bin = (uint8_t *)malloc((size_t)sz);
    g_binlen = (g_bin != NULL) ? fread(g_bin, 1, (size_t)sz, f) : 0;
    fclose(f);
    expect(g_binlen == (size_t)sz && memcmp(g_bin, "LZV1", 4) == 0, "bin magic");
    cnt = (unsigned)g_bin[4] | ((unsigned)g_bin[5] << 8);
    for (i = 0; i < cnt && i < 64u && pos + 16u <= g_binlen; i++) {
        Rec *r = &g_rec[g_nrec];
        r->screen = g_bin[pos];
        r->bpp = g_bin[pos + 1];
        r->lines = (unsigned)g_bin[pos + 2] | ((unsigned)g_bin[pos + 3] << 8);
        memcpy(r->name, g_bin + pos + 4, 8);
        r->name[8] = 0;
        r->wlen = (size_t)g_bin[pos + 12] | ((size_t)g_bin[pos + 13] << 8) | ((size_t)g_bin[pos + 14] << 16) |
                  ((size_t)g_bin[pos + 15] << 24);
        r->off = (long)(pos + 16u);
        pos += 16u + r->wlen;
        g_nrec++;
    }
    expect(g_nrec == 16u && pos == g_binlen, "16 stored screens");
    check_scene_sums();
}

static void test_scenes(void)
{
    unsigned i;
    for (i = 0; i < g_nrec; i++) {
        const Rec *r = &g_rec[i];
        const uint8_t *w = g_bin + r->off;
        size_t raw = (size_t)r->lines * 240u * r->bpp;
        size_t dn = ref_decode(w, r->wlen, r->bpp, r->lines, g_dec);
        Result res;
        unsigned fmt = (r->bpp == 3u) ? PIX_BGR8 : PIX_RGB565;
        size_t mine;
        expect(dn == raw, "scene: the reference decoder reads the model's wire");
        if (dn != raw) {
            continue;
        }
        mine = wire_direct(g_dec, r->bpp, r->lines, g_wr[0]);
        expect(mine == r->wlen && memcmp(g_wr[0], w, mine) == 0, "scene: our encoder equals the model, byte for byte");
        /* through the whole SHOT, in each of its three modes */
        {
            unsigned mode;
            for (mode = 0; mode < 3u; mode++) {
                world(1);
                if (mode == 1u) {
                    px.free_bytes[PLAT_REGION_SYSTEM] = 1024u * 1024u + 200000u;
                } else if (mode == 2u) {
                    px.menu_open = 1;
                }
                (void)px_fake_paint(r->screen);
                put_screen(r->screen, fmt, 240u * r->bpp, g_dec, r->lines);
                res = do_shot(r->screen == 0u ? 1u : 2u, 0, 2);
                expect(res.nscreens == 1u && res.hdr[0].format == LZ_FMT_BASE + fmt && res.hdr[0].lines == r->lines &&
                           res.hdr[0].bytes == raw && res.hdr[0].stride == 240u * r->bpp && res.hdr[0].pixels == 240u,
                       "scene: header names the format, the decoded size and the unpadded stride");
                expect(res.data_len == r->wlen && res.ends == 1 && res.end_total == r->wlen && memcmp(g_data, w, r->wlen) == 0,
                       "scene: SHOT bytes equal the model's wire (whole, split, strip)");
            }
        }
    }
}

static void test_synthetic_shot(void)
{
    static const struct { const char *name; unsigned bpp, mode; uint32_t seed; } sc[] = {
        { "flat", 3, 0, 11 }, { "noise", 3, 1, 13 }, { "mix", 2, 4, 20 }, { "mix", 3, 4, 19 }, { "grad", 2, 2, 16 }, { "pal", 2, 3, 18 },
    };
    unsigned k, mode;
    for (k = 0; k < sizeof sc / sizeof sc[0]; k++) {
        unsigned bpp = sc[k].bpp;
        unsigned fmt = (bpp == 3u) ? PIX_BGR8 : PIX_RGB565;
        size_t wt, wb;
        gen_pixels(g_pix[0], bpp, 400, sc[k].mode, sc[k].seed);
        gen_pixels(g_pix[1], bpp, 320, sc[k].mode, sc[k].seed + 100u);
        wt = wire_direct(g_pix[0], bpp, 400, g_wr[0]);
        wb = wire_direct(g_pix[1], bpp, 320, g_wr[1]);
        for (mode = 0; mode < 4u; mode++) {
            Result r;
            world(1);
            if (mode == 1u) {
                px.free_bytes[PLAT_REGION_SYSTEM] = 1024u * 1024u + (bpp == 3u ? 300000u : 200000u); /* split: room for the larger screen */
            } else if (mode == 2u) {
                px.menu_open = 1; /* strip */
            } else if (mode == 3u) {
                px.arena_fail = 1; /* whole refused */
            }
            (void)px_fake_paint(0);
            (void)px_fake_paint(1);
            put_screen(0, fmt, 240u * bpp, g_pix[0], 400);
            put_screen(1, fmt, 240u * bpp, g_pix[1], 320);
            r = do_shot(3, 0, 2);
            expect(r.nscreens == 2u && r.data_len == wt + wb && r.end_total == wt + wb && r.ends == 1, "both screens: sizes and END agree");
            if (r.nscreens != 2u || r.data_len != wt + wb || r.end_total != wt + wb || r.ends != 1) {
                printf("  case %s bpp %u mode %u: err %d nscreens %u data %lu end %lu ends %d want %lu\n", sc[k].name, bpp, mode, r.err,
                       r.nscreens, (unsigned long)r.data_len, (unsigned long)r.end_total, r.ends, (unsigned long)(wt + wb));
            }
            if (r.nscreens == 2u) {
                const uint8_t *a = (r.hdr[0].screen == 0u) ? g_wr[0] : g_wr[1];
                size_t an = (r.hdr[0].screen == 0u) ? wt : wb;
                const uint8_t *b = (r.hdr[0].screen == 0u) ? g_wr[1] : g_wr[0];
                size_t bn = (r.hdr[0].screen == 0u) ? wb : wt;
                expect(r.data_len == an + bn && memcmp(g_data, a, an) == 0 && memcmp(g_data + an, b, bn) == 0,
                       "both screens: each screen's blocks equal the model's, in header order");
                expect((mode == 2u) == ((r.hdr[0].flags & SHOT_F_STRIP) != 0u), "the strip flag follows the rung");
                expect((mode == 1u || mode == 3u) == ((r.hdr[0].flags & SHOT_F_SPLIT) != 0u), "the split flag follows the rung");
            }
        }
    }
}

static void test_worst_case(void)
{
    size_t n, strips = 25, raw = 400u * 240u * 3u;
    char hex[80];
    Result r;
    gen_pixels(g_pix[0], 3, 400, 1, 99);
    n = wire_direct(g_pix[0], 3, 400, g_wr[0]);
    expect(n == raw + strips, "worst case (noise): raw plus one byte a strip");
    gen_pixels(g_pix[0], 2, 400, 1, 98);
    n = wire_direct(g_pix[0], 2, 400, g_wr[0]);
    expect(n == 400u * 240u * 2u + strips, "worst case 16-bit: raw plus one byte a strip");
    /* through the console, strip mode, with a hashed END */
    world(1);
    px.menu_open = 1;
    (void)px_fake_paint(0);
    put_screen(0, PIX_RGB565, 480, g_pix[0], 400);
    r = do_shot(1, SHOT_END_HASH, 2);
    expect(r.data_len == n && memcmp(g_data, g_wr[0], n) == 0 && r.end_total == n, "noise through strip mode: raw blocks, bytes equal");
    sha_hex(g_data, r.data_len, hex);
    {
        char got[80];
        unsigned i;
        for (i = 0; i < 32u; i++) {
            sprintf(got + 2u * i, "%02x", r.hash[i]);
        }
        expect(r.have_hash && strcmp(got, hex) == 0, "hashed END carries the SHA-256 of the bytes sent (the wire)");
    }
    /* a strip of one colour and one of noise in the same screen: the tag per strip */
    gen_pixels(g_pix[0], 3, 400, 4, 7);
    n = wire_direct(g_pix[0], 3, 400, g_wr[0]);
    {
        unsigned raws = 0, coded = 0;
        size_t p = 0;
        unsigned l0;
        for (l0 = 0; l0 < 400u; l0 += 16u) {
            unsigned nl = (400u - l0 < 16u) ? (400u - l0) : 16u;
            if (g_wr[0][p] == 0u) {
                raws++;
                p += 1u + nl * 720u;
            } else {
                coded++;
                p += 3u + (size_t)g_wr[0][p + 1] + ((size_t)g_wr[0][p + 2] << 8);
            }
        }
        expect(raws > 0u && coded > 0u && p == n, "a screen with coded and raw strips side by side");
    }
}

static void test_padded_and_other_formats(void)
{
    Result r;
    size_t n;
    unsigned fmt;
    /* 16-bit with a stride of 512: the pad is dropped, the header says 480 */
    gen_pixels(g_pix[0], 2, 400, 4, 31);
    n = wire_direct(g_pix[0], 2, 400, g_wr[0]);
    {
        unsigned mode;
        for (mode = 0; mode < 2u; mode++) {
            world(1);
            px.menu_open = (int)mode;
            (void)px_fake_paint(0);
            put_screen(0, PIX_RGB565, 512, g_pix[0], 400);
            r = do_shot(1, 0, 2);
            expect(r.hdr[0].stride == 480u && r.hdr[0].bytes == 400u * 480u && r.data_len == n && memcmp(g_data, g_wr[0], n) == 0,
                   "padded stride 512: pad dropped, bytes equal (whole and strip)");
        }
    }
    /* 24-bit with a stride of 768 in strip mode */
    gen_pixels(g_pix[0], 3, 400, 4, 32);
    n = wire_direct(g_pix[0], 3, 400, g_wr[0]);
    world(1);
    px.menu_open = 1;
    (void)px_fake_paint(0);
    put_screen(0, PIX_BGR8, 768, g_pix[0], 400);
    r = do_shot(1, 0, 2);
    expect(r.data_len == n && memcmp(g_data, g_wr[0], n) == 0, "24-bit padded stride 768, strip mode");
    /* a stride too wide for the 4-line read: strip mode refuses cleanly before the headers */
    world(1);
    px.menu_open = 1;
    (void)px_fake_paint(0);
    px.regs[0].stride = 2000u;
    r = do_shot(1, 0, 2);
    expect(r.err == MCP_E_BAD_FB && !r.closed, "strip mode, stride 2000: BAD_FB, session stays open");
    /* formats without a coder: raw blocks, tag 0 */
    for (fmt = 0; fmt < 5u; fmt++) {
        unsigned bpp = pixfmt_bpp(fmt);
        size_t raw = 400u * 240u * bpp, p = 0, o = 0;
        unsigned l0, mode;
        if (fmt == PIX_BGR8 || fmt == PIX_RGB565) {
            continue;
        }
        gen_pixels(g_pix[0], bpp, 400, 4, 40u + fmt); /* bpp 4 (RGBA8): gen packs as 565; any bytes do */
        if (bpp == 4u) {
            memset(g_pix[0] + 400u * 240u * 2u, 0x5A, raw - 400u * 240u * 2u);
        }
        for (mode = 0; mode < 2u; mode++) {
            world(1);
            px.menu_open = (int)mode;
            (void)px_fake_paint(0);
            put_screen(0, fmt, 240u * bpp, g_pix[0], 400);
            r = do_shot(1, 0, 2);
            expect(r.hdr[0].format == LZ_FMT_BASE + fmt && r.hdr[0].bytes == raw && r.data_len == raw + 25u && r.end_total == raw + 25u,
                   "format without a coder: raw blocks, raw plus one byte a strip");
            p = 0; o = 0;
            for (l0 = 0; l0 < 400u && p < r.data_len; l0 += 16u) {
                unsigned nl = (400u - l0 < 16u) ? (400u - l0) : 16u;
                if (g_data[p] != 0u || memcmp(g_data + p + 1, g_pix[0] + o, (size_t)nl * 240u * bpp) != 0) {
                    break;
                }
                p += 1u + (size_t)nl * 240u * bpp;
                o += (size_t)nl * 240u * bpp;
            }
            expect(o == raw && p == r.data_len, "format without a coder: every block is tag 0 and the pixels");
        }
    }
    /* 800 lines (wide mode), 16-bit */
    gen_pixels(g_pix[0], 2, 800, 4, 33);
    n = wire_direct(g_pix[0], 2, 800, g_wr[0]);
    world(1);
    (void)px_fake_paint(0);
    px.regs[0].fmt = PIX_RGB565;
    px.regs[0].stride = 480u;
    put_screen(0, PIX_RGB565, 480, g_pix[0], 800);
    px.regs[0].fmt = PIX_RGB565; /* neither bit 5 nor bit 6: 800 lines */
    r = do_shot(1, 0, 2);
    expect(r.hdr[0].lines == 800u && r.hdr[0].bytes == 800u * 480u && r.data_len == n && memcmp(g_data, g_wr[0], n) == 0,
           "800-line wide mode");
}

static void test_refusals(void)
{
    Result r;
    uint8_t req[4] = { 1, 2, 0, 1 };
    size_t w;
    int closed = 0;
    /* no capability bit: UNSUPPORTED, nothing read, the session stays open and answers on */
    world(0);
    (void)px_fake_paint(0);
    r = do_shot(1, 0, 2);
    expect(r.err == MCP_E_UNSUPPORTED && !r.closed && px.copy_calls == 0u && px.arena_takes == 0u, "no bit 13: UNSUPPORTED, nothing read");
    r = do_shot(1, 0, 0);
    expect(r.err == 0 && r.nscreens == 1u && r.hdr[0].format == PIX_RGB565 && r.data_len == 192000u, "no bit 13: a raw SHOT still works");
    /* the bit shows in HELLO_R's caps */
    /* format 3 stays BAD_FRAME */
    world(1);
    req[1] = 3;
    expect(mac_feed(&g_m, g_s.conn, CMD_T_SHOT, 0, req, 4) == 0, "feed format 3");
    w = pump_drain(&g_s, &closed, g_wire, sizeof g_wire);
    {
        RFrame f[2];
        expect(mac_parse(&g_m, g_wire, w, f, 2) == 1 && f[0].h.type == PT_ERR && rd_u16(f[0].p) == MCP_E_BAD_FRAME && closed,
               "format 3: BAD_FRAME and close");
    }
    /* a bulk-role session may not shoot, lossless or not */
    expect(loop_world(&g_s, &g_c, &g_m, 2) == 0, "bulk session");
    g_c.caps_extra |= CMD_CAP_LOSSLESS;
    r = do_shot(1, 0, 2);
    expect(r.err == MCP_E_UNSUPPORTED && !r.closed && px.copy_calls == 0u, "bulk role: UNSUPPORTED");
    /* the capability constant */
    expect(CMD_CAP_LOSSLESS == 0x2000u, "bit 13");
    expect(lz_fmt_ok(PIX_BGR8) && lz_fmt_ok(PIX_RGB565) && !lz_fmt_ok(PIX_RGBA8) && !lz_fmt_ok(PIX_RGB5A1) && !lz_fmt_ok(PIX_RGBA4),
           "coders exist for BGR8 and RGB565 only");
}

static void test_corners(void)
{
    /* runs: 62 equal pixels flush, 63 is 62 + 1, a run over the end of a strip, and a strip of one colour is tiny */
    LzEnc e;
    uint8_t out[64];
    uint8_t line[480];
    int32_t n;
    memset(line, 0, sizeof line);
    lz_begin(&e, 2, out, sizeof out);
    lz_line(&e, line); /* 240 pixels equal to the initial (0,0,0): runs of 62 x 3 + 54 */
    n = lz_end(&e);
    expect(n == 4 && out[0] == 0xC0u + 61u && out[1] == 0xC0u + 61u && out[2] == 0xC0u + 61u && out[3] == 0xC0u + 53u,
           "240 black pixels: runs of 62, 62, 62, 54");
    /* cap too small: -1 and no write past it */
    memset(out, 0xAB, sizeof out);
    lz_begin(&e, 2, out, 2);
    lz_line(&e, line);
    n = lz_end(&e);
    expect(n == -1 && out[2] == 0xABu && out[3] == 0xABu, "output over cap: -1, nothing written past it");
    /* 24-bit wrap: 0x00 -> 0xFF is a difference of -1 (QOI wraps), a small diff */
    {
        uint8_t px[240u * 3u];
        memset(px, 0, sizeof px);
        px[0] = 0xFFu; px[1] = 0xFFu; px[2] = 0xFFu; /* b, g, r of the first pixel = 255 */
        lz_begin(&e, 3, out, sizeof out);
        lz_line(&e, px);
        n = lz_end(&e);
        expect(n > 1 && out[0] == (0x40u | (1u << 4) | (1u << 2) | 1u), "24-bit: 0 to 255 wraps to -1 (small difference)");
    }
    /* the coded-or-raw boundary: wire_direct gives the encoder cap raw-3, so a body of exactly cap bytes is coded and one more
     * byte falls back to raw. Same edge here on one noisy line: cap == n codes, cap == n-1 does not. */
    {
        uint8_t pxl[240u * 2u];
        uint8_t big[1200];
        int32_t full, again, under;
        gen_pixels(pxl, 2, 1, 1, 5);
        lz_begin(&e, 2, big, sizeof big);
        lz_line(&e, pxl);
        full = lz_end(&e);
        lz_begin(&e, 2, big, (uint32_t)full);
        lz_line(&e, pxl);
        again = lz_end(&e);
        lz_begin(&e, 2, big, (uint32_t)full - 1u);
        lz_line(&e, pxl);
        under = lz_end(&e);
        expect(full > 0 && again == full && under == -1, "cap == body length codes, one byte less falls back (-1)");
    }
    /* the reference decoder rejects 0xFF (a run of 64 must not creep in) */
    {
        /* one coded strip of 16 lines (3840 pixels): 60 codes of 0xFF would be 60 runs of 64 = exactly 3840 under the old
         * decoder (accepted), so only the 0xFF rule rejects it */
        uint8_t bad[3 + 60];
        bad[0] = 1; bad[1] = 60; bad[2] = 0;
        memset(bad + 3, 0xFF, 60);
        expect(ref_decode(bad, sizeof bad, 2, 16, g_dec) == (size_t)-1, "reference decoder: opcode 0xFF is rejected");
    }
}

int main(void)
{
    test_cases_vs_model();
    load_bin();
    if (g_bin != NULL) {
        test_scenes();
    }
    test_synthetic_shot();
    test_worst_case();
    test_padded_and_other_formats();
    test_refusals();
    test_corners();
    if (g_failed != 0) {
        printf("test_lossless: %d FAILED of %lu checks\n", g_failed, g_checks);
        return 1;
    }
    printf("test_lossless: %lu checks ok\n", g_checks);
    return 0;
}

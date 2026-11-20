/* SPDX-License-Identifier: GPL-3.0-or-later
 * jpeg.c (PLAN 5.5 host tests): 12 synthetic fixtures decoded by an independent baseline decoder written here (PSNR of at
 * least 30 dB at `high` against the BGR image the encoder was given), every console format code, strip input equal to
 * whole-image input byte for byte (chunk sizes 1, 7, 22 and all lines; and the vendor's own whole-image JPEGAddFrame),
 * half size against an independent 2 x 2 mean, quality order, an output buffer that is exactly full or one byte short,
 * a noisy worst case for the encoder's headroom, and golden CRC-32s of the outputs (so the 64-bit and the 32-bit
 * bit-writer, built as test_jpeg and test_jpeg32, must agree). Fixtures are synthetic only: no game content.
 * Optional: MCP_JPEG_DUMP=<dir> writes fixNN.jpg and fixNN.bgr (raw, w x h x 3) for an outside decoder (Pillow).
 */
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "../src/core/crc32.h"
#include "../src/core/jpeg.h"
#include "../src/core/pixfmt.h"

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

/* ---------------------------------------------------------------- fixtures */

typedef struct {
    unsigned w, h;
} Size;

#define NFIX 12u
static const Size k_sizes[NFIX] = { { 240, 400 }, { 240, 320 }, { 100, 37 }, { 17, 9 },   { 8, 8 },    { 16, 16 },
                                    { 251, 33 },  { 240, 64 },  { 120, 200 }, { 33, 65 }, { 1, 1 },    { 255, 17 } };

static int clampi(int v)
{
    return v < 0 ? 0 : (v > 255 ? 255 : v);
}

static int tri(int v, int period, int amp) /* triangle wave, 0..amp */
{
    int m = ((v % period) + period) % period;
    int half = period / 2;
    return (m < half ? m : period - m) * amp / half;
}

static uint32_t hash2(uint32_t x, uint32_t y)
{
    uint32_t h = x * 374761393u + y * 668265263u + 1013904223u;
    h = (h ^ (h >> 13)) * 1274126177u;
    return h ^ (h >> 16);
}

/* Natural-looking synthetic pictures: smooth gradients, soft edges, small noise. */
static void fx_pixel(unsigned idx, int x, int y, int w, int h, int *r, int *g, int *b)
{
    int nz = (int)(hash2((uint32_t)x, (uint32_t)y) % 5u) - 2;
    int dx = x - w / 2, dy = y - h / 2;
    switch (idx) {
    case 0: *r = x * 255 / (w > 1 ? w - 1 : 1); *g = y * 255 / (h > 1 ? h - 1 : 1); *b = 128; break;
    case 1: *r = (x + y) * 255 / (w + h); *g = 255 - *r; *b = tri(x + y, 512, 200); break;
    case 2: *r = 128 + tri((dx * dx + dy * dy) >> 4, 128, 100) - 50; *g = *r; *b = *r + 20; break;
    case 3: *r = 200 - ((dx * dx + dy * dy) >> 5); *g = 60 + (x * 2 & 127); *b = 100 + (y * 2 & 63); break;
    case 4: *r = 90 + x * 6 + nz; *g = 120 + y * 5 + nz; *b = 160 - x * 3 + nz; break;
    case 5: *r = 80 + tri(x, 16, 80); *g = 80 + tri(y, 16, 80); *b = 128; break;
    case 6: { int e = tri(x, 64, 64); int s = e > 32 ? 32 : e; *r = 60 + s * 4; *g = 100 + s * 2 + nz; *b = 200 - s * 3; break; }
    case 7: *r = *g = *b = x * 255 / (w > 1 ? w - 1 : 1); *r += nz; break;
    case 8: *r = x * 255 / (w > 1 ? w - 1 : 1); *g = y * 255 / (h > 1 ? h - 1 : 1); *b = (x + y) * 255 / (w + h); break;
    case 9: { int d = (dx * dx + dy * dy) >> 3; *r = 230 - d; *g = 200 - d; *b = 90 - d / 2; break; }
    case 10: *r = 128 + tri(x, 40, 60) - 30; *g = 128 + tri(y, 56, 60) - 30; *b = 128 + tri(x + y, 80, 60) - 30; break;
    default: *r = 100 + tri(x, 128, 100) + nz; *g = 100 + tri(y, 96, 100); *b = 100 + tri(x + 2 * y, 200, 100); break;
    }
    *r = clampi(*r);
    *g = clampi(*g);
    *b = clampi(*b);
}

/* Fixture idx in console format fmt: stored lines `stride` bytes apart (stride has 4 spare bytes), and the BGR image
 * those stored pixels mean (what the encoder must be given). */
typedef struct {
    unsigned w, h, fmt, stride;
    uint8_t *stored;
    uint8_t *bgr; /* w x h x 3 */
} Img;

static void img_make(Img *im, unsigned idx, unsigned fmt)
{
    unsigned x, y, bpp = pixfmt_bpp(fmt);
    im->w = k_sizes[idx].w;
    im->h = k_sizes[idx].h;
    im->fmt = fmt;
    im->stride = im->w * bpp + 4u;
    im->stored = calloc((size_t)im->stride * im->h, 1);
    im->bgr = calloc((size_t)im->w * im->h * 3u, 1);
    for (y = 0; y < im->h; y++) {
        for (x = 0; x < im->w; x++) {
            int r, g, b;
            fx_pixel(idx, (int)x, (int)y, (int)im->w, (int)im->h, &r, &g, &b);
            (void)pixfmt_from_rgba(fmt, (uint8_t)r, (uint8_t)g, (uint8_t)b, 255u, im->stored + (size_t)y * im->stride + x * bpp);
            (void)pixfmt_to_bgr8(fmt, im->stored + (size_t)y * im->stride + x * bpp, im->bgr + ((size_t)y * im->w + x) * 3u);
        }
    }
}

static void img_free(Img *im)
{
    free(im->stored);
    free(im->bgr);
}

/* ----------------------------------------------------------------- encode */

typedef struct {
    uint8_t *p;
    uint32_t len, cap;
    int calls_after_fail;
} Out;

static int sink_grow(void *ctx, const uint8_t *d, uint32_t n)
{
    Out *o = ctx;
    if (o->len + n > o->cap) {
        o->cap = (o->len + n) * 2u + 4096u;
        o->p = realloc(o->p, o->cap);
    }
    memcpy(o->p + o->len, d, n);
    o->len += n;
    return 0;
}

static uint8_t g_work[20000];

/* Encode im with the given chunking (lines per mj_feed call; 0 = all lines at once). Returns 0 and fills out. */
static int enc_img(const Img *im, unsigned q, unsigned sub, unsigned half, unsigned chunk, Out *out, uint32_t *peak)
{
    McpJpegStore *mem = malloc(sizeof *mem);
    McpJpeg *j;
    McpJpegCfg c;
    unsigned done = 0;
    int rc;
    memset(&c, 0, sizeof c);
    memset(out, 0, sizeof *out);
    c.width = (uint16_t)im->w;
    c.height = (uint16_t)im->h;
    c.fmt = (uint8_t)im->fmt;
    c.quality = (uint8_t)q;
    c.sub420 = (uint8_t)sub;
    c.half = (uint8_t)half;
    c.sink = sink_grow;
    c.sink_ctx = out;
    c.work = g_work;
    c.work_cap = sizeof g_work;
    rc = mj_begin(&j, mem, &c);
    while (rc == 0 && done < im->h) {
        unsigned n = (chunk == 0u || chunk > im->h - done) ? im->h - done : chunk;
        rc = mj_feed(j, im->stored + (size_t)done * im->stride, im->stride, n);
        done += n;
    }
    if (rc == 0) {
        uint32_t total = 0;
        rc = mj_end(j, &total);
        if (rc == 0 && total != out->len) {
            rc = -99;
        }
        if (peak != NULL) {
            *peak = mj_selftest_max_chunk(j);
        }
    }
    free(mem);
    return rc;
}

/* ---------------------------------------------------------------- decoder */

typedef struct {
    uint8_t bits[17];
    uint8_t val[256];
    int mincode[17], maxcode[18], valptr[17];
    int present;
} Huff;

typedef struct {
    const uint8_t *d;
    size_t n, pos;
    uint32_t acc;
    int cnt;
} BR;

static int br_bit(BR *b)
{
    if (b->cnt == 0) {
        int c;
        if (b->pos >= b->n) {
            return -1;
        }
        c = b->d[b->pos++];
        if (c == 0xFF) {
            if (b->pos < b->n && b->d[b->pos] == 0) {
                b->pos++;
            } else {
                return -1; /* a marker inside a segment */
            }
        }
        b->acc = (uint32_t)c;
        b->cnt = 8;
    }
    b->cnt--;
    return (int)((b->acc >> b->cnt) & 1u);
}

static int br_bits(BR *b, int n)
{
    int v = 0, i;
    for (i = 0; i < n; i++) {
        int x = br_bit(b);
        if (x < 0) {
            return -1;
        }
        v = (v << 1) | x;
    }
    return v;
}

static void huff_build(Huff *h)
{
    int code = 0, k = 0, l;
    for (l = 1; l <= 16; l++) {
        h->valptr[l] = k;
        h->mincode[l] = code;
        code += h->bits[l];
        k += h->bits[l];
        h->maxcode[l] = h->bits[l] ? code - 1 : -1;
        code <<= 1;
    }
    h->present = 1;
}

static int huff_dec(BR *b, const Huff *h)
{
    int code = 0, l;
    for (l = 1; l <= 16; l++) {
        int x = br_bit(b);
        if (x < 0) {
            return -1;
        }
        code = (code << 1) | x;
        if (h->maxcode[l] >= 0 && code <= h->maxcode[l] && code >= h->mincode[l]) {
            return h->val[h->valptr[l] + code - h->mincode[l]];
        }
    }
    return -1;
}

static const uint8_t ZZ[64] = { 0, 1, 8, 16, 9, 2, 3, 10, 17, 24, 32, 25, 18, 11, 4, 5, 12, 19, 26, 33, 40, 48, 41, 34, 27, 20, 13, 6, 7, 14, 21, 28,
                                35, 42, 49, 56, 57, 50, 43, 36, 29, 22, 15, 23, 30, 37, 44, 51, 58, 59, 52, 45, 38, 31, 39, 46, 53, 60, 61, 54, 47, 55, 62, 63 };

static void idct8(const int *in, uint8_t *out, int ostride)
{
    static double ct[8][8];
    static int init;
    double tmp[64];
    int u, v, x, y;
    if (!init) {
        for (x = 0; x < 8; x++) {
            for (u = 0; u < 8; u++) {
                ct[x][u] = (u == 0 ? sqrt(0.125) : 0.5) * cos((2 * x + 1) * u * 3.14159265358979323846 / 16.0);
            }
        }
        init = 1;
    }
    for (y = 0; y < 8; y++) { /* rows: tmp[y][x] = sum_u in[y][u] ct[x][u] */
        for (x = 0; x < 8; x++) {
            double s = 0;
            for (u = 0; u < 8; u++) {
                s += in[y * 8 + u] * ct[x][u];
            }
            tmp[y * 8 + x] = s;
        }
    }
    for (x = 0; x < 8; x++) {
        for (y = 0; y < 8; y++) {
            double s = 0;
            for (v = 0; v < 8; v++) {
                s += tmp[v * 8 + x] * ct[y][v];
            }
            out[y * ostride + x] = (uint8_t)clampi((int)lrint(s + 128.0));
        }
    }
}

/* Decodes a baseline JPEG with 3 components (Y 1x1 or 2x2) into a BGR image. Returns 0 or a negative code. */
static int dec_jpeg(const uint8_t *d, size_t n, unsigned *ow, unsigned *oh, uint8_t **bgr)
{
    int q[4][64];
    Huff hdc[4], hac[4];
    int comp_h[3], comp_v[3], comp_tq[3], td[3], ta[3];
    size_t pos = 2;
    unsigned W = 0, H = 0, ri = 0;
    int hmax = 1, vmax = 1;
    memset(q, 0, sizeof q);
    memset(hdc, 0, sizeof hdc);
    memset(hac, 0, sizeof hac);
    if (n < 4 || d[0] != 0xFF || d[1] != 0xD8 || d[n - 2] != 0xFF || d[n - 1] != 0xD9) {
        return -1;
    }
    for (;;) {
        unsigned m, len;
        if (pos + 4 > n || d[pos] != 0xFF) {
            return -2;
        }
        m = d[pos + 1];
        len = ((unsigned)d[pos + 2] << 8) | d[pos + 3];
        if (pos + 2 + len > n) {
            return -3;
        }
        if (m == 0xDB) {
            size_t p = pos + 4;
            while (p < pos + 2 + len) {
                int t = d[p] & 15, i;
                if ((d[p] >> 4) != 0 || t > 3) {
                    return -4;
                }
                for (i = 0; i < 64; i++) {
                    q[t][i] = d[p + 1 + (size_t)i];
                }
                p += 65;
            }
        } else if (m == 0xDD) {
            ri = ((unsigned)d[pos + 4] << 8) | d[pos + 5];
        } else if (m == 0xC0) {
            int i;
            H = ((unsigned)d[pos + 5] << 8) | d[pos + 6];
            W = ((unsigned)d[pos + 7] << 8) | d[pos + 8];
            if (d[pos + 4] != 8 || d[pos + 9] != 3) {
                return -5;
            }
            for (i = 0; i < 3; i++) {
                comp_h[i] = d[pos + 11 + (size_t)i * 3] >> 4;
                comp_v[i] = d[pos + 11 + (size_t)i * 3] & 15;
                comp_tq[i] = d[pos + 12 + (size_t)i * 3];
            }
            hmax = comp_h[0];
            vmax = comp_v[0];
        } else if (m == 0xC4) {
            size_t p = pos + 4;
            while (p < pos + 2 + len) {
                int tc = d[p] >> 4, th = d[p] & 15, i, tot = 0;
                Huff *h = (tc == 0) ? &hdc[th & 3] : &hac[th & 3];
                memset(h, 0, sizeof *h);
                for (i = 1; i <= 16; i++) {
                    h->bits[i] = d[p + (size_t)i];
                    tot += h->bits[i];
                }
                memcpy(h->val, d + p + 17, (size_t)tot);
                huff_build(h);
                p += 17 + (size_t)tot;
            }
        } else if (m == 0xDA) {
            int i;
            for (i = 0; i < 3; i++) {
                td[i] = d[pos + 6 + (size_t)i * 2] >> 4;
                ta[i] = d[pos + 6 + (size_t)i * 2] & 15;
            }
            pos += 2 + len;
            break;
        }
        pos += 2 + len;
    }
    {
        unsigned mw = 8u * (unsigned)hmax, mh = 8u * (unsigned)vmax;
        unsigned mcux = (W + mw - 1) / mw, mcuy = (H + mh - 1) / mh;
        unsigned pwid = mcux * mw, phei = mcuy * mh;
        uint8_t *plane[3];
        int pred[3] = { 0, 0, 0 };
        BR b = { d, n - 2, pos, 0, 0 };
        unsigned mx, my, cnt = 0, x, y;
        int c;
        for (c = 0; c < 3; c++) {
            plane[c] = calloc((size_t)pwid * phei, 1);
        }
        for (my = 0; my < mcuy; my++) {
            for (mx = 0; mx < mcux; mx++) {
                if (ri != 0 && cnt != 0 && cnt % ri == 0) { /* restart: align, expect FFDx */
                    b.cnt = 0;
                    if (b.pos + 2 > b.n || d[b.pos] != 0xFF || (d[b.pos + 1] & 0xF8) != 0xD0) {
                        return -6;
                    }
                    b.pos += 2;
                    pred[0] = pred[1] = pred[2] = 0;
                }
                cnt++;
                for (c = 0; c < 3; c++) {
                    int bv, bh;
                    for (bv = 0; bv < comp_v[c]; bv++) {
                        for (bh = 0; bh < comp_h[c]; bh++) {
                            int coef[64], k = 0, s, t;
                            memset(coef, 0, sizeof coef);
                            s = huff_dec(&b, &hdc[td[c]]);
                            if (s < 0 || s > 11) {
                                return -7;
                            }
                            t = s ? br_bits(&b, s) : 0;
                            if (t < 0) {
                                return -7;
                            }
                            if (s && t < (1 << (s - 1))) {
                                t += 1 - (1 << s);
                            }
                            pred[c] += t;
                            coef[0] = pred[c] * q[comp_tq[c]][0];
                            for (k = 1; k < 64;) {
                                int rs = huff_dec(&b, &hac[ta[c]]), r, sz, v;
                                if (rs < 0) {
                                    return -8;
                                }
                                r = rs >> 4;
                                sz = rs & 15;
                                if (sz == 0) {
                                    if (r == 15) {
                                        k += 16;
                                        continue;
                                    }
                                    break; /* EOB */
                                }
                                k += r;
                                if (k > 63) {
                                    return -9;
                                }
                                v = br_bits(&b, sz);
                                if (v < 0) {
                                    return -9;
                                }
                                if (v < (1 << (sz - 1))) {
                                    v += 1 - (1 << sz);
                                }
                                coef[ZZ[k]] = v * q[comp_tq[c]][k];
                                k++;
                            }
                            idct8(coef, plane[c] + (size_t)(my * (unsigned)comp_v[c] * 8u + (unsigned)bv * 8u) * (pwid / (unsigned)(hmax / comp_h[c])) +
                                            (mx * (unsigned)comp_h[c] * 8u + (unsigned)bh * 8u),
                                  (int)(pwid / (unsigned)(hmax / comp_h[c])));
                        }
                    }
                }
            }
        }
        *bgr = malloc((size_t)W * H * 3u);
        for (y = 0; y < H; y++) {
            for (x = 0; x < W; x++) {
                double Y = plane[0][(size_t)y * pwid + x];
                double Cb = plane[1][(size_t)(y / (unsigned)(vmax / comp_v[1])) * (pwid / (unsigned)(hmax / comp_h[1])) + x / (unsigned)(hmax / comp_h[1])] - 128.0;
                double Cr = plane[2][(size_t)(y / (unsigned)(vmax / comp_v[2])) * (pwid / (unsigned)(hmax / comp_h[2])) + x / (unsigned)(hmax / comp_h[2])] - 128.0;
                uint8_t *o = *bgr + ((size_t)y * W + x) * 3u;
                o[2] = (uint8_t)clampi((int)lrint(Y + 1.402 * Cr));
                o[1] = (uint8_t)clampi((int)lrint(Y - 0.344136 * Cb - 0.714136 * Cr));
                o[0] = (uint8_t)clampi((int)lrint(Y + 1.772 * Cb));
            }
        }
        for (c = 0; c < 3; c++) {
            free(plane[c]);
        }
        *ow = W;
        *oh = H;
    }
    return 0;
}

static double psnr(const uint8_t *a, const uint8_t *b, size_t n)
{
    double s = 0;
    size_t i;
    for (i = 0; i < n; i++) {
        double d = (double)a[i] - (double)b[i];
        s += d * d;
    }
    if (s == 0) {
        return 99.0;
    }
    return 10.0 * log10(255.0 * 255.0 * (double)n / s);
}

/* ------------------------------------------------------------------ tests */

/* Golden CRC-32 of the output of fixture i: format i % 5, high, 4:2:0, one call with all lines. */
static const uint32_t GOLDEN[NFIX] = {
    0xebc02a2a, 0x54be4e20, 0x3b7cdde4, 0x34ceefb7, 0x3b11a30d, 0xd359109e, 0xe7fc91f6, 0x8278f35b, 0xf0809f28, 0xa08cc59d, 0xd08f7d3a, 0x0e543d07
};

static void dump(const char *dir, const char *tag, const Out *o, const uint8_t *bgr, size_t n)
{
    char path[512];
    FILE *f;
    snprintf(path, sizeof path, "%s/%s.jpg", dir, tag);
    f = fopen(path, "wb");
    if (f) {
        fwrite(o->p, 1, o->len, f);
        fclose(f);
    }
    snprintf(path, sizeof path, "%s/%s.bgr", dir, tag);
    f = fopen(path, "wb");
    if (f) {
        fwrite(bgr, 1, n, f);
        fclose(f);
    }
}

static void test_fixtures(void)
{
    unsigned i;
    const char *dumpdir = getenv("MCP_JPEG_DUMP");
    for (i = 0; i < NFIX; i++) {
        Img im;
        Out o;
        unsigned dw = 0, dh = 0;
        uint8_t *dec = NULL;
        char what[96];
        int rc;
        img_make(&im, i, i % 5u);
        rc = enc_img(&im, MJ_Q_HIGH, 1u, 0u, 0u, &o, NULL);
        snprintf(what, sizeof what, "fixture %u encodes", i);
        expect(rc == 0, what);
        if (rc == 0) {
            rc = dec_jpeg(o.p, o.len, &dw, &dh, &dec);
            snprintf(what, sizeof what, "fixture %u decodes (rc %d)", i, rc);
            expect(rc == 0 && dw == im.w && dh == im.h, what);
            if (rc == 0 && dw == im.w && dh == im.h) {
                double p = psnr(dec, im.bgr, (size_t)im.w * im.h * 3u);
                uint32_t crc = crc32_of(o.p, o.len);
                snprintf(what, sizeof what, "fixture %u (%ux%u fmt %u, %u bytes) PSNR %.1f dB >= 30", i, im.w, im.h, im.fmt, o.len, p);
                printf("  %s crc %08x\n", what, crc);
                expect(p >= 30.0, what);
                snprintf(what, sizeof what, "fixture %u golden crc %08x", i, crc);
                expect(GOLDEN[i] == crc, what);
                if (dumpdir != NULL) {
                    snprintf(what, sizeof what, "fix%02u", i);
                    dump(dumpdir, what, &o, im.bgr, (size_t)im.w * im.h * 3u);
                }
            }
            free(dec);
        }
        free(o.p);
        img_free(&im);
    }
}

static void test_formats_and_chunks(void)
{
    Img im, ref;
    Out a, b;
    unsigned f, k, sub;
    static const unsigned chunks[] = { 1u, 7u, 22u, 0u };
    for (sub = 0; sub < 2u; sub++) {
        /* BGR8 storage of fixture 7 is the reference stream for every other format whose BGR is equal */
        for (f = 0; f < PIX_FORMATS; f++) {
            char what[96];
            unsigned x, y;
            img_make(&im, 7, f);
            /* the same BGR image, stored as BGR8 */
            ref = im;
            ref.fmt = PIX_BGR8;
            ref.stride = im.w * 3u;
            ref.stored = malloc((size_t)ref.stride * ref.h);
            for (y = 0; y < im.h; y++) {
                for (x = 0; x < im.w * 3u; x++) {
                    ref.stored[(size_t)y * ref.stride + x] = im.bgr[(size_t)y * im.w * 3u + x];
                }
            }
            ref.bgr = NULL;
            expect(enc_img(&im, MJ_Q_HIGH, sub, 0u, 0u, &a, NULL) == 0 && enc_img(&ref, MJ_Q_HIGH, sub, 0u, 0u, &b, NULL) == 0, "format encode");
            snprintf(what, sizeof what, "format %u == the same pixels stored as BGR8 (sub420 %u)", f, sub);
            expect(a.len == b.len && memcmp(a.p, b.p, a.len) == 0, what);
            for (k = 0; k < 4u; k++) {
                Out c;
                expect(enc_img(&im, MJ_Q_HIGH, sub, 0u, chunks[k], &c, NULL) == 0, "chunked encode");
                snprintf(what, sizeof what, "format %u chunk %u == all lines at once (sub420 %u)", f, chunks[k], sub);
                expect(c.len == a.len && memcmp(c.p, a.p, a.len) == 0, what);
                free(c.p);
            }
            free(a.p);
            free(b.p);
            free(ref.stored);
            img_free(&im);
        }
    }
}

static void test_vendor_whole(void)
{
    unsigned i, sub;
    for (sub = 0; sub < 2u; sub++) {
        for (i = 0; i < NFIX; i++) {
            Img im;
            Out a, b;
            McpJpegStore *mem = malloc(sizeof *mem);
            unsigned mcu = sub ? 16u : 8u, pw = (k_sizes[i].w + mcu - 1u) / mcu * mcu, ph = (k_sizes[i].h + mcu - 1u) / mcu * mcu;
            unsigned x, y;
            uint8_t *pad;
            char what[96];
            img_make(&im, i, PIX_RGB565);
            pad = malloc((size_t)pw * ph * 3u);
            for (y = 0; y < ph; y++) {
                for (x = 0; x < pw; x++) {
                    unsigned sx = x < im.w ? x : im.w - 1u, sy = y < im.h ? y : im.h - 1u;
                    memcpy(pad + ((size_t)y * pw + x) * 3u, im.bgr + ((size_t)sy * im.w + sx) * 3u, 3u);
                }
            }
            memset(&b, 0, sizeof b);
            expect(enc_img(&im, MJ_Q_MED, sub, 0u, 22u, &a, NULL) == 0, "strip encode");
            expect(mj_selftest_whole(mem, pad, im.w, im.h, pw, MJ_Q_MED, sub, sink_grow, &b, NULL) == 0, "vendor whole-image encode");
            snprintf(what, sizeof what, "fixture %u: strips == vendor JPEGAddFrame on the padded image (sub420 %u)", i, sub);
            expect(a.len == b.len && memcmp(a.p, b.p, a.len) == 0, what);
            free(a.p);
            free(b.p);
            free(pad);
            free(mem);
            img_free(&im);
        }
    }
}

/* Independent 2 x 2 mean (odd edges repeat) of a BGR image. */
static uint8_t *half_ref(const uint8_t *bgr, unsigned w, unsigned h, unsigned *ow, unsigned *oh)
{
    unsigned x, y, c;
    uint8_t *o;
    *ow = (w + 1u) / 2u;
    *oh = (h + 1u) / 2u;
    o = malloc((size_t)*ow * *oh * 3u);
    for (y = 0; y < *oh; y++) {
        for (x = 0; x < *ow; x++) {
            unsigned x1 = 2u * x + 1u < w ? 2u * x + 1u : 2u * x, y1 = 2u * y + 1u < h ? 2u * y + 1u : 2u * y;
            for (c = 0; c < 3u; c++) {
                unsigned s = bgr[((size_t)(2u * y) * w + 2u * x) * 3u + c] + bgr[((size_t)(2u * y) * w + x1) * 3u + c] +
                             bgr[((size_t)y1 * w + 2u * x) * 3u + c] + bgr[((size_t)y1 * w + x1) * 3u + c];
                o[((size_t)y * *ow + x) * 3u + c] = (uint8_t)((s + 2u) >> 2);
            }
        }
    }
    return o;
}

static void test_half(void)
{
    static const unsigned which[] = { 2, 3, 4, 6, 7, 9, 10, 11 };
    unsigned k;
    for (k = 0; k < sizeof which / sizeof which[0]; k++) {
        Img im, hi;
        Out a, b;
        unsigned ow, oh;
        uint8_t *h = NULL;
        char what[96];
        img_make(&im, which[k], PIX_RGBA8);
        h = half_ref(im.bgr, im.w, im.h, &ow, &oh);
        memset(&hi, 0, sizeof hi);
        hi.w = ow;
        hi.h = oh;
        hi.fmt = PIX_BGR8;
        hi.stride = ow * 3u;
        hi.stored = h;
        expect(enc_img(&im, MJ_Q_HIGH, 1u, 1u, 5u, &a, NULL) == 0, "half encode");
        expect(enc_img(&hi, MJ_Q_HIGH, 1u, 0u, 0u, &b, NULL) == 0, "reference half-size encode");
        snprintf(what, sizeof what, "half of fixture %u (%ux%u -> %ux%u) == the independent 2x2 mean encoded whole", which[k], im.w, im.h, ow, oh);
        expect(a.len == b.len && memcmp(a.p, b.p, a.len) == 0, what);
        free(a.p);
        free(b.p);
        free(h);
        img_free(&im);
    }
}

static void test_quality(void)
{
    Img im;
    unsigned q, sub;
    img_make(&im, 9, PIX_RGBA8);
    for (sub = 0; sub < 2u; sub++) {
        uint32_t prev_len = 0;
        double prev_p = 0;
        for (q = 0; q < 4u; q++) {
            Out o;
            unsigned dw, dh;
            uint8_t *dec = NULL;
            double p = 0;
            char what[96];
            expect(enc_img(&im, q, sub, 0u, 0u, &o, NULL) == 0, "quality encode");
            expect(dec_jpeg(o.p, o.len, &dw, &dh, &dec) == 0, "quality decode");
            if (dec != NULL) {
                p = psnr(dec, im.bgr, (size_t)im.w * im.h * 3u);
            }
            snprintf(what, sizeof what, "quality %u sub420 %u: %u bytes %.1f dB grow with quality", q, sub, o.len, p);
            expect(q == 0u || (o.len > prev_len && p >= prev_p - 0.01), what);
            printf("  %s\n", what);
            prev_len = o.len;
            prev_p = p;
            free(dec);
            free(o.p);
        }
    }
    img_free(&im);
}

/* r11: a sink that fails once makes every later mj_feed return MJ_E_SINK, even though the sink would now succeed. */
static int g_fail_calls;
static int sink_fail_once(void *ctx, const uint8_t *d, uint32_t n)
{
    (void)ctx;
    (void)d;
    (void)n;
    return g_fail_calls++ == 0 ? -1 : 0;
}

static void test_sink_fails_once(void)
{
    Img im;
    McpJpegStore *mem = malloc(sizeof *mem);
    McpJpeg *j;
    McpJpegCfg c;
    unsigned done = 0;
    int rc;
    img_make(&im, 0, PIX_RGB565);
    memset(&c, 0, sizeof c);
    c.width = (uint16_t)im.w;
    c.height = (uint16_t)im.h;
    c.fmt = (uint8_t)im.fmt;
    c.quality = MJ_Q_BEST;
    c.sub420 = 1;
    c.sink = sink_fail_once;
    c.work = g_work;
    c.work_cap = sizeof g_work;
    g_fail_calls = 0;
    rc = mj_begin(&j, mem, &c);
    while (rc == 0 && done + 2u < im.h) {
        rc = mj_feed(j, im.stored + (size_t)done * im.stride, im.stride, 1u);
        done++;
    }
    expect(rc == MJ_E_SINK, "a sink that fails once makes the encode fail with MJ_E_SINK");
    if (done + 2u <= im.h) {
        expect(mj_feed(j, im.stored, im.stride, 1u) == MJ_E_SINK, "the first later mj_feed returns MJ_E_SINK");
        expect(mj_feed(j, im.stored, im.stride, 1u) == MJ_E_SINK, "the second later mj_feed returns MJ_E_SINK");
    }
    free(mem);
    img_free(&im);
}

static void test_exact_buffer(void)
{
    Img im;
    Out o;
    McpJpegStore *mem = malloc(sizeof *mem);
    unsigned pass;
    img_make(&im, 2, PIX_RGB565);
    expect(enc_img(&im, MJ_Q_BEST, 1u, 0u, 0u, &o, NULL) == 0, "reference for the exact-buffer test");
    for (pass = 0; pass < 2u; pass++) {
        uint32_t cap = pass == 0u ? o.len : o.len - 1u;
        uint8_t *buf = malloc((size_t)cap + 16u);
        McpJpegBuf jb;
        McpJpeg *j;
        McpJpegCfg c;
        unsigned done = 0;
        int rc;
        memset(buf, 0xA5, (size_t)cap + 16u);
        jb.p = buf;
        jb.cap = cap;
        jb.len = 0;
        memset(&c, 0, sizeof c);
        c.width = (uint16_t)im.w;
        c.height = (uint16_t)im.h;
        c.fmt = (uint8_t)im.fmt;
        c.quality = MJ_Q_BEST;
        c.sub420 = 1;
        c.sink = mj_sink_buf;
        c.sink_ctx = &jb;
        c.work = g_work;
        c.work_cap = sizeof g_work;
        rc = mj_begin(&j, mem, &c);
        while (rc == 0 && done < im.h) {
            rc = mj_feed(j, im.stored + (size_t)done * im.stride, im.stride, 1u);
            done++;
        }
        if (rc == 0) {
            rc = mj_end(j, NULL);
        }
        if (pass == 0u) {
            expect(rc == 0 && jb.len == o.len && memcmp(buf, o.p, o.len) == 0, "a buffer of exactly the JPEG's length succeeds and holds it");
        } else {
            expect(rc == MJ_E_SINK, "a buffer one byte short fails with MJ_E_SINK");
            expect(mj_feed(j, im.stored, im.stride, 1u) == MJ_E_SINK || done >= im.h, "a failed encode keeps failing");
        }
        expect(jb.len <= cap, "the sink never wrote past its capacity");
        {
            unsigned t, ok = 1;
            for (t = 0; t < 16u; t++) {
                ok &= buf[cap + t] == 0xA5u;
            }
            expect(ok, "nothing written behind the buffer");
        }
        free(buf);
    }
    free(o.p);
    free(mem);
    img_free(&im);
}

/* Worst case for the encoder's 512-byte headroom: noise at best quality, 4:2:0. */
static void test_noise(void)
{
    Img im;
    Out o;
    uint32_t peak = 0;
    unsigned x, y, dw, dh;
    uint8_t *dec = NULL;
    im.w = 240;
    im.h = 64;
    im.fmt = PIX_BGR8;
    im.stride = 720;
    im.stored = malloc((size_t)im.stride * im.h);
    im.bgr = NULL;
    for (y = 0; y < im.h; y++) {
        for (x = 0; x < im.w * 3u; x++) {
            im.stored[(size_t)y * im.stride + x] = (uint8_t)(hash2(x, y) >> 8);
        }
    }
    expect(enc_img(&im, MJ_Q_BEST, 1u, 0u, 0u, &o, &peak) == 0, "noise at best encodes (guard intact)");
    expect(peak <= 2048u + 3072u, "noise: peak sink chunk within ucFileBuf + SLACK (2,048 + 3,072)");
    printf("  noise 240x64 best 4:2:0: %u bytes, largest sink chunk %u (state holds %u + slack)\n", o.len, peak, 2048u);
    expect(dec_jpeg(o.p, o.len, &dw, &dh, &dec) == 0 && dw == im.w && dh == im.h, "noise decodes");
    free(dec);
    free(o.p);
    free(im.stored);
}

static void test_params(void)
{
    McpJpegStore *mem = malloc(sizeof *mem);
    McpJpeg *j = NULL;
    McpJpegCfg c;
    Out o;
    Img im;
    uint8_t line[2000];
    memset(line, 0x40, sizeof line);
    memset(&o, 0, sizeof o);
    memset(&c, 0, sizeof c);
    c.width = 240;
    c.height = 20;
    c.fmt = PIX_RGB565;
    c.quality = MJ_Q_HIGH;
    c.sub420 = 1;
    c.sink = sink_grow;
    c.sink_ctx = &o;
    c.work = g_work;
    c.work_cap = sizeof g_work;
    expect(mj_work_bytes(240, 1, 0) == 11520u && mj_work_bytes(240, 0, 0) == 5760u, "work sizes of the 240-pixel line");
    expect(mj_work_bytes(240, 1, 1) == 7584u && mj_work_bytes(240, 0, 1) == 4320u, "work sizes with half");
    expect(mj_work_bytes(0, 1, 0) == 0u && mj_work_bytes(MJ_MAX_W + 1u, 1, 0) == 0u, "bad widths have no work size");
    expect(mj_begin(NULL, mem, &c) == MJ_E_PARAM && mj_begin(&j, NULL, &c) == MJ_E_PARAM && mj_begin(&j, mem, NULL) == MJ_E_PARAM, "NULL arguments");
    c.width = 0;
    expect(mj_begin(&j, mem, &c) == MJ_E_PARAM, "width 0");
    c.width = MJ_MAX_W + 1u;
    expect(mj_begin(&j, mem, &c) == MJ_E_PARAM, "width over MJ_MAX_W");
    c.width = 240;
    c.fmt = 5;
    expect(mj_begin(&j, mem, &c) == MJ_E_PARAM, "format 5");
    c.fmt = PIX_RGB565;
    c.quality = 4;
    expect(mj_begin(&j, mem, &c) == MJ_E_PARAM, "quality 4");
    c.quality = MJ_Q_HIGH;
    c.height = 0;
    expect(mj_begin(&j, mem, &c) == MJ_E_PARAM, "height 0");
    c.height = 20;
    c.work_cap = 11519;
    expect(mj_begin(&j, mem, &c) == MJ_E_PARAM, "work buffer one byte short");
    c.work_cap = 11520;
    expect(mj_begin(&j, mem, &c) == 0 && j != NULL, "work buffer exactly enough");
    expect(mj_end(j, NULL) == MJ_E_PARAM, "end before all lines are in");
    expect(mj_feed(j, line, 480, 21) == MJ_E_PARAM, "more lines than the height");
    expect(mj_feed(j, line, 479, 1) == MJ_E_PARAM, "stride under one line");
    expect(mj_feed(j, line, 480, 0) == MJ_E_PARAM, "zero lines");
    expect(mj_feed(j, line, 480, 1) == 0, "a good line after refused calls");
    free(o.p);
    free(mem);
    (void)im;
}

/* Host speed baseline (M8a exit gate, a baseline for H3-2 and not a gate): `test_jpeg --bench`, built by `make bench`.
 * A 240 x 400 RGB565 frame, each quality, 4:2:0 and 4:4:4, with and without half; ms per frame, mean of REPS. */
static void bench(void)
{
    static const char *const qn[4] = { "low", "medium", "high", "best" };
    enum { REPS = 40 };
    Img im;
    unsigned q, sub, half, r;
    img_make(&im, 0, PIX_RGB565);
    printf("bench: 240x400 RGB565, %d frames per case, %s bit-writer\n", (int)REPS,
#ifdef MCP_JPEG_FORCE32
           "32"
#else
           "native"
#endif
    );
    printf("  quality  sub    half   bytes   ms/frame\n");
    for (half = 0; half < 2u; half++) {
        for (sub = 0; sub < 2u; sub++) {
            for (q = 0; q <= MJ_Q_BEST; q++) {
                struct timespec t0, t1;
                Out o;
                double ms;
                int rc = 0;
                unsigned done = 0;
                memset(&o, 0, sizeof o);
                timespec_get(&t0, TIME_UTC);
                for (r = 0; r < REPS && rc == 0; r++) {
                    free(o.p); /* the previous frame's buffer; NULL the first time */
                    o.p = NULL;
                    rc = enc_img(&im, q, sub, half, 16u, &o, NULL);
                    done++;
                }
                timespec_get(&t1, TIME_UTC);
                ms = ((double)(t1.tv_sec - t0.tv_sec) * 1e3 + (double)(t1.tv_nsec - t0.tv_nsec) / 1e6) / (done ? done : 1u);
                printf("  %-7s  %s  %-5s  %6u  %8.3f%s\n", qn[q], sub ? "4:2:0" : "4:4:4", half ? "half" : "full", o.len, ms,
                       rc ? "  ERROR" : "");
                free(o.p);
            }
        }
    }
    img_free(&im);
}

/* SZ-3: the start-up tables are the bytes the stored tables were; a type other than RGB888 is refused. */
static void test_tables(void)
{
    expect(mj_selftest_table_crc(0) == 0xb0e12855u, "ulMagnitudeFix built at start-up has the stored table's CRC");
    expect(mj_selftest_table_crc(1) == 0x2c72a906u, "hufftable built at start-up has the stored table's CRC");
}

static void test_pixel_types(void)
{
    McpJpegStore *mem = malloc(sizeof *mem);
    expect(mj_selftest_begin_type(mem, MJ_ST_GRAY) == 0, "grayscale is refused");
    expect(mj_selftest_begin_type(mem, MJ_ST_RGB565) == 0, "RGB565 is refused");
    expect(mj_selftest_begin_type(mem, MJ_ST_ARGB8888) == 0, "ARGB8888 is refused");
    expect(mj_selftest_begin_type(mem, MJ_ST_YUV422) == 0, "YUV422 is refused");
    expect(mj_selftest_begin_type(mem, MJ_ST_RGB888) == 1, "RGB888 begins");
    free(mem);
}

/* Single-threaded; runs after the golden CRCs. A cleared table flag makes mj_begin fail with MJ_E_ENC. */
static void test_tables_flag(void)
{
    McpJpegStore *mem = malloc(sizeof *mem);
    McpJpeg *j = NULL;
    McpJpegCfg c;
    Out o;
    memset(&o, 0, sizeof o);
    memset(&c, 0, sizeof c);
    c.width = 240;
    c.height = 20;
    c.fmt = PIX_RGB565;
    c.quality = MJ_Q_HIGH;
    c.sub420 = 1;
    c.sink = sink_grow;
    c.sink_ctx = &o;
    c.work = g_work;
    c.work_cap = sizeof g_work;
    mj_selftest_tables_ok(0);
    expect(mj_begin(&j, mem, &c) == MJ_E_ENC, "mj_begin fails with MJ_E_ENC when the start-up table check failed");
    mj_selftest_tables_ok(1);
    j = NULL;
    expect(mj_begin(&j, mem, &c) == 0 && j != NULL, "mj_begin succeeds again once the flag is back");
    free(o.p);
    free(mem);
}

int main(int argc, char **argv)
{
    if (argc > 1 && strcmp(argv[1], "--bench") == 0) {
        bench();
        return 0;
    }
    printf("jpeg: %s bit-writer\n",
#ifdef MCP_JPEG_FORCE32
           "32"
#else
           "native"
#endif
    );
    test_tables();
    test_pixel_types();
    test_fixtures();
    test_formats_and_chunks();
    test_vendor_whole();
    test_half();
    test_quality();
    test_exact_buffer();
    test_sink_fails_once();
    test_noise();
    test_params();
    test_tables_flag();
    printf("%lu checks, %d failed\n", g_checks, g_failed);
    return g_failed ? 1 : 0;
}

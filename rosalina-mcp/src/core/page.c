/* SPDX-License-Identifier: GPL-3.0-or-later
 * The MCP page as pure functions, see page.h.
 */
#include "page.h"

#include <string.h>

/* ---- a bounded writer: out[0..PAGE_COLS), always NUL-terminated by finish() ---- */
typedef struct {
    char *o;
    size_t n;
} W;

static void w_ch(W *w, char c)
{
    if (w->n < PAGE_COLS) {
        w->o[w->n++] = c;
    }
}

static void w_s(W *w, const char *s)
{
    while (*s != '\0') {
        w_ch(w, *s++);
    }
}

static void w_u(W *w, uint64_t v)
{
    char t[20];
    size_t k = 0;
    do {
        t[k++] = (char)('0' + (unsigned)(v % 10u));
        v /= 10u;
    } while (v != 0u && k < sizeof t);
    while (k != 0u) {
        w_ch(w, t[--k]);
    }
}

static const char hexd[] = "0123456789abcdef"; /* lowercase: the SHA row and the hex codes share it */

static void w_hex(W *w, uint32_t v)
{
    char t[8];
    size_t k = 0;
    do {
        t[k++] = hexd[v & 15u];
        v >>= 4;
    } while (v != 0u && k < sizeof t);
    while (k != 0u) {
        w_ch(w, t[--k]);
    }
}

/* bytes as megabytes with one decimal, rounded down ("72.7") */
static void w_mb(W *w, uint64_t bytes)
{
    uint64_t tenths = (bytes * 10u) / 1048576u;
    w_u(w, tenths / 10u);
    w_ch(w, '.');
    w_u(w, tenths % 10u);
}

static int begin(W *w, char *out, size_t cap)
{
    w->o = out;
    w->n = 0;
    if (out == NULL || cap < PAGE_COLS + 1u) {
        if (out != NULL && cap != 0u) {
            out[0] = '\0';
        }
        return 0;
    }
    return 1;
}

static size_t finish(W *w)
{
    size_t len = w->n;
    while (w->n < PAGE_COLS) {
        w->o[w->n++] = ' ';
    }
    w->o[PAGE_COLS] = '\0';
    return len;
}

/* ---- lines ---- */
/* M6d (PLAN 6.4, 8.1): the three rows that replace the key legend while an update is staged. Row 0 names the build and the first
 * four bytes of the SHA-256 in lowercase hex (the Mac CLI prints the same eight digits); build 0 = the marker was not found. */
size_t page_line_update(uint32_t build, const uint8_t sha4[4], int row, char *out, size_t cap)
{
    W w;
    if (!begin(&w, out, cap) || sha4 == NULL) {
        return 0;
    }
    if (row == 0) {
        w_s(&w, "Update ready: mcp-");
        if (build != 0u) {
            w_u(&w, build);
        } else {
            w_ch(&w, '?');
        }
        w_s(&w, ", sha ");
        for (unsigned i = 0; i < 8u; i++) {
            w_ch(&w, hexd[(sha4[i >> 1] >> ((i & 1u) ? 0 : 4)) & 15u]);
        }
    } else if (row == 1) {
        w_s(&w, "A: use at next boot  X: discard");
    } else if (row == 2) {
        w_s(&w, "B: back");
    }
    return finish(&w);
}

size_t page_line_link(const PageLinkIn *in, char *out, size_t cap)
{
    W w;
    if (!begin(&w, out, cap) || in == NULL) {
        return 0;
    }
    w_s(&w, "Link:       ");
    switch (in->link) {
    case PG_OFF: w_s(&w, "off"); break;
    case PG_STARTING: w_s(&w, "starting"); break;
    case PG_SETTLING: w_s(&w, "finishing an interrupted write"); break;
    case PG_WAIT_WIFI: w_s(&w, "waiting for Wi-Fi"); break;
    case PG_LISTEN_FAILED: w_s(&w, "listen failed 0x"); w_hex(&w, in->code); break;
    case PG_READY:
        w_s(&w, "ready, ");
        w_s(&w, in->paired ? "paired, " : "not paired, ");
        w_u(&w, in->clients);
        w_s(&w, in->clients == 1u ? " client" : " clients");
        break;
    case PG_LOW_MEMORY: w_s(&w, "not enough memory, link off"); break;
    case PG_START_FAILED: w_s(&w, "paused after a failed start 0x"); w_hex(&w, in->code); break;
    case PG_INI_DAMAGED: w_s(&w, "settings file damaged; A = reset"); break;
    case PG_INERT: w_s(&w, "does not match this Luma"); break;
    case PG_SKIPPED: w_s(&w, "skipped this boot"); break;
    case PG_PAUSED: w_s(&w, "paused after a failed start"); break;
    case PG_RELEASED: w_s(&w, "released for "); w_u(&w, in->minutes); w_s(&w, " min"); break;
    default: w_s(&w, "?"); break;
    }
    return finish(&w);
}

size_t page_line_mode(int enabled, char *out, size_t cap)
{
    W w;
    if (!begin(&w, out, cap)) {
        return 0;
    }
    w_s(&w, enabled ? "MCP mode:   ON   (starts at every boot)" : "MCP mode:   OFF");
    return finish(&w);
}

size_t page_line_wifi(PageLink link, uint32_t ip, char *out, size_t cap)
{
    W w;
    unsigned k;
    if (!begin(&w, out, cap)) {
        return 0;
    }
    w_s(&w, "Wi-Fi:      ");
    if (link == PG_WAIT_WIFI) {
        w_s(&w, "not connected");
    } else if (ip == 0u) {
        w_s(&w, "no address (link not running)");
    } else {
        w_s(&w, "connected      IP ");
        for (k = 0; k < 4u; k++) {
            w_u(&w, (ip >> (8u * k)) & 0xFFu);
            if (k != 3u) {
                w_ch(&w, '.');
            }
        }
    }
    return finish(&w);
}

size_t page_line_ports(uint32_t link_port, char *out, size_t cap)
{
    W w;
    if (!begin(&w, out, cap)) {
        return 0;
    }
    w_s(&w, "Ports:      link ");
    w_u(&w, link_port);
    w_s(&w, "  input 4950  debugger 4000");
    return finish(&w);
}

size_t page_line_lost(unsigned input_state, unsigned debugger_state, int row, char *out, size_t cap)
{
    W w;
    int inp = (input_state == 2u), dbg = (debugger_state == 2u);
    if (!begin(&w, out, cap)) {
        return 0;
    }
    if ((inp || dbg) && row == 0) {
        w_s(&w, inp && dbg ? "Link stopped; input + debugger still on for Mac" : inp ? "Link stopped; input still on for the Mac" : "Link stopped; debugger still on for the Mac");
    } else if ((inp || dbg) && row == 1) {
        w_s(&w, "Close the applet, A = link again, or stop in menu");
    }
    return finish(&w);
}

size_t page_line_onoff(const char *label, int on, char *out, size_t cap)
{
    W w;
    if (!begin(&w, out, cap) || label == NULL) {
        return 0;
    }
    w_s(&w, label);
    w_s(&w, on ? "on" : "off");
    return finish(&w);
}

size_t page_line_memory(uint64_t free_bytes, uint32_t floor_bytes, int low, char *out, size_t cap)
{
    W w;
    if (!begin(&w, out, cap)) {
        return 0;
    }
    w_s(&w, "Memory:     SYSTEM ");
    if (low) {
        w_s(&w, "low");
    } else {
        w_mb(&w, free_bytes);
        w_s(&w, " MB free");
    }
    w_s(&w, " (floor ");
    w_mb(&w, floor_bytes);
    w_ch(&w, ')');
    return finish(&w);
}

size_t page_line_allowed(const McpIni *ini, char *out, size_t cap)
{
    W w;
    int p;
    if (!begin(&w, out, cap) || ini == NULL) {
        return 0;
    }
    w_s(&w, "Allowed:    ");
    p = page_preset_of(ini);
    if (p >= 0) {
        w_s(&w, page_preset_name((unsigned)p));
    } else {
        int any = 0;
        if (ini->allow_write) { w_s(&w, "files"); any = 1; }
        if (ini->allow_install) { w_s(&w, any ? ", install" : "install"); any = 1; }
        if (ini->allow_delete != INI_DELETE_OFF) {
            w_s(&w, any ? ", delete " : "delete ");
            w_s(&w, ini->allow_delete == INI_DELETE_ANY ? "any" : "own");
        }
    }
    return finish(&w);
}

size_t page_line_ai_writes(const GrantList *g, char *out, size_t cap)
{
    W w;
    if (!begin(&w, out, cap)) {
        return 0;
    }
    w_s(&w, "AI may write: /3ds-mcp /3ds");
    if (g != NULL && g->count != 0u) {
        w_s(&w, " +");
        w_u(&w, g->count);
        w_s(&w, g->count == 1u ? " folder" : " folders");
    }
    return finish(&w);
}

size_t page_line_pair(int paired, int row, uint32_t ip, const char *code, int have_code, char *out, size_t cap)
{
    W w;
    unsigned k;
    if (!begin(&w, out, cap)) {
        return 0;
    }
    if (paired) {
        if (row == 0) {
            w_s(&w, "Paired. Nothing to type.");
        }
    } else if (row == 0) {
        w_s(&w, "Not paired yet. On the Mac, type:");
    } else if (row == 1) {
        if (have_code && code != NULL && ip != 0u) {
            w_s(&w, "  3ds-mcp pair ");
            for (k = 0; k < 4u; k++) {
                w_u(&w, (ip >> (8u * k)) & 0xFFu);
                if (k != 3u) {
                    w_ch(&w, '.');
                }
            }
            w_ch(&w, ' ');
            for (k = 0; k < 8u; k++) {
                w_ch(&w, code[k] == '\0' ? '?' : code[k]);
                if (k == 3u) {
                    w_ch(&w, '-');
                }
            }
        } else {
            w_s(&w, "  (a code appears in a moment)");
        }
    } else if (row == 2) {
        w_s(&w, "Then tell the AI: the console is paired.");
    }
    return finish(&w);
}

size_t page_line_keys(int a_mode, int row, char *out, size_t cap)
{
    W w;
    if (!begin(&w, out, cap)) {
        return 0;
    }
    if (row == 0) {
        w_s(&w, a_mode == PAGE_A_OFF ? "A: turn off        X: new code"
                : a_mode == PAGE_A_START ? "A: start the link  X: new code"
                : a_mode == PAGE_A_RESET ? "A: reset settings  X: new code"
                                         : "A: turn on         X: new code");
    } else if (row == 1) {
        w_s(&w, "Y: forget the Mac  SELECT: change what is allowed");
    } else if (row == 2) {
        w_s(&w, "R: folder list     B: back");
    }
    return finish(&w);
}

/* ---- presets ---- */
static const char *const PRESET_NAME[PAGE_PRESETS] = {"files, install, delete own", "files, install, delete any",
                                                      "files, install", "read only"};

const char *page_preset_name(unsigned preset)
{
    return preset < PAGE_PRESETS ? PRESET_NAME[preset] : "custom";
}

int page_preset_of(const McpIni *c)
{
    if (c == NULL) {
        return -1;
    }
    if (c->allow_write && c->allow_install && c->allow_delete == INI_DELETE_OWN) {
        return 0;
    }
    if (c->allow_write && c->allow_install && c->allow_delete == INI_DELETE_ANY) {
        return 1;
    }
    if (c->allow_write && c->allow_install && c->allow_delete == INI_DELETE_OFF) {
        return 2;
    }
    if (!c->allow_write && !c->allow_install && c->allow_delete == INI_DELETE_OFF) {
        return 3;
    }
    return -1;
}

void page_preset_next(McpIni *c)
{
    int p;
    unsigned n;
    if (c == NULL) {
        return;
    }
    p = page_preset_of(c);
    n = (p < 0) ? 0u : (((unsigned)p + 1u) % PAGE_PRESETS);
    c->allow_write = (n <= 2u) ? 1u : 0u;
    c->allow_install = (n <= 2u) ? 1u : 0u;
    c->allow_delete = (uint8_t)(n == 0u ? INI_DELETE_OWN : n == 1u ? INI_DELETE_ANY : INI_DELETE_OFF);
}

/* ---- the folder list ---- */
uint32_t page_folder_count(const GrantList *g)
{
    return 2u + ((g != NULL) ? g->count : 0u);
}

size_t page_folder_line(const GrantList *g, uint32_t i, char *out, size_t cap)
{
    const char *src;
    size_t n;
    if (out == NULL || cap == 0u) {
        return 0;
    }
    out[0] = '\0';
    if (i >= page_folder_count(g) || (i >= 2u && i - 2u >= LISTS_MAX_GRANTS)) {
        return 0;
    }
    src = (i == 0u) ? "/3ds-mcp" : (i == 1u) ? "/3ds" : g->path[i - 2u];
    n = strlen(src);
    if (n > PAGE_COLS - 1u) {
        n = PAGE_COLS - 1u;
    }
    if (n + 1u > cap) {
        n = cap - 1u;
    }
    memcpy(out, src, n);
    out[n] = '\0';
    return n;
}

/* ---- keys ---- */
int page_a_mode(const PageKeyIn *in)
{
    if (in == NULL) {
        return PAGE_A_ON;
    }
    if (in->update_ready) {
        return PAGE_A_UPDATE;
    }
    if (in->link == PG_INI_DAMAGED) {
        return PAGE_A_RESET;
    }
    if (in->link_running) {
        return PAGE_A_OFF; /* before enabled: a link started from the debug page with enabled 0 is running, and A stops it */
    }
    return in->enabled ? PAGE_A_START : PAGE_A_ON;
}

PageAct page_key(const PageKeyIn *in, uint32_t pressed)
{
    uint32_t k;
    if (in == NULL) {
        return PA_NONE;
    }
    if (in->link == PG_INERT) {
        return (pressed & PAGE_K_B) ? PA_BACK : PA_NONE;
    }
    if (in->folder_view) {
        return (pressed & (PAGE_K_B | PAGE_K_R)) ? PA_FOLDERS : PA_NONE; /* the same action closes the list */
    }
    k = pressed & (PAGE_K_A | PAGE_K_X | PAGE_K_Y | PAGE_K_SELECT | PAGE_K_R | PAGE_K_B);
    if (k & PAGE_K_A) {
        switch (page_a_mode(in)) {
        case PAGE_A_UPDATE:
            return PA_UPDATE_USE;
        case PAGE_A_RESET:
            return PA_RESET;
        case PAGE_A_OFF:
            return PA_DISABLE;
        case PAGE_A_START:
            return PA_START;
        default:
            return PA_ENABLE;
        }
    }
    if (k & PAGE_K_X) {
        if (in->update_ready) {
            return PA_UPDATE_DISCARD;
        }
        return in->link == PG_INI_DAMAGED ? PA_NONE : PA_NEWCODE;
    }
    if (in->update_ready) {
        return (k & PAGE_K_B) ? PA_BACK : PA_NONE;
    }
    if (in->link == PG_INI_DAMAGED) {
        return (k & PAGE_K_B) ? PA_BACK : PA_NONE;
    }
    if (k & PAGE_K_Y) {
        return PA_FORGET;
    }
    if (k & PAGE_K_SELECT) {
        return PA_PRESET;
    }
    if (k & PAGE_K_R) {
        return PA_FOLDERS;
    }
    return (k & PAGE_K_B) ? PA_BACK : PA_NONE;
}

/* SPDX-License-Identifier: GPL-3.0-or-later
 * The MCP page as pure functions, see page.h.
 */
#include "small.h"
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
    case PG_INI_DAMAGED: w_s(&w, "settings file damaged"); break;
    case PG_INERT: w_s(&w, "does not match this Luma"); break;
    case PG_SKIPPED: w_s(&w, "skipped this boot"); break;
    case PG_PAUSED: w_s(&w, "paused after a failed start"); break;
    case PG_RELEASED: w_s(&w, "released for "); w_u(&w, in->minutes); w_s(&w, " min"); break;
#ifdef MCP_RADIO
    case PG_RADIO_OFF: w_s(&w, in->radio_settle ? "wireless on again, link not back yet" : "wireless off by MCP"); break;
    case PG_RADIO_RETRY: w_s(&w, "wireless could not be turned on"); break;
#endif
    default: w_s(&w, "?"); break;
    }
    return finish(&w);
}

/* ---- WO-1: the radio text (WIRELESS-OFF.md 26.6) ---- */
#ifdef MCP_RADIO
#define RADIO_TXT 256u

static size_t tcat(char *d, size_t len, const char *s)
{
    while (*s != '\0' && len + 1u < RADIO_TXT) {
        d[len++] = *s++;
    }
    d[len] = '\0';
    return len;
}

/* "N seconds" under 2 min, "N minutes" under 2 h, "N hours" under 2 days, else "N days"; rounded up; "1 second" in the singular. */
static size_t tleft(char *d, size_t len, uint32_t sec)
{
    uint32_t n;
    const char *unit;
    char num[PAGE_COLS + 1u];
    W w;
    if (sec < 120u) {
        n = sec;
        unit = " second";
    } else if (sec < 7200u) {
        n = (sec + 59u) / 60u;
        unit = " minute";
    } else if (sec < 172800u) {
        n = (sec + 3599u) / 3600u;
        unit = " hour";
    } else {
        n = (sec + 86399u) / 86400u;
        unit = " day";
    }
    w.o = num;
    w.n = 0;
    w_u(&w, n);
    num[w.n] = '\0';
    len = tcat(d, len, num);
    len = tcat(d, len, unit);
    return (n == 1u) ? len : tcat(d, len, "s");
}

/* The start and length of wrapped row `row` of text: at most PAGE_COLS, broken at the last space that fits. Returns 0 when the text
 * has no such row. Bounded: at most `row` + 1 passes over a string of at most RADIO_TXT characters. */
static size_t wrap_at(const char *t, unsigned row, size_t *start)
{
    size_t pos = 0;
    size_t n = strlen(t);
    unsigned r;
    for (r = 0; r <= row && pos < n; r++) {
        size_t len = n - pos;
        if (len > PAGE_COLS) {
            len = PAGE_COLS;
            while (len > 1u && t[pos + len] != ' ') {
                len--; /* the break is the last space inside the row (t[pos + len] is the first character of the next row) */
            }
            if (len <= 1u) {
                len = PAGE_COLS;
            }
        }
        if (r == row) {
            *start = pos;
            return len;
        }
        pos += len;
        if (pos < n && t[pos] == ' ') {
            pos++;
        }
    }
    return 0;
}

static unsigned wrap_rows(const char *t)
{
    size_t st;
    unsigned r = 0;
    while (r < (unsigned)PAGE_RADIO_ROWS && wrap_at(t, r, &st) != 0u) {
        r++;
    }
    return r;
}

size_t page_line_radio(const PageLinkIn *in, int row, char *out, size_t cap)
{
    W w;
    char p1[RADIO_TXT];
    char p2[RADIO_TXT];
    const char *t;
    size_t len = 0;
    size_t st = 0;
    size_t n;
    unsigned r1;
    if (!begin(&w, out, cap) || in == NULL || row < 0 || row >= PAGE_RADIO_ROWS) {
        return 0;
    }
    p1[0] = '\0';
    p2[0] = '\0';
    if (in->link == PG_RADIO_RETRY) {
        (void)tcat(p1, 0, "Wireless: MCP could not turn it back on. Use HOME Menu settings, Wireless Communication, or this menu's "
                          "System configuration, Toggle Wireless");
    } else if (in->link == PG_RADIO_OFF && in->radio_boot) {
        (void)tcat(p1, 0, "Wireless was off by MCP when the console restarted; it is on again");
    } else if (in->link == PG_RADIO_OFF && in->radio_settle) {
        (void)tcat(p1, 0, "Wireless on; MCP waits for this menu to close before the link comes back");
    } else if (in->link == PG_RADIO_OFF) {
        len = tcat(p1, 0, "Wireless off by MCP: on again in ");
        len = tleft(p1, len, in->radio_s);
        (void)tcat(p1, len, ". A: turn it on now. Or: System configuration, Toggle Wireless");
        len = tcat(p2, 0, "Turned off by hand meanwhile? MCP still turns it on in ");
        len = tleft(p2, len, in->radio_s);
        (void)tcat(p2, len, "; turn it off again after.");
    }
    r1 = wrap_rows(p1);
    t = ((unsigned)row < r1) ? p1 : p2;
    n = wrap_at(t, (unsigned)row - (((unsigned)row < r1) ? 0u : r1), &st);
    if (n == 0u) {
        return finish(&w);
    }
    for (len = 0; len < n; len++) {
        w_ch(&w, t[st + len]);
    }
    return finish(&w);
}

#endif /* MCP_RADIO */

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
    } else if (free_bytes == UINT64_MAX) { /* no reading yet (STREAMFIX F5) */
        w_s(&w, "not read yet");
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
    if (ini->allow_launch != INI_DELETE_ANY) { /* LF-1: the default (any, G2) stays unsaid, as the presets do not name it */
        w_s(&w, ", launch ");
        w_s(&w, ini->allow_launch == INI_DELETE_OWN ? "own" : "off");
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
#ifdef MCP_RADIO
                : a_mode == PAGE_A_RADIO ? "A: wireless on now X: new code"
                : a_mode == PAGE_A_RADIO_WAIT ? "A: (wait)          X: new code"
#endif
                                         : "A: turn on         X: new code");
    } else if (row == 1) {
        w_s(&w, "Y: forget the Mac  SELECT: change what is allowed");
    } else if (row == 2) {
#ifdef MCP_AUTO_UPDATE
        w_s(&w, a_mode == PAGE_A_ON || a_mode == PAGE_A_OFF || a_mode == PAGE_A_START ? "R: folder list     L: auto update     B: back"
                                                                                      : "R: folder list     B: back");
#else
        w_s(&w, "R: folder list     B: back");
#endif
    }
    return finish(&w);
}

#ifdef MCP_AUTO_UPDATE
void page_trial_view(const uint8_t st[TRIAL_STATUS_LEN], unsigned verdict, int open, PageTrial *o)
{
    unsigned s = st[0];
    memset(o, 0, sizeof *o);
    o->state = (uint8_t)s;
    o->secs = (uint16_t)(st[4] | (st[5] << 8));
    o->reason = s == TRIAL_ROLLED_BACK             ? st[1]
                : s == TRIAL_STUCK                 ? st[3]
                : verdict == TRIAL_VERDICT_TIMER   ? (uint8_t)TRIAL_RES_RB_TIMER
                : verdict == TRIAL_VERDICT_PAGE    ? (uint8_t)TRIAL_RES_RB_PAGE
                                                   : (uint8_t)TRIAL_RES_RB_BOOTS;
    if (s == TRIAL_STUCK && !open && st[3] == TRIAL_STUCK_DUPLICATE) { /* a refused apply wrote nothing: no trial to speak of */
        o->state = TRIAL_NONE;
    }
    if (s == TRIAL_ROLLED_BACK && (st[16] & 16u) != 0u) { /* bit 4: a restart is owed */
        o->note = PAGE_NOTE_RESTART;
    }
    o->open = open != 0;
    o->back_ok = open && (s == TRIAL_PENDING || s == TRIAL_STUCK || s == TRIAL_ROLLBACK_OWED || s == TRIAL_ESCAPED);
    o->keep_ok = o->back_ok; /* the same four: APPLIED has not started yet, ROLLED_BACK has nothing left to keep */
}

/* AU1b: the trial line. */
size_t page_line_trial(const PageTrial *t, char *out, size_t cap)
{
    unsigned state = t->state;
    unsigned reason = t->reason;
    static const char *const why[8] = {"", "", "timer", "boots", "page", "", "", ""};
    static const char *const stuck[8] = {"", "count not saved", "card step failed", "read-back failed", "no good copy", "boot ceiling",
                                         "duplicate file", "record damaged"};
    W w;
    if (!begin(&w, out, cap)) {
        return 0;
    }
    if (t->note != 0u) {
        w_s(&w, t->note == PAGE_NOTE_RESTART ? "The old module is back. Restart to finish." : "That was not done.");
        return finish(&w);
    }
    switch (state) {
    case TRIAL_APPLIED:
        w_s(&w, "Trial: new module in place, restart next");
        break;
    case TRIAL_APPLYING:
        w_s(&w, "Trial: the update was cut short");
        break;
    case TRIAL_PENDING:
        w_s(&w, "Trial: testing the new module");
        if (t->secs != TRIAL_SECS_NONE) {
            w_s(&w, ", ");
            w_u(&w, t->secs);
            w_s(&w, " s left");
        }
        break;
    case TRIAL_ROLLBACK_OWED:
    case TRIAL_ROLLED_BACK:
        w_s(&w, state == TRIAL_ROLLED_BACK ? "Trial: went back to the old module" : "Trial: going back to the old module");
        if (reason < 8u && why[reason][0] != '\0') {
            w_s(&w, " (");
            w_s(&w, why[reason]);
            w_s(&w, ")");
        }
        break;
    case TRIAL_STUCK:
        w_s(&w, "Trial: stuck");
        if (reason < 8u && stuck[reason][0] != '\0') {
            w_s(&w, ", ");
            w_s(&w, stuck[reason]);
        }
        break;
    case TRIAL_ESCAPED:
        w_s(&w, "Trial: paused, L+Y was held at start");
        break;
    default:
        break; /* no trial: a blank line */
    }
    return finish(&w);
}

size_t page_line_trial_keys(int keep_ok, int back_ok, int row, char *out, size_t cap)
{
    W w;
    if (!begin(&w, out, cap)) {
        return 0;
    }
    if (row == 0) {
        w_s(&w, keep_ok ? "A: keep the new module" : "");
    } else if (row == 1) {
        w_s(&w, back_ok ? "X: go back to the old one   B: back" : "B: back");
    }
    return finish(&w);
}

size_t page_line_auto(int on, int row, char *out, size_t cap)
{
    W w;
    if (!begin(&w, out, cap)) {
        return 0;
    }
    if (row == 0) {
        w_s(&w, on ? "Auto update:  on" : "Auto update:  off");
    } else if (row == 1) {
        w_s(&w, on ? "A: turn it off   B or L: back" : "A: turn it on   B or L: back");
    }
    return finish(&w);
}
#endif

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

#ifdef MCP_AUTO_UPDATE
static unsigned delete_rank(uint8_t d)
{
    return d == INI_DELETE_ANY ? 2u : d == INI_DELETE_OWN ? 1u : 0u;
}

int page_preset_widens(const McpIni *c)
{
    McpIni n;
    if (c == NULL) {
        return 1;
    }
    n = *c;
    page_preset_next(&n);
    return (n.allow_write > c->allow_write) || (n.allow_install > c->allow_install) || delete_rank(n.allow_delete) > delete_rank(c->allow_delete);
}
#endif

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
#ifdef MCP_RADIO
    if (in->link == PG_RADIO_OFF || in->link == PG_RADIO_RETRY) { /* before link_running: the link is parked on purpose; wins over an update (WO-1) */
        return in->radio_settle ? PAGE_A_RADIO_WAIT : PAGE_A_RADIO;
    }
#endif
#ifdef MCP_AUTO_UPDATE
    if (in->trial) {
        return PAGE_A_TRIAL; /* after the radio states, before an update and a damaged file */
    }
#endif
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

#ifdef MCP_AUTO_UPDATE
static PageAct key_act(const PageKeyIn *in, uint32_t pressed)
#else
PageAct page_key(const PageKeyIn *in, uint32_t pressed)
#endif
{
    uint32_t k;
    int m;
    if (in == NULL) {
        return PA_NONE;
    }
    if (in->link == PG_INERT) {
        return (pressed & PAGE_K_B) ? PA_BACK : PA_NONE;
    }
    if (in->folder_view) {
        return (pressed & (PAGE_K_B | PAGE_K_R)) ? PA_FOLDERS : PA_NONE; /* the same action closes the list */
    }
#ifdef MCP_AUTO_UPDATE
    k = pressed & (PAGE_K_A | PAGE_K_X | PAGE_K_Y | PAGE_K_SELECT | PAGE_K_R | PAGE_K_L | PAGE_K_B);
#else
    k = pressed & (PAGE_K_A | PAGE_K_X | PAGE_K_Y | PAGE_K_SELECT | PAGE_K_R | PAGE_K_B);
#endif
    m = page_a_mode(in);
#ifdef MCP_AUTO_UPDATE
    if (in->auto_view && (m == PAGE_A_ON || m == PAGE_A_OFF || m == PAGE_A_START) && in->link != PG_INI_DAMAGED) {
        if (k & PAGE_K_A) {
            return PA_AUTO_SET;
        }
        return (k & (PAGE_K_B | PAGE_K_L)) ? PA_AUTO : PA_NONE;
    }
#endif
    if (k & PAGE_K_A) {
        switch (m) {
#ifdef MCP_AUTO_UPDATE
        case PAGE_A_TRIAL:
            return in->trial_keep_ok ? PA_TRIAL_KEEP : PA_NONE;
#endif
#ifdef MCP_RADIO
        case PAGE_A_RADIO:
            return PA_RADIO_ON;
        case PAGE_A_RADIO_WAIT:
            return PA_NONE;
#endif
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
#ifdef MCP_AUTO_UPDATE
        if (m == PAGE_A_TRIAL) {
            return in->trial_back_ok ? PA_TRIAL_BACK : PA_NONE;
        }
#endif
        if (m == PAGE_A_UPDATE) {
            return PA_UPDATE_DISCARD;
        }
        return in->link == PG_INI_DAMAGED ? PA_NONE : PA_NEWCODE;
    }
#ifdef MCP_AUTO_UPDATE
    if (m == PAGE_A_TRIAL) {
        return (k & PAGE_K_B) ? PA_BACK : PA_NONE;
    }
#endif
    if (m == PAGE_A_UPDATE) {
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
#ifdef MCP_AUTO_UPDATE
    if (k & PAGE_K_L) {
        return PA_AUTO;
    }
#endif
    return (k & PAGE_K_B) ? PA_BACK : PA_NONE;
}

#ifdef MCP_AUTO_UPDATE
/* Does this final act need a press on the console itself? Narrowing acts (auto off, discard, off, forget) do not. */
static int act_needs_press(PageAct a, const PageKeyIn *in)
{
    switch (a) {
    case PA_UPDATE_USE:
    case PA_TRIAL_KEEP:
    case PA_TRIAL_BACK:
    case PA_NEWCODE:
    case PA_ENABLE:
    case PA_RESET:
        return 1;
    case PA_PRESET:
        return in->preset_no_widen == 0u; /* unset asks for a press */
    case PA_AUTO_SET:
        return in->auto_on == 0u; /* turning it on */
    default:
        return 0;
    }
}

PageAct page_key(const PageKeyIn *in, uint32_t pressed)
{
    PageAct a = key_act(in, pressed);
    if (in == NULL || !act_needs_press(a, in)) {
        return a;
    }
    if (in->phys == 1u) {
        return a;
    }
    if (in->phys == 2u && in->input_free == 1u) {
        return a; /* the register cannot be read and no input is armed: a real hand is the only source left */
    }
    return PA_NOT_PHYSICAL; /* no, unreadable with input armed, or a value nobody defined */
}
#endif

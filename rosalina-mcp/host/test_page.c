/* SPDX-License-Identifier: GPL-3.0-or-later
 * M2-2: the network reasons and the release timer (netctl.c), and the MCP page as pure functions (page.c): the fixed status
 * words, every line within 50 columns, the preset cycle, the folder list and the key rules.
 */
#include <stdio.h>
#include <string.h>

#include "../src/core/netctl.h"
#include "../src/core/page.h"

static int g_failed;
static int g_checks;

static void expect(int cond, const char *what)
{
    g_checks++;
    if (!cond) {
        printf("FAIL %s\n", what);
        g_failed++;
    }
}

/* A padded line: exactly PAGE_COLS long, and its text before the padding equals want. */
static void line_is(const char *b, size_t n, const char *want, const char *what)
{
    size_t w = strlen(want);
    size_t i;
    int ok = strlen(b) == PAGE_COLS && n == w && strncmp(b, want, w) == 0;
    for (i = w; ok && i < PAGE_COLS; i++) {
        ok = b[i] == ' ';
    }
    expect(ok, what);
}

static void netctl_release_timer(void)
{
    NetCtl n;
    netctl_init(&n);
    expect(netctl_active(&n, 1000u) == 0u, "fresh: no reason");
    expect(netctl_suspend(&n, NCR_RELEASE, 1000u, 2u) == NCR_RELEASE, "release set");
    expect(netctl_active(&n, 1000u + 119999u) == NCR_RELEASE, "release holds 1 ms before the end");
    expect(netctl_release_left_min(&n, 1000u) == 2u, "2 min left at the start");
    expect(netctl_release_left_min(&n, 1000u + 60001u) == 1u, "minutes left, rounded up");
    expect(netctl_active(&n, 1000u + 120000u) == 0u, "release ends at the deadline");
    expect(netctl_release_left_min(&n, 1000u + 120000u) == 0u, "no minutes left after it");
    netctl_suspend(&n, NCR_RELEASE, 0u, 0u);
    expect(netctl_release_left_min(&n, 0u) == 1u, "0 min is 1");
    netctl_suspend(&n, NCR_RELEASE, 0u, 500u);
    expect(netctl_release_left_min(&n, 0u) == 60u, "500 min is 60");
    netctl_init(&n);
    netctl_suspend(&n, NCR_RELEASE, 0xFFFFFF00u, 1u);
    expect(netctl_active(&n, 0xFFFFFF00u + 59999u) == NCR_RELEASE, "wrap-safe, still on");
    expect(netctl_active(&n, 0xFFFFFF00u + 60000u) == 0u, "wrap-safe, ended");
}

static void netctl_reasons(void)
{
    NetCtl n;
    netctl_init(&n);
    netctl_suspend(&n, NCR_SLEEP, 5u, 0u);
    netctl_suspend(&n, NCR_RELEASE, 5u, 1u);
    expect(netctl_active(&n, 6u) == (NCR_SLEEP | NCR_RELEASE), "two reasons at once");
    expect(netctl_resume(&n, NCR_SLEEP) == NCR_RELEASE, "resume one, the other stays");
    expect(netctl_resume(&n, NCR_RELEASE) == 0u && netctl_release_left_min(&n, 6u) == 0u, "resume the release early");
    expect(netctl_suspend(&n, 0x80u, 0u, 0u) == 0u, "unknown reason does nothing");
    expect(netctl_suspend(&n, NCR_STOP, 0u, 0u) == NCR_STOP, "stop");
    expect(netctl_active(&n, 0xFFFFFFFFu) == NCR_STOP, "a stop has no timer");
    expect(netctl_suspend(NULL, NCR_STOP, 0u, 0u) == 0u && netctl_active(NULL, 0u) == 0u && netctl_resume(NULL, 1u) == 0u, "NULL is safe");
}

static void check_word(PageLink k, uint32_t code, uint32_t min, uint32_t cl, int paired, const char *want)
{
    char b[PAGE_COLS + 1u];
    char full[PAGE_COLS + 1u];
    PageLinkIn in;
    size_t n;
    memset(&in, 0, sizeof in);
    in.link = k;
    in.code = code;
    in.minutes = min;
    in.clients = cl;
    in.paired = paired;
    n = page_line_link(&in, b, sizeof b);
    snprintf(full, sizeof full, "Link:       %s", want);
    line_is(b, n, full, want);
}

static void page_words(void)
{
    char b[PAGE_COLS + 1u];
    PageLinkIn in;
    check_word(PG_OFF, 0, 0, 0, 0, "off");
    check_word(PG_STARTING, 0, 0, 0, 0, "starting");
    check_word(PG_WAIT_WIFI, 0, 0, 0, 0, "waiting for Wi-Fi");
    check_word(PG_LISTEN_FAILED, 0x3BEEFu, 0, 0, 0, "listen failed 0x3beef");
    check_word(PG_READY, 0, 0, 1, 1, "ready, paired, 1 client");
    check_word(PG_READY, 0, 0, 0, 0, "ready, not paired, 0 clients");
    check_word(PG_READY, 0, 0, 3, 1, "ready, paired, 3 clients");
    check_word(PG_START_FAILED, 0xC8A0u, 0, 0, 0, "paused after a failed start 0xc8a0");
    check_word(PG_PAUSED, 0, 0, 0, 0, "paused after a failed start");
    check_word(PG_SKIPPED, 0, 0, 0, 0, "skipped this boot");
    check_word(PG_INERT, 0, 0, 0, 0, "does not match this Luma");
    check_word(PG_RELEASED, 0, 12, 0, 0, "released for 12 min");
    check_word(PG_SETTLING, 0, 0, 0, 0, "finishing an interrupted write");
    check_word(PG_INI_DAMAGED, 0, 0, 0, 0, "settings file damaged");
    check_word(PG_LOW_MEMORY, 0, 0, 0, 0, "not enough memory, link off");
    memset(&in, 0, sizeof in);
    in.link = PG_READY;
    expect(page_line_link(&in, b, PAGE_COLS) == 0u && b[0] == '\0', "a buffer under 51 bytes gives an empty line");
    expect(page_line_link(NULL, b, sizeof b) == 0u, "NULL input");
}

static void page_lines(void)
{
    char b[PAGE_COLS + 1u];
    size_t n;
    McpIni ini;
    static GrantList g;
    const uint32_t ip = 192u | (0u << 8) | (2u << 16) | (20u << 24);
    n = page_line_mode(1, b, sizeof b);
    line_is(b, n, "MCP mode:   ON   (starts at every boot)", "mode on");
    n = page_line_mode(0, b, sizeof b);
    line_is(b, n, "MCP mode:   OFF", "mode off");
    n = page_line_wifi(PG_READY, ip, b, sizeof b);
    line_is(b, n, "Wi-Fi:      connected      IP 192.0.2.20", "wifi with the address");
    n = page_line_wifi(PG_WAIT_WIFI, 0u, b, sizeof b);
    line_is(b, n, "Wi-Fi:      not connected", "wifi down");
    n = page_line_wifi(PG_OFF, 0u, b, sizeof b);
    line_is(b, n, "Wi-Fi:      no address (link not running)", "link not running");
    n = page_line_ports(4960u, b, sizeof b);
    line_is(b, n, "Ports:      link 4960  input 4950  debugger 4000", "ports");
    n = page_line_lost(2u, 2u, 0, b, sizeof b);
    line_is(b, n, "Link stopped; input + debugger still on for Mac", "lost: both");
    n = page_line_lost(2u, 0u, 0, b, sizeof b);
    line_is(b, n, "Link stopped; input still on for the Mac", "lost: input");
    n = page_line_lost(1u, 2u, 0, b, sizeof b);
    line_is(b, n, "Link stopped; debugger still on for the Mac", "lost: debugger (input by hand is not named)");
    n = page_line_lost(2u, 0u, 1, b, sizeof b);
    line_is(b, n, "Close the applet, A = link again, or stop in menu", "lost: how to go on");
    n = page_line_lost(1u, 0u, 0, b, sizeof b);
    line_is(b, n, "", "lost: nothing of the link's: blank row 0");
    n = page_line_lost(0u, 0u, 1, b, sizeof b);
    line_is(b, n, "", "lost: nothing of the link's: blank row 1");
    expect(page_line_lost(2u, 2u, 0, b, PAGE_COLS) == 0u, "lost: a short buffer gives an empty line");
    n = page_line_onoff("Input:      ", 0, b, sizeof b);
    line_is(b, n, "Input:      off", "input off");
    n = page_line_onoff("Debugger:   ", 1, b, sizeof b);
    line_is(b, n, "Debugger:   on", "debugger on");
    n = page_line_memory(76226560u, 0x800000u, 0, b, sizeof b);
    line_is(b, n, "Memory:     SYSTEM 72.6 MB free (floor 8.0)", "memory line (rounded down)");
    n = page_line_memory(1000u, 0x800000u, 1, b, sizeof b);
    line_is(b, n, "Memory:     SYSTEM low (floor 8.0)", "memory low");
    n = page_line_memory(UINT64_MAX, 0x800000u, 0, b, sizeof b);
    line_is(b, n, "Memory:     SYSTEM not read yet (floor 8.0)", "memory not read yet");
    ini_defaults(&ini);
    n = page_line_allowed(&ini, b, sizeof b);
    line_is(b, n, "Allowed:    files, install, delete own", "allowed: default");
    ini.allow_launch = INI_DELETE_OWN;
    n = page_line_allowed(&ini, b, sizeof b);
    line_is(b, n, "Allowed:    files, install, delete own, launch own", "LF-2 G2: launch own is named (any is the unsaid default)");
    ini.allow_launch = INI_DELETE_OFF;
    n = page_line_allowed(&ini, b, sizeof b);
    line_is(b, n, "Allowed:    files, install, delete own, launch off", "LF-2 G2: launch off is named");
    ini.allow_launch = INI_DELETE_ANY;
    ini.allow_install = 0;
    n = page_line_allowed(&ini, b, sizeof b);
    line_is(b, n, "Allowed:    files, delete own", "allowed: custom is spelled out");
    ini_deny_all(&ini);
    n = page_line_allowed(&ini, b, sizeof b);
    expect(strncmp(b, "Allowed:    ", 12u) == 0 && n > 12u && n <= PAGE_COLS, "allowed: damaged file");
    memset(&g, 0, sizeof g);
    n = page_line_ai_writes(&g, b, sizeof b);
    line_is(b, n, "AI may write: /3ds-mcp /3ds", "no grants");
    g.count = 1u;
    n = page_line_ai_writes(&g, b, sizeof b);
    line_is(b, n, "AI may write: /3ds-mcp /3ds +1 folder", "one grant");
    g.count = 16u;
    n = page_line_ai_writes(&g, b, sizeof b);
    line_is(b, n, "AI may write: /3ds-mcp /3ds +16 folders", "sixteen grants");
    n = page_line_pair(1, 0, 0u, "ABCDEFGH", 1, b, sizeof b);
    line_is(b, n, "Paired. Nothing to type.", "paired");
    n = page_line_pair(1, 1, 0u, "ABCDEFGH", 1, b, sizeof b);
    line_is(b, n, "", "paired: other rows empty");
    n = page_line_pair(0, 0, 0u, "ABCDEFGH", 1, b, sizeof b);
    line_is(b, n, "Not paired yet. On the Mac, type:", "not paired row 0");
    n = page_line_pair(0, 1, ip, "K7QF2M9X", 1, b, sizeof b);
    expect(strncmp(b, "  3ds-mcp pair 192.0.2.20 ", 26u) == 0 && n > 26u && n <= PAGE_COLS, "not paired: the command");
    n = page_line_pair(0, 1, 0u, "K7QF2M9X", 0, b, sizeof b);
    line_is(b, n, "  (a code appears in a moment)", "no code yet");
    n = page_line_pair(0, 2, 0u, NULL, 0, b, sizeof b);
    line_is(b, n, "Then tell the AI: the console is paired.", "not paired row 2");
    n = page_line_keys(PAGE_A_RESET, 0, b, sizeof b);
    line_is(b, n, "A: reset settings  X: new code", "keys: reset");
    n = page_line_keys(PAGE_A_ON, 0, b, sizeof b);
    line_is(b, n, "A: turn on         X: new code", "keys: on");
    n = page_line_keys(PAGE_A_OFF, 1, b, sizeof b);
    line_is(b, n, "Y: forget the Mac  SELECT: change what is allowed", "keys row 1");
    n = page_line_keys(PAGE_A_OFF, 2, b, sizeof b);
#ifdef MCP_AUTO_UPDATE
    line_is(b, n, "R: folder list     L: auto update     B: back", "keys row 2 names L where L works");
    n = page_line_keys(PAGE_A_RESET, 2, b, sizeof b);
#endif
    line_is(b, n, "R: folder list     B: back", "keys row 2");
}

static void page_presets(void)
{
    McpIni ini;
    unsigned k;
    ini_defaults(&ini);
    expect(page_preset_of(&ini) == 0, "default is preset 0");
    for (k = 0; k < PAGE_PRESETS; k++) {
        expect(page_preset_of(&ini) == (int)k, "the cycle goes 0,1,2,3 in order");
        page_preset_next(&ini);
    }
    expect(page_preset_of(&ini) == 0, "after four presses, back to the default");
    page_preset_next(&ini);
    expect(ini.allow_write && ini.allow_install && ini.allow_delete == INI_DELETE_ANY, "preset 1");
    page_preset_next(&ini);
    expect(ini.allow_write && ini.allow_install && ini.allow_delete == INI_DELETE_OFF, "preset 2");
    page_preset_next(&ini);
    expect(!ini.allow_write && !ini.allow_install && ini.allow_delete == INI_DELETE_OFF, "preset 3");
    ini.allow_write = 0;
    ini.allow_install = 1;
    ini.allow_delete = INI_DELETE_OWN;
    expect(page_preset_of(&ini) == -1, "a mix is no preset");
    page_preset_next(&ini);
    expect(page_preset_of(&ini) == 0, "a mix goes to preset 0");
    expect(strcmp(page_preset_name(3), "read only") == 0 && strcmp(page_preset_name(9), "custom") == 0, "names");
    page_preset_next(NULL);
    expect(page_preset_of(NULL) == -1, "NULL is safe");
}

static void page_folders(void)
{
    static GrantList g;
    char b[PAGE_COLS + 1u];
    uint32_t i;
    memset(&g, 0, sizeof g);
    expect(page_folder_count(&g) == 2u && page_folder_count(NULL) == 2u, "two defaults");
    expect(page_folder_line(&g, 0, b, sizeof b) == 8u && strcmp(b, "/3ds-mcp") == 0, "default 0");
    expect(page_folder_line(&g, 1, b, sizeof b) == 4u && strcmp(b, "/3ds") == 0, "default 1");
    expect(page_folder_line(&g, 2, b, sizeof b) == 0u, "no third line");
    g.count = 2u;
    strcpy(g.path[0], "/roms/gba");
    memset(g.path[1], 'a', 200u);
    g.path[1][0] = '/';
    g.path[1][200] = '\0';
    expect(page_folder_count(&g) == 4u, "two grants");
    expect(page_folder_line(&g, 2, b, sizeof b) == 9u && strcmp(b, "/roms/gba") == 0, "grant follows defaults");
    expect(page_folder_line(&g, 3, b, sizeof b) == PAGE_COLS - 1u, "a long path is cut");
    expect(page_folder_line(&g, 4, b, sizeof b) == 0u, "past the end");
    g.count = LISTS_MAX_GRANTS;
    for (i = 0; i < LISTS_MAX_GRANTS; i++) {
        strcpy(g.path[i], "/g");
    }
    expect(page_folder_count(&g) == 18u && page_folder_line(&g, 17, b, sizeof b) == 2u, "sixteen grants");
    expect(page_folder_line(&g, 18, b, sizeof b) == 0u, "no seventeenth");
    expect(page_folder_line(&g, 0, b, 5u) <= 4u, "a small buffer cuts, never overruns");
}

static PageAct key(PageLink l, int en, int run, int upd, int fold, uint32_t k)
{
    PageKeyIn in;
    memset(&in, 0, sizeof in);
    in.link = l;
    in.enabled = en;
    in.link_running = run;
    in.update_ready = upd;
    in.folder_view = fold;
#ifdef MCP_AUTO_UPDATE
    in.phys = 1; /* these rows are about which act a key gives; the real-press rule has its own tests (C10, C17) */
#endif
    return page_key(&in, k);
}

static void page_keys(void)
{
    expect(key(PG_OFF, 0, 0, 0, 0, PAGE_K_A) == PA_ENABLE, "A, mode off: enable");
    expect(key(PG_READY, 1, 1, 0, 0, PAGE_K_A) == PA_DISABLE, "A, running: turn off");
    expect(key(PG_WAIT_WIFI, 1, 1, 0, 0, PAGE_K_A) == PA_DISABLE, "A, waiting for Wi-Fi: turn off");
    expect(key(PG_SKIPPED, 1, 0, 0, 0, PAGE_K_A) == PA_START, "A, skipped: start");
    expect(key(PG_PAUSED, 1, 0, 0, 0, PAGE_K_A) == PA_START, "A, paused: start");
    expect(key(PG_INI_DAMAGED, 0, 0, 0, 0, PAGE_K_A) == PA_RESET, "A, damaged: reset");
    expect(key(PG_INI_DAMAGED, 0, 0, 0, 0, PAGE_K_X) == PA_NONE, "X, damaged: nothing");
    expect(key(PG_INI_DAMAGED, 0, 0, 0, 0, PAGE_K_SELECT) == PA_NONE, "SELECT, damaged: nothing");
    expect(key(PG_INI_DAMAGED, 0, 0, 0, 0, PAGE_K_Y) == PA_NONE, "Y, damaged: nothing");
    expect(key(PG_INI_DAMAGED, 0, 0, 0, 0, PAGE_K_B) == PA_BACK, "B, damaged: back");
    expect(key(PG_READY, 1, 1, 0, 0, PAGE_K_SELECT) == PA_PRESET, "SELECT");
    expect(key(PG_READY, 1, 1, 0, 0, PAGE_K_Y) == PA_FORGET, "Y");
    expect(key(PG_READY, 1, 1, 0, 0, PAGE_K_X) == PA_NEWCODE, "X");
    expect(key(PG_READY, 1, 1, 0, 0, PAGE_K_R) == PA_FOLDERS, "R");
    expect(key(PG_READY, 1, 1, 0, 0, PAGE_K_B) == PA_BACK, "B");
    expect(key(PG_READY, 1, 1, 0, 0, 0u) == PA_NONE, "no key");
    expect(key(PG_READY, 1, 1, 0, 0, 0x8u | 0x1000u) == PA_NONE, "unbound keys");
    expect(key(PG_READY, 1, 1, 0, 0, PAGE_K_A | PAGE_K_B) == PA_DISABLE, "A wins over B");
    expect(key(PG_READY, 1, 1, 0, 1, PAGE_K_A) == PA_NONE, "folder list: A nothing");
    expect(key(PG_READY, 1, 1, 0, 1, PAGE_K_B) == PA_FOLDERS && key(PG_READY, 1, 1, 0, 1, PAGE_K_R) == PA_FOLDERS, "folder list: B and R leave it");
    expect(key(PG_INERT, 0, 0, 0, 0, PAGE_K_A) == PA_NONE && key(PG_INERT, 0, 0, 0, 0, PAGE_K_Y) == PA_NONE && key(PG_INERT, 0, 0, 0, 0, PAGE_K_R) == PA_NONE, "inert: no action");
    expect(key(PG_INERT, 0, 0, 0, 0, PAGE_K_B) == PA_BACK, "inert: B");
    expect(key(PG_READY, 1, 1, 1, 0, PAGE_K_A) == PA_UPDATE_USE && key(PG_READY, 1, 1, 1, 0, PAGE_K_X) == PA_UPDATE_DISCARD, "update: A, X");
    expect(key(PG_READY, 1, 1, 1, 0, PAGE_K_Y) == PA_NONE && key(PG_READY, 1, 1, 1, 0, PAGE_K_SELECT) == PA_NONE && key(PG_READY, 1, 1, 1, 0, PAGE_K_R) == PA_NONE, "update: nothing else");
    expect(key(PG_READY, 1, 1, 1, 0, PAGE_K_B) == PA_BACK, "update: B");
    expect(page_key(NULL, PAGE_K_A) == PA_NONE, "NULL");
}

/* B1: every combination of link word x enabled x link_running x update_ready. A's action equals the action page_a_mode names, and a
 * running link never gives PA_ENABLE or PA_START. Fails if page_key tests enabled before link_running again. */
static void page_a_exhaustive(void)
{
    int l, en, run, upd;
    for (l = 0; l < (int)PG_LINK_KINDS; l++) {
        for (en = 0; en <= 1; en++) {
            for (run = 0; run <= 1; run++) {
                for (upd = 0; upd <= 1; upd++) {
                    PageKeyIn in;
                    PageAct a, want;
                    int m;
                    memset(&in, 0, sizeof in);
                    in.link = (PageLink)l;
                    in.enabled = en;
                    in.link_running = run;
                    in.update_ready = upd;
#ifdef MCP_AUTO_UPDATE
                    in.phys = 1;
#endif
                    m = page_a_mode(&in);
                    a = page_key(&in, PAGE_K_A);
                    if (l == PG_INERT) {
                        expect(a == PA_NONE, "A inert: nothing");
                        continue;
                    }
#ifdef MCP_RADIO
                    if (l == PG_RADIO_OFF || l == PG_RADIO_RETRY) {
                        expect(a == PA_RADIO_ON && m == PAGE_A_RADIO, "A in the radio states turns the radio on, whatever else is set");
                        continue;
                    }
#endif
                    if (upd) {
                        expect(a == PA_UPDATE_USE, "A, update ready: use it");
                        continue;
                    }
                    want = m == PAGE_A_RESET ? PA_RESET : m == PAGE_A_OFF ? PA_DISABLE : m == PAGE_A_START ? PA_START : PA_ENABLE;
                    expect(a == want, "A equals the action page_a_mode names");
                    expect(m == (l == PG_INI_DAMAGED ? PAGE_A_RESET : run ? PAGE_A_OFF : en ? PAGE_A_START : PAGE_A_ON), "page_a_mode: reset, off, start, on");
                    if (run) {
                        expect(a != PA_ENABLE && a != PA_START, "a running link never gets enable or start");
                    }
                }
            }
        }
    }
    expect(key(PG_READY, 0, 1, 0, 0, PAGE_K_A) == PA_DISABLE, "B1: debug start with enabled 0, A stops it");
    expect(page_a_mode(NULL) == PAGE_A_ON, "page_a_mode NULL");
}

static void page_update_lines(void)
{
    char b[96];
    const uint8_t sha[4] = {0x1a, 0x2b, 0x3c, 0x4d};
    size_t n = page_line_update(266u, sha, 0, b, sizeof b);
    line_is(b, n, "Update ready: mcp-266, sha 1a2b3c4d", "M6d row 0: build and the same eight digits the Mac prints");
    n = page_line_update(0u, sha, 0, b, sizeof b);
    line_is(b, n, "Update ready: mcp-?, sha 1a2b3c4d", "M6d row 0: no build number (0)");
    n = page_line_update(1u, sha, 1, b, sizeof b);
    line_is(b, n, "A: use at next boot  X: discard", "M6d row 1");
    n = page_line_update(1u, sha, 2, b, sizeof b);
    line_is(b, n, "B: back", "M6d row 2");
    expect(page_line_update(1u, NULL, 0, b, sizeof b) == 0u, "M6d: no hash, no line");
    expect(page_line_update(1u, sha, 0, b, 8u) == 0u, "M6d: a buffer too small gives nothing");
}

#ifdef MCP_RADIO
/* C9 (WO-1): the radio states. All rows of page_line_radio joined with single spaces, each row within PAGE_COLS. */
static void radio_text(const PageLinkIn *in, char *all, size_t cap)
{
    char b[PAGE_COLS + 1u];
    int r;
    all[0] = '\0';
    for (r = 0; r < PAGE_RADIO_ROWS; r++) {
        size_t n = page_line_radio(in, r, b, sizeof b);
        expect(n <= PAGE_COLS && strlen(b) <= PAGE_COLS, "C9: a radio row fits the page width");
        b[n] = '\0'; /* the row is padded to the page width; the text is the first n bytes */
        while (n > 0u && b[n - 1u] == ' ') {
            b[--n] = '\0';
        }
        if (n > 0u && strlen(all) + n + 2u < cap) {
            if (all[0] != '\0') {
                strcat(all, " ");
            }
            strcat(all, b);
        }
    }
}

static void radio_left(uint32_t sec, const char *want)
{
    char all[512];
    char key[64];
    PageLinkIn in;
    memset(&in, 0, sizeof in);
    in.link = PG_RADIO_OFF;
    in.radio_s = sec;
    radio_text(&in, all, sizeof all);
    snprintf(key, sizeof key, "on again in %s.", want);
    expect(strstr(all, key) != NULL, want);
    expect(strstr(all, "MCP still turns it on in ") != NULL && strstr(all, want) != NULL, "C9: the hand line has the same time");
}

static void page_radio(void)
{
    char all[512];
    char b[PAGE_COLS + 1u];
    PageLinkIn in;
    PageKeyIn k;
    memset(&in, 0, sizeof in);
    radio_left(1u, "1 second");
    radio_left(119u, "119 seconds");
    radio_left(120u, "2 minutes");
    radio_left(121u, "3 minutes");
    radio_left(7199u, "120 minutes");
    radio_left(7200u, "2 hours");
    radio_left(172799u, "48 hours");
    radio_left(172800u, "2 days");
    radio_left(1209600u, "14 days");
    in.link = PG_RADIO_OFF;
    in.radio_s = 30u;
    radio_text(&in, all, sizeof all);
    expect(strstr(all, "A: turn it on now") != NULL && strstr(all, "Toggle Wireless") != NULL, "C9: the off page names A and a way that needs no fork thread");
    in.radio_settle = 1;
    radio_text(&in, all, sizeof all);
    expect(strstr(all, "waits for this menu to close") != NULL && strstr(all, "A:") == NULL, "C9: ASSOC / SETTLE: the wait line, no A line");
    in.radio_settle = 0;
    in.radio_boot = 1;
    radio_text(&in, all, sizeof all);
    expect(strstr(all, "off by MCP when the console restarted") != NULL, "C9: the boot line");
    memset(&in, 0, sizeof in);
    in.link = PG_RADIO_RETRY;
    radio_text(&in, all, sizeof all);
    expect(strstr(all, "could not turn it back on") != NULL && strstr(all, "Wireless Communication") != NULL, "C9: the retry line");
    expect(page_line_radio(&in, PAGE_RADIO_ROWS, b, sizeof b) == 0u && page_line_radio(&in, -1, b, sizeof b) == 0u && page_line_radio(NULL, 0, b, sizeof b) == 0u,
           "C9: rows out of range and NULL give nothing");
    expect(page_line_radio(&in, 0, b, 10u) == 0u, "C9: a buffer under 51 bytes gives nothing");
    check_word(PG_RADIO_OFF, 0, 0, 0, 0, "wireless off by MCP");
    check_word(PG_RADIO_RETRY, 0, 0, 0, 0, "wireless could not be turned on");
    memset(&k, 0, sizeof k);
    k.link = PG_RADIO_OFF;
    k.link_running = 1;
    k.enabled = 1;
#ifdef MCP_AUTO_UPDATE
    k.phys = 1; /* the key meanings, not the real-press rule (C10) */
#endif
    expect(page_a_mode(&k) == PAGE_A_RADIO && page_key(&k, PAGE_K_A) == PA_RADIO_ON, "C9: A in PG_RADIO_OFF turns the radio on");
    k.update_ready = 1;
    expect(page_key(&k, PAGE_K_A) == PA_RADIO_ON, "C9: A wins over an update ready");
    k.update_ready = 0;
    k.radio_settle = 1;
    expect(page_a_mode(&k) == PAGE_A_RADIO_WAIT && page_key(&k, PAGE_K_A) == PA_NONE, "C9: A in ASSOC / SETTLE does nothing");
    k.radio_settle = 0;
    k.link = PG_RADIO_RETRY;
    expect(page_key(&k, PAGE_K_A) == PA_RADIO_ON, "C9: A in PG_RADIO_RETRY turns the radio on");
    expect(page_key(&k, PAGE_K_B) == PA_BACK && page_key(&k, PAGE_K_X) == PA_NEWCODE, "C9: the other keys keep their meaning");
    expect(page_line_keys(PAGE_A_RADIO, 0, b, sizeof b) > 0u && strstr(b, "wireless on now") != NULL, "C9: legend, A turns wireless on");
    expect(page_line_keys(PAGE_A_RADIO_WAIT, 0, b, sizeof b) > 0u && strstr(b, "A: (wait)") != NULL, "C9: legend, A waits");
    /* M6d merge: the radio wins over a staged update in every key, and the mode says so (the glue draws and acts by the mode) */
    memset(&k, 0, sizeof k);
    k.link = PG_RADIO_OFF;
    k.update_ready = 1;
#ifdef MCP_AUTO_UPDATE
    k.phys = 1;
#endif
    expect(page_a_mode(&k) == PAGE_A_RADIO, "merge: radio off with an update ready: the mode is the radio's");
    expect(page_key(&k, PAGE_K_A) == PA_RADIO_ON, "merge: A turns the radio on, not the update");
    expect(page_key(&k, PAGE_K_X) == PA_NEWCODE && page_key(&k, PAGE_K_SELECT) == PA_PRESET, "merge: X and SELECT keep their meaning");
    k.radio_settle = 1;
    expect(page_key(&k, PAGE_K_A) == PA_NONE, "merge: ASSOC / SETTLE with an update ready: A does nothing");
    k.radio_settle = 0;
    k.link = PG_RADIO_RETRY;
    expect(page_key(&k, PAGE_K_A) == PA_RADIO_ON, "merge: the retry state with an update ready: A turns the radio on");
}
#endif

#ifdef MCP_AUTO_UPDATE
/* ---- AU1b: the real-press rule, trial mode, the auto view, the trial and auto lines ---- */
static PageAct keyx(const PageKeyIn *base, uint32_t k, unsigned phys, unsigned armed)
{
    PageKeyIn in = *base;
    in.phys = (uint8_t)phys;
    in.input_free = (uint8_t)(armed == 0u);
    return page_key(&in, k);
}

static int needs_press(PageAct a, const PageKeyIn *in)
{
    return a == PA_UPDATE_USE || a == PA_TRIAL_KEEP || a == PA_TRIAL_BACK || a == PA_NEWCODE || a == PA_ENABLE || a == PA_RESET ||
           (a == PA_PRESET && !in->preset_no_widen) || (a == PA_AUTO_SET && !in->auto_on);
}

/* C10: the decision of a real press on one fixed mode for each act that needs one: phys no / yes / unreadable with and without input armed */
static void real_press_table(void)
{
    PageKeyIn b;
    memset(&b, 0, sizeof b);
    b.link = PG_READY; /* A turns the link off: narrowing, needs nothing */
    b.link_running = 1;
    b.enabled = 1;
    expect(keyx(&b, PAGE_K_A, 0, 0) == PA_DISABLE && keyx(&b, PAGE_K_A, 1, 0) == PA_DISABLE && keyx(&b, PAGE_K_A, 2, 1) == PA_DISABLE, "C10 A turning the link off is narrowing: no press needed, whatever phys says");
    memset(&b, 0, sizeof b);
    b.link = PG_OFF; /* A enables */
    expect(keyx(&b, PAGE_K_A, 0, 0) == PA_NOT_PHYSICAL, "C10 enable, phys no: refused");
    expect(keyx(&b, PAGE_K_A, 1, 0) == PA_ENABLE, "C10 enable, phys yes: accepted");
    expect(keyx(&b, PAGE_K_A, 1, 1) == PA_ENABLE, "C10 enable, phys yes with input armed: accepted");
    expect(keyx(&b, PAGE_K_A, 2, 0) == PA_ENABLE, "C10 enable, register unreadable and no input armed: accepted");
    expect(keyx(&b, PAGE_K_A, 2, 1) == PA_NOT_PHYSICAL, "C10 enable, register unreadable with input armed: refused");
    expect(keyx(&b, PAGE_K_A, 3, 0) == PA_NOT_PHYSICAL && keyx(&b, PAGE_K_A, 255, 0) == PA_NOT_PHYSICAL, "C10 a phys value nobody defined is refused");
    expect(page_key(&b, PAGE_K_A) == PA_NOT_PHYSICAL, "C10 a caller that leaves phys at 0 is refused");
    expect(keyx(&b, PAGE_K_X, 0, 0) == PA_NOT_PHYSICAL && keyx(&b, PAGE_K_X, 1, 0) == PA_NEWCODE, "C10 a new pairing code needs a press");
    expect(keyx(&b, PAGE_K_Y, 0, 0) == PA_FORGET, "C10 forget is narrowing: no press needed");
    expect(keyx(&b, PAGE_K_B, 0, 0) == PA_BACK && keyx(&b, PAGE_K_R, 0, 0) == PA_FOLDERS, "C10 back and the folder list need none");
    b.preset_no_widen = 0;
    expect(keyx(&b, PAGE_K_SELECT, 0, 0) == PA_NOT_PHYSICAL && keyx(&b, PAGE_K_SELECT, 1, 0) == PA_PRESET, "C10 a widening preset needs a press");
    b.preset_no_widen = 1;
    expect(keyx(&b, PAGE_K_SELECT, 0, 0) == PA_PRESET, "C10 a preset that does not widen needs none");
    memset(&b, 0, sizeof b);
    b.link = PG_INI_DAMAGED;
    expect(keyx(&b, PAGE_K_A, 0, 0) == PA_NOT_PHYSICAL && keyx(&b, PAGE_K_A, 1, 0) == PA_RESET, "C10 reset of a damaged file needs a press");
    memset(&b, 0, sizeof b);
    b.link = PG_READY;
    b.update_ready = 1;
    expect(keyx(&b, PAGE_K_A, 0, 0) == PA_NOT_PHYSICAL && keyx(&b, PAGE_K_A, 1, 0) == PA_UPDATE_USE, "C10 use update needs a press");
    expect(keyx(&b, PAGE_K_X, 0, 0) == PA_UPDATE_DISCARD, "C10 discard is narrowing: no press needed");
    memset(&b, 0, sizeof b);
    b.link = PG_READY;
    b.auto_view = 1;
    expect(keyx(&b, PAGE_K_A, 0, 0) == PA_NOT_PHYSICAL && keyx(&b, PAGE_K_A, 1, 0) == PA_AUTO_SET, "C10 auto off to on needs a press");
    b.auto_on = 1;
    expect(keyx(&b, PAGE_K_A, 0, 0) == PA_AUTO_SET, "C10 auto on to off is narrowing: no press needed");
}

/* trial mode and the auto view: which act each key gives (with phys yes) */
static void trial_and_auto_keys(void)
{
    PageKeyIn t;
    PageKeyIn a;
    memset(&t, 0, sizeof t);
    t.link = PG_READY;
    t.link_running = 1;
    t.enabled = 1;
    t.trial = 1;
    t.trial_back_ok = 1;
    expect(keyx(&t, PAGE_K_A, 1, 0) == PA_NONE && keyx(&t, PAGE_K_A, 0, 0) == PA_NONE, "trial: A does nothing until keep is allowed (APPLIED, ROLLED_BACK, or not set)");
    t.trial_keep_ok = 1;
    expect(keyx(&t, PAGE_K_A, 0, 0) == PA_NOT_PHYSICAL && keyx(&t, PAGE_K_X, 0, 0) == PA_NOT_PHYSICAL, "trial: keep and go back from the Mac are refused");
    expect(page_a_mode(&t) == PAGE_A_TRIAL, "trial: the A mode is trial");
    expect(keyx(&t, PAGE_K_A, 1, 0) == PA_TRIAL_KEEP, "trial: A keeps the new module");
    expect(keyx(&t, PAGE_K_X, 1, 0) == PA_TRIAL_BACK, "trial: X goes back when the old build is there");
    t.trial_back_ok = 0;
    expect(keyx(&t, PAGE_K_X, 1, 0) == PA_NONE, "trial: X does nothing when it is not");
    expect(keyx(&t, PAGE_K_B, 0, 0) == PA_BACK, "trial: B leaves");
    expect(keyx(&t, PAGE_K_Y, 1, 0) == PA_NONE && keyx(&t, PAGE_K_SELECT, 1, 0) == PA_NONE && keyx(&t, PAGE_K_R, 1, 0) == PA_NONE && keyx(&t, PAGE_K_L, 1, 0) == PA_NONE, "trial: Y, SELECT, R and L act on nothing");
    t.update_ready = 1;
    t.link = PG_INI_DAMAGED;
    expect(page_a_mode(&t) == PAGE_A_TRIAL && keyx(&t, PAGE_K_A, 1, 0) == PA_TRIAL_KEEP, "trial comes before update and damaged");
    {
        char line[PAGE_COLS + 1u];
        PageLinkIn li;
        size_t n;
        memset(&li, 0, sizeof li);
        li.link = PG_INI_DAMAGED;
        n = page_line_link(&li, line, sizeof line);
        line_is(line, n, "Link:       settings file damaged", "F1 damaged file with an open trial: the link line names no key");
        n = page_line_trial_keys(1, 1, 0, line, sizeof line);
        line_is(line, n, "A: keep the new module", "F1 damaged file with an open trial: A is named only as keep");
    }
    t.link = PG_RADIO_OFF;
#ifdef MCP_RADIO
    expect(page_a_mode(&t) == PAGE_A_RADIO, "the radio states come before trial");
#endif
    memset(&a, 0, sizeof a);
    a.link = PG_READY;
    a.link_running = 1;
    a.enabled = 1;
    expect(keyx(&a, PAGE_K_L, 0, 0) == PA_AUTO, "L opens the auto view");
    a.link = PG_INI_DAMAGED;
    expect(keyx(&a, PAGE_K_L, 1, 0) == PA_NONE, "L does nothing on a damaged file");
    a.link = PG_INERT;
    expect(keyx(&a, PAGE_K_L, 1, 0) == PA_NONE, "L does nothing when inert");
    a.link = PG_READY;
    a.update_ready = 1;
    expect(keyx(&a, PAGE_K_L, 1, 0) == PA_NONE, "L does nothing while an update is ready");
    a.update_ready = 0;
    a.folder_view = 1;
    expect(keyx(&a, PAGE_K_L, 1, 0) == PA_NONE, "L does nothing in the folder list");
    a.folder_view = 0;
    a.auto_view = 1;
    expect(keyx(&a, PAGE_K_A, 1, 0) == PA_AUTO_SET, "auto view: A sets");
    expect(keyx(&a, PAGE_K_B, 1, 0) == PA_AUTO && keyx(&a, PAGE_K_L, 1, 0) == PA_AUTO, "auto view: B and L leave");
    expect(keyx(&a, PAGE_K_X, 1, 0) == PA_NONE && keyx(&a, PAGE_K_Y, 1, 0) == PA_NONE && keyx(&a, PAGE_K_SELECT, 1, 0) == PA_NONE && keyx(&a, PAGE_K_R, 1, 0) == PA_NONE,
           "auto view: nothing else acts");
}

/* C17: every key in every mode with phys no gives PA_NOT_PHYSICAL or the very act phys yes gives, never a third; PA_NOT_PHYSICAL only for an act
 * that needs a press, and such an act is never given without one. Unreadable with no input armed equals yes; with input armed equals no. */
static void page_a_physical_exhaustive(void)
{
    static const uint32_t keys[7] = {PAGE_K_A, PAGE_K_X, PAGE_K_Y, PAGE_K_SELECT, PAGE_K_R, PAGE_K_L, PAGE_K_B};
    unsigned l, bits, ki;
    unsigned long seen_np = 0;
    for (l = 0; l < (unsigned)PG_LINK_KINDS; l++) {
        for (bits = 0; bits < 1024u; bits++) {
            PageKeyIn in;
            memset(&in, 0, sizeof in);
            in.link = (PageLink)l;
            in.enabled = (int)(bits & 1u);
            in.link_running = (int)((bits >> 1) & 1u);
            in.update_ready = (int)((bits >> 2) & 1u);
            in.folder_view = (int)((bits >> 3) & 1u);
            in.trial = (uint8_t)((bits >> 4) & 1u);
            in.trial_back_ok = (uint8_t)((bits >> 5) & 1u);
            in.trial_keep_ok = (uint8_t)((bits >> 9) & 1u);
            in.auto_view = (uint8_t)((bits >> 6) & 1u);
            in.auto_on = (uint8_t)((bits >> 7) & 1u);
            in.preset_no_widen = (uint8_t)((bits >> 8) & 1u);
            for (ki = 0; ki < 7u; ki++) {
                PageAct no = keyx(&in, keys[ki], 0, 0);
                PageAct yes = keyx(&in, keys[ki], 1, 0);
                PageAct unr0 = keyx(&in, keys[ki], 2, 0);
                PageAct unr1 = keyx(&in, keys[ki], 2, 1);
                int ok = yes != PA_NOT_PHYSICAL && unr0 == yes && (no == yes || no == PA_NOT_PHYSICAL) &&
                         (needs_press(yes, &in) ? (no == PA_NOT_PHYSICAL && unr1 == PA_NOT_PHYSICAL) : (no == yes && unr1 == yes));
                seen_np += (no == PA_NOT_PHYSICAL);
                if (!ok) {
                    printf("  C17 link %u bits %u key %u: no %d yes %d unreadable %d / armed %d\n", l, bits, ki, (int)no, (int)yes, (int)unr0, (int)unr1);
                    g_failed++;
                    g_checks++;
                    return;
                }
            }
        }
    }
    expect(seen_np > 1000u, "C17 the sweep reached PA_NOT_PHYSICAL in many modes");
    expect(1, "C17 every key in every mode: not a real press gives PA_NOT_PHYSICAL or the same act as a real one, never a third");
}

/* C32 (AU1c F7): an input nobody set asks for a real press. All the new inputs left at 0 (phys 0, or phys 2 with input_free unset): no act that
 * widens or approves comes out, in any link state, with any of the older inputs, for any key. */
static void unset_inputs_refuse(void)
{
    static const uint32_t keys[7] = {PAGE_K_A, PAGE_K_X, PAGE_K_Y, PAGE_K_SELECT, PAGE_K_R, PAGE_K_L, PAGE_K_B};
    unsigned l, bits, ki, ph;
    int ok = 1;
    int saw_preset = 0;
    for (l = 0; l < (unsigned)PG_LINK_KINDS && ok; l++) {
        for (bits = 0; bits < 64u && ok; bits++) {
            for (ph = 0; ph < 3u && ok; ph += 2u) { /* phys 0, and phys 2 with input_free left at 0 */
                PageKeyIn in;
                memset(&in, 0, sizeof in);
                in.link = (PageLink)l;
                in.enabled = (int)(bits & 1u);
                in.link_running = (int)((bits >> 1) & 1u);
                in.update_ready = (int)((bits >> 2) & 1u);
                in.folder_view = (int)((bits >> 3) & 1u);
                in.trial = (uint8_t)((bits >> 4) & 1u);
                in.trial_back_ok = (uint8_t)((bits >> 5) & 1u);
                in.phys = (uint8_t)ph;
                for (ki = 0; ki < 7u; ki++) {
                    PageAct a = page_key(&in, keys[ki]);
                    saw_preset |= (a == PA_NOT_PHYSICAL && keys[ki] == PAGE_K_SELECT);
                    if (a == PA_UPDATE_USE || a == PA_TRIAL_KEEP || a == PA_TRIAL_BACK || a == PA_NEWCODE || a == PA_ENABLE || a == PA_RESET || a == PA_PRESET) {
                        printf("  C32 link %u bits %u phys %u key %u gave act %d\n", l, bits, ph, ki, (int)a);
                        ok = 0;
                    }
                }
            }
        }
    }
    expect(ok, "C32 inputs left at 0 never give an act that widens or approves, with phys 0 or phys 2 and no input_free");
    expect(saw_preset, "C32 SELECT with preset_no_widen unset is refused as not physical (the preset widens until the glue says it does not)");
    {
        PageKeyIn in;
        memset(&in, 0, sizeof in);
        in.link = PG_OFF;
        in.phys = 2;
        expect(page_key(&in, PAGE_K_A) == PA_NOT_PHYSICAL, "C32 phys 2 with input_free unset: enable refused");
        in.input_free = 1;
        expect(page_key(&in, PAGE_K_A) == PA_ENABLE, "C32 phys 2 with input_free 1: enable accepted");
        in.phys = 0;
        in.link = PG_READY;
        in.auto_view = 1;
        expect(page_key(&in, PAGE_K_A) == PA_NOT_PHYSICAL, "C32 auto_on unset in the auto view: turning it on is refused");
    }
}

static void page_preset_widening(void)
{
    McpIni c, d;
    unsigned i;
    int w;
    ini_defaults(&c); /* preset 0 -> 1: delete own -> any widens */
    expect(page_preset_widens(&c) == 1, "widens: delete own to any");
    c.allow_delete = INI_DELETE_ANY; /* 1 -> 2: any -> off narrows */
    expect(page_preset_widens(&c) == 0, "widens: delete any to off narrows");
    c.allow_delete = INI_DELETE_OFF; /* 2 -> 3: files and install go off */
    expect(page_preset_widens(&c) == 0, "widens: files, install to read only narrows");
    c.allow_write = 0;
    c.allow_install = 0; /* 3 -> 0 widens everything */
    expect(page_preset_widens(&c) == 1, "widens: read only to the first preset widens");
    c.allow_write = 1;
    c.allow_install = 0; /* a custom ini goes to preset 0 */
    c.allow_delete = INI_DELETE_ANY;
    expect(page_preset_widens(&c) == 1, "widens: custom (install off) goes to preset 0 which turns install on");
    expect(page_preset_widens(NULL) == 1, "widens: NULL counts as widening");
    for (i = 0; i < 8u; i++) { /* the verdict equals a field-by-field comparison over every combination */
        ini_defaults(&c);
        c.allow_write = (uint8_t)(i & 1u);
        c.allow_install = (uint8_t)((i >> 1) & 1u);
        c.allow_delete = (uint8_t)((i >> 2) & 1u ? INI_DELETE_ANY : INI_DELETE_OFF);
        d = c;
        page_preset_next(&d);
        w = d.allow_write > c.allow_write || d.allow_install > c.allow_install || (c.allow_delete == INI_DELETE_OFF && d.allow_delete != INI_DELETE_OFF) ||
            (c.allow_delete == INI_DELETE_OWN && d.allow_delete == INI_DELETE_ANY);
        expect(page_preset_widens(&c) == w, "widens agrees with the fields");
    }
}

/* one STATUS reply's 18 bytes -> the page's view (AU3c, G25) */
static PageTrial view(unsigned state, unsigned result, unsigned stuck, unsigned flags, unsigned verdict, int open)
{
    uint8_t st[TRIAL_STATUS_LEN];
    PageTrial v;
    memset(st, 0, sizeof st);
    st[0] = (uint8_t)state;
    st[1] = (uint8_t)result;
    st[2] = 2u;
    st[3] = (uint8_t)stuck;
    st[4] = 0x8Eu;
    st[5] = 0x01u;
    st[16] = (uint8_t)flags;
    memset(&v, 0xFF, sizeof v);
    page_trial_view(st, verdict, open, &v);
    return v;
}

/* what the page says and offers in every state of a trial; the numbers of an earlier trial never show */
static void trial_views(void)
{
    char b[PAGE_COLS + 1u];
    PageTrial v;
    size_t n;
    v = view(TRIAL_NONE, TRIAL_RES_RB_TIMER, 0, 0, 0, 0);
    n = page_line_trial(&v, b, sizeof b);
    line_is(b, n, "", "G25 none: the result of an earlier trial does not show");
    expect(!v.open && !v.keep_ok && !v.back_ok && v.note == 0u, "G25 none: nothing offered");
    v = view(TRIAL_APPLIED, TRIAL_RES_RB_TIMER, TRIAL_STUCK_DUPLICATE, 0, 0, 1);
    n = page_line_trial(&v, b, sizeof b);
    line_is(b, n, "Trial: new module in place, restart next", "G25 applied: no reason of an earlier trial");
    expect(v.open && !v.keep_ok && !v.back_ok, "G25 applied: trial mode, neither key");
    v = view(TRIAL_PENDING, 0, 0, 0, 0, 1);
    n = page_line_trial(&v, b, sizeof b);
    line_is(b, n, "Trial: testing the new module, 398 s left", "G25 pending: the seconds, low byte first");
    expect(v.keep_ok && v.back_ok, "G25 pending: both keys");
    v = view(TRIAL_ROLLBACK_OWED, 0, 0, 0, TRIAL_VERDICT_TIMER, 1);
    expect(v.reason == TRIAL_RES_RB_TIMER && v.keep_ok && v.back_ok, "G25 owed by the timer");
    v = view(TRIAL_ROLLBACK_OWED, 0, 0, 0, TRIAL_VERDICT_PAGE, 1);
    expect(v.reason == TRIAL_RES_RB_PAGE, "G25 owed by the page");
    v = view(TRIAL_ROLLBACK_OWED, 0, 0, 0, TRIAL_VERDICT_NONE, 1);
    expect(v.reason == TRIAL_RES_RB_BOOTS, "G25 owed with no verdict: too many starts");
    v = view(TRIAL_ROLLED_BACK, TRIAL_RES_RB_PAGE, 0, 16u, TRIAL_VERDICT_TIMER, 1);
    n = page_line_trial(&v, b, sizeof b);
    line_is(b, n, "The old module is back. Restart to finish.", "G25 rolled back, restart owed: says so");
    expect(v.open && !v.keep_ok && !v.back_ok, "G25 rolled back: neither key");
    v = view(TRIAL_ROLLED_BACK, TRIAL_RES_RB_PAGE, 0, 15u, TRIAL_VERDICT_TIMER, 0);
    n = page_line_trial(&v, b, sizeof b);
    line_is(b, n, "Trial: went back to the old module (page)", "G25 rolled back: the result, not the verdict; the other flag bits say nothing");
    v = view(TRIAL_STUCK, TRIAL_RES_RB_TIMER, TRIAL_STUCK_DUPLICATE, 0, 0, 0);
    n = page_line_trial(&v, b, sizeof b);
    line_is(b, n, "", "G25 a refused duplicate has no record: nothing is said");
    expect(!v.open && !v.keep_ok && !v.back_ok && v.state == TRIAL_NONE, "G25 a refused duplicate has no record: neither key, normal page");
    v = view(TRIAL_STUCK, 0, TRIAL_STUCK_RECORD_DAMAGED, 0, 0, 0);
    n = page_line_trial(&v, b, sizeof b);
    line_is(b, n, "Trial: stuck, record damaged", "G25 a damaged record stays visible without an open trial");
    v = view(TRIAL_STUCK, 0, TRIAL_STUCK_DUPLICATE, 0, 0, 1);
    n = page_line_trial(&v, b, sizeof b);
    line_is(b, n, "Trial: stuck, duplicate file", "G25 stuck: the stuck code, not the result");
    expect(v.open && v.keep_ok && v.back_ok, "G25 a duplicate found by a rollback has a record: both keys");
    v = view(TRIAL_ESCAPED, 0, 0, 2u, 0, 1);
    expect(v.keep_ok && v.back_ok && v.note == 0u, "G25 escaped: both keys");
    v.note = PAGE_NOTE_CARD;
    n = page_line_trial(&v, b, sizeof b);
    line_is(b, n, "That was not done.", "G25 the card note stands in for the state");
}

static size_t tline(unsigned state, unsigned reason, uint32_t secs, char *out, size_t cap)
{
    PageTrial v;
    memset(&v, 0, sizeof v);
    v.state = (uint8_t)state;
    v.reason = (uint8_t)reason;
    v.secs = (uint16_t)secs;
    return page_line_trial(&v, out, cap);
}

/* B4: the trial and auto lines. */
static void trial_and_auto_lines(void)
{
    char b[96];
    size_t n;
    n = tline(TRIAL_PENDING, 0, 142u, b, sizeof b);
    line_is(b, n, "Trial: testing the new module, 142 s left", "trial line: pending with seconds left");
    n = tline(TRIAL_PENDING, 0, TRIAL_SECS_NONE, b, sizeof b);
    line_is(b, n, "Trial: testing the new module", "trial line: pending without a timer");
    n = tline(TRIAL_ROLLED_BACK, TRIAL_RES_RB_TIMER, 0, b, sizeof b);
    line_is(b, n, "Trial: went back to the old module (timer)", "trial line: rolled back by the timer");
    n = tline(TRIAL_ROLLBACK_OWED, TRIAL_RES_RB_BOOTS, 0, b, sizeof b);
    line_is(b, n, "Trial: going back to the old module (boots)", "trial line: rollback owed after boots");
    n = tline(TRIAL_ROLLED_BACK, TRIAL_RES_RB_PAGE, 0, b, sizeof b);
    line_is(b, n, "Trial: went back to the old module (page)", "trial line: rolled back from the page");
    n = tline(TRIAL_STUCK, TRIAL_STUCK_NO_GOOD_COPY, 0, b, sizeof b);
    line_is(b, n, "Trial: stuck, no good copy", "trial line: stuck with its reason");
    n = tline(TRIAL_STUCK, TRIAL_STUCK_NONE, 0, b, sizeof b);
    line_is(b, n, "Trial: stuck", "trial line: stuck, no reason");
    n = tline(TRIAL_ESCAPED, 0, 0, b, sizeof b);
    line_is(b, n, "Trial: paused, L+Y was held at start", "trial line: escaped");
    n = tline(TRIAL_APPLIED, 0, 0, b, sizeof b);
    line_is(b, n, "Trial: new module in place, restart next", "trial line: applied");
    n = tline(TRIAL_NONE, 0, 0, b, sizeof b);
    line_is(b, n, "", "trial line: no trial is blank");
    expect(tline(TRIAL_PENDING, 0, 1u, b, 8u) == 0u, "trial line: a buffer too small gives nothing");
    n = tline(TRIAL_STUCK, 99u, 0, b, sizeof b);
    line_is(b, n, "Trial: stuck", "trial line: an unknown reason is not printed");
    n = page_line_trial_keys(1, 1, 0, b, sizeof b);
    line_is(b, n, "A: keep the new module", "trial keys: row 0");
    n = page_line_trial_keys(1, 1, 1, b, sizeof b);
    line_is(b, n, "X: go back to the old one   B: back", "trial keys: row 1 with go back");
    n = page_line_trial_keys(1, 0, 1, b, sizeof b);
    line_is(b, n, "B: back", "trial keys: row 1 without go back");
    n = page_line_trial_keys(0, 0, 0, b, sizeof b);
    line_is(b, n, "", "trial keys: row 0 without keep is blank");
    n = page_line_auto(0, 0, b, sizeof b);
    line_is(b, n, "Auto update:  off", "auto line: off");
    n = page_line_auto(1, 0, b, sizeof b);
    line_is(b, n, "Auto update:  on", "auto line: on");
    n = page_line_auto(0, 1, b, sizeof b);
    line_is(b, n, "A: turn it on   B or L: back", "auto line: keys when off");
    n = page_line_auto(1, 1, b, sizeof b);
    line_is(b, n, "A: turn it off   B or L: back", "auto line: keys when on");
}
#endif

int main(void)
{
    netctl_release_timer();
    netctl_reasons();
    page_words();
    page_lines();
    page_presets();
    page_folders();
    page_keys();
    page_update_lines();
    page_a_exhaustive();
#ifdef MCP_AUTO_UPDATE
    real_press_table();
    trial_and_auto_keys();
    page_a_physical_exhaustive();
    unset_inputs_refuse();
    page_preset_widening();
    trial_and_auto_lines();
    trial_views();
#endif
#ifdef MCP_RADIO
    page_radio();
#endif
    if (g_failed != 0) {
        printf("test_page: %d of %d checks FAILED\n", g_failed, g_checks);
        return 1;
    }
    printf("test_page: %d checks passed\n", g_checks);
    return 0;
}

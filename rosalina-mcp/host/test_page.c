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
    check_word(PG_INI_DAMAGED, 0, 0, 0, 0, "settings file damaged; A = reset");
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
    expect(key(PG_READY, 1, 1, 0, 0, 0x8u | 0x200u | 0x1000u) == PA_NONE, "unbound keys");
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
                    in.link = (PageLink)l;
                    in.enabled = en;
                    in.link_running = run;
                    in.update_ready = upd;
                    in.folder_view = 0;
                    in.radio_settle = 0;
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

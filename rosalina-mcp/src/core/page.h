/* SPDX-License-Identifier: GPL-3.0-or-later
 * The MCP page of PLAN 8.1 as pure functions: the fixed status words, every text line, the preset cycle, the folder list, and
 * the decision of what a key press means. No draw call, no clock and no OS call: src/glue/mcp_page.c feeds the numbers in and
 * prints the lines. Every line function writes a NUL-terminated string of at most PAGE_COLS characters, padded with spaces to
 * PAGE_COLS so a shorter text overwrites the one before (the page redraws twice a second), and returns the length without the
 * padding; it returns 0 and writes an empty string when cap is under PAGE_COLS + 1. Pure C, no heap.
 */
#ifndef MCP_PAGE_H
#define MCP_PAGE_H

#include <stddef.h>
#include <stdint.h>

#include "ini.h"
#include "lists.h"
#include "radio.h"
#ifdef MCP_AUTO_UPDATE
#include "trial.h"
#endif

#define PAGE_COLS 50u /* the 6x10 font on the 320 px bottom screen: about 50 columns (PLAN 8.1) */

/* ---- the status words (PLAN 8.1) ---- */
typedef enum {
    PG_OFF = 0,
    PG_STARTING,
    PG_SETTLING,       /* finishing an interrupted write */
    PG_WAIT_WIFI,
    PG_LISTEN_FAILED,  /* code = step << 16 | the call's result */
    PG_READY,
    PG_LOW_MEMORY,
    PG_START_FAILED,   /* "paused after a failed start", code = the call's result */
    PG_INI_DAMAGED,
    PG_INERT,          /* the self-check failed: "does not match this Luma" */
    PG_SKIPPED,
    PG_PAUSED,         /* the boot marker was there */
    PG_RELEASED,       /* NET_RELEASE: "released for N min" */
    PG_RADIO_OFF,      /* WO-1: RADIO_OFF, NCR_RADIO set: wireless is off by MCP, or just on again and the link not back yet */
    PG_RADIO_RETRY,    /* WO-1: the on call keeps failing */
    PG_LINK_KINDS
} PageLink;

typedef struct {
    PageLink link;
    uint32_t code;
    uint32_t minutes;  /* PG_RELEASED: minutes left, rounded up */
    uint32_t clients;  /* PG_READY */
    int paired;        /* PG_READY */
    uint32_t radio_s;      /* PG_RADIO_OFF: seconds left of the off */
    uint8_t radio_settle;  /* PG_RADIO_OFF: ASSOC or SETTLE, the radio is on and the link waits for the menu to close */
    uint8_t radio_boot;    /* PG_RADIO_OFF / _RETRY: a boot found the radio note, for that boot until the link is ready */
} PageLinkIn;

/* WO-1 (WIRELESS-OFF.md 26.6): the radio text, wrapped to PAGE_COLS. Row 0 up to PAGE_RADIO_ROWS - 1; a row past the text is blank
 * (returns 0). The time left is written as N seconds under 2 min, minutes under 2 h, hours under 2 days, else days, rounded up. */
#define PAGE_RADIO_ROWS 6
#ifdef MCP_RADIO
size_t page_line_radio(const PageLinkIn *in, int row, char *out, size_t cap);
#endif

size_t page_line_link(const PageLinkIn *in, char *out, size_t cap);
size_t page_line_mode(int enabled, char *out, size_t cap);
/* ip is in network order as socGethostid() returns it (first octet in the lowest byte), 0 = no address. */
size_t page_line_wifi(PageLink link, uint32_t ip, char *out, size_t cap);
size_t page_line_ports(uint32_t link_port, char *out, size_t cap);
/* PLAN 4.4, the link ended by itself on low memory: row 0 says the link stopped and which service is still on for the Mac,
 * row 1 how to go on or stop them. Only a state of 2 (STATUS bytes 110, 111: on by the link) counts; otherwise both rows are blank. */
size_t page_line_lost(unsigned input_state, unsigned debugger_state, int row, char *out, size_t cap);
size_t page_line_onoff(const char *label, int on, char *out, size_t cap); /* "Input:      off" */
/* low: a job was refused for memory ("low" in place of the number). */
size_t page_line_memory(uint64_t free_bytes, uint32_t floor_bytes, int low, char *out, size_t cap);
size_t page_line_allowed(const McpIni *ini, char *out, size_t cap);
size_t page_line_ai_writes(const GrantList *g, char *out, size_t cap);
/* The pairing block, row 0 to 2 (PLAN 8.1, 8.3). Paired: row 0 "Paired. Nothing to type.", the others empty. Not paired: the
 * command line carries the code when have_code, else "(a code appears in a moment)". code is 8 characters, not terminated. */
size_t page_line_pair(int paired, int row, uint32_t ip, const char *code, int have_code, char *out, size_t cap);
/* The key legend, row 0 to 2. a_mode: PAGE_A_ON / PAGE_A_OFF / PAGE_A_START / PAGE_A_RESET. */
#define PAGE_A_ON 0
#define PAGE_A_OFF 1
#define PAGE_A_START 2
#define PAGE_A_RESET 3
#define PAGE_A_RADIO 4      /* PG_RADIO_OFF / PG_RADIO_RETRY: A turns the radio on now */
#define PAGE_A_RADIO_WAIT 5 /* PG_RADIO_OFF while ASSOC / SETTLE: A does nothing */
#define PAGE_A_UPDATE 6 /* a staged update is waiting: A uses it (page_key: PA_UPDATE_USE) */
#ifdef MCP_AUTO_UPDATE
#define PAGE_A_TRIAL 7 /* a trial record exists: A keeps the new module (page_key: PA_TRIAL_KEEP); before the update and damaged modes */
#endif
size_t page_line_keys(int a_mode, int row, char *out, size_t cap);
/* M6d: the rows 0 to 2 that replace the key legend while an update is staged ("Update ready: mcp-N, sha 1a2b3c4d" and the keys). */
size_t page_line_update(uint32_t build, const uint8_t sha4[4], int row, char *out, size_t cap);

#ifdef MCP_AUTO_UPDATE
/* AU1b: the trial and auto-update lines. Same rules as the other line functions (padded to PAGE_COLS, 0 when cap is too small).
 * page_line_trial: one line for the trial: the note if there is one, else the state. secs is the seconds left of the timer (TRIAL_SECS_NONE =
 * no timer); reason is a TRIAL_RES_* code for ROLLBACK_OWED and ROLLED_BACK and a TRIAL_STUCK_* code for STUCK, else ignored.
 * page_line_trial_keys: row 0 and 1 of the keys while a trial record exists; A is named only when keep_ok, X only when back_ok.
 * page_line_auto: row 0 "Auto update:  on|off", row 1 the key for the other value and the way out. */
#define PAGE_NOTE_RESTART 1u /* the old module's file is back, the restart did not happen */
#define PAGE_NOTE_CARD 2u    /* the last keep or go back was not done; never shown over a stuck trial */
typedef struct {
    uint8_t open;    /* a record exists: trial mode */
    uint8_t state;   /* TrialState */
    uint8_t reason;
    uint8_t keep_ok; /* A may keep */
    uint8_t back_ok; /* X may go back */
    uint8_t note;    /* PAGE_NOTE_*, 0 = none */
    uint16_t secs;
} PageTrial;
/* AU3c: what the page shows of a trial, from the 18 STATUS bytes, the record's verdict (a TrialVerdict) and whether a record exists.
 * back_ok says only that the state allows it; the caller clears it when no good copy of the old build is on the card. */
void page_trial_view(const uint8_t st[TRIAL_STATUS_LEN], unsigned verdict, int open, PageTrial *o);
size_t page_line_trial(const PageTrial *t, char *out, size_t cap);
size_t page_line_trial_keys(int keep_ok, int back_ok, int row, char *out, size_t cap);
size_t page_line_auto(int on, int row, char *out, size_t cap);
#endif

/* ---- presets (SELECT) ---- */
#define PAGE_PRESETS 4u
/* 0 files, install, delete own (default) / 1 files, install, delete any / 2 files, install / 3 read only; -1 = none of them. */
int page_preset_of(const McpIni *ini);
/* The preset after the one the ini has now (a custom ini goes to preset 0); sets allow_write, allow_install, allow_delete. */
void page_preset_next(McpIni *ini);
const char *page_preset_name(unsigned preset);
#ifdef MCP_AUTO_UPDATE
/* 1 when page_preset_next would give the ini more than it has now (a permission that is off turns on, or delete goes off < own < any
 * upward); NULL counts as widening. The page asks for a real press only then. */
int page_preset_widens(const McpIni *ini);
#endif

/* ---- the folder list (R) ---- */
/* Lines of the list: the two defaults, then each granted folder. Returns the line count (2 + grants). */
uint32_t page_folder_count(const GrantList *g);
/* The text of line i (not padded; the path is cut to PAGE_COLS - 1 characters). Returns its length, 0 when i is out of range. */
size_t page_folder_line(const GrantList *g, uint32_t i, char *out, size_t cap);

/* ---- what a key press means ---- */
#define PAGE_K_A 0x001u
#define PAGE_K_B 0x002u
#define PAGE_K_SELECT 0x004u
#define PAGE_K_R 0x100u
#ifdef MCP_AUTO_UPDATE
#define PAGE_K_L 0x200u
#endif
#define PAGE_K_X 0x400u
#define PAGE_K_Y 0x800u

typedef enum {
    PA_NONE = 0,
    PA_ENABLE,         /* A: enabled = 1, saved, the link starts now; the page closes (after the keys are up) */
    PA_DISABLE,        /* A: enabled = 0, saved, the link stops (PLAN 4.4); the page closes */
    PA_START,          /* A: enabled stays 1 and the link is not running (skipped, paused, failed, low memory): start it */
    PA_RESET,          /* A on a damaged settings file: write the shipped defaults, clear the grant list */
    PA_PRESET,         /* SELECT: next preset, saved */
    PA_FORGET,         /* Y: delete key.bin */
    PA_NEWCODE,        /* X: a new pairing code */
    PA_FOLDERS,        /* R: open the folder list */
    PA_BACK,           /* B: leave the page (in the folder list: back to the page) */
    PA_UPDATE_USE,     /* A while an update is ready (PLAN 6.4) */
    PA_UPDATE_DISCARD, /* X while an update is ready */
    PA_RADIO_ON        /* A in PG_RADIO_OFF / PG_RADIO_RETRY: turn the radio on now (the glue sets the plat request bit) */
#ifdef MCP_AUTO_UPDATE
    ,
    PA_AUTO,           /* L: open the auto-update view; B or L in it: close it */
    PA_AUTO_SET,       /* A in the auto view: flip auto_update (turning it on needs a real press) */
    PA_TRIAL_KEEP,     /* A while a trial record exists: keep the new module */
    PA_TRIAL_BACK,     /* X in trial mode, only when trial_back_ok: go back to the old module */
    PA_NOT_PHYSICAL    /* the key needs a real press and did not get one: draw "Press it on the console itself", do nothing */
#endif
} PageAct;

typedef struct {
    PageLink link;
    int enabled;       /* McpIni.enabled */
    int link_running;  /* the link is up or on its way (ready, waiting for Wi-Fi, listen failed, starting, settling, released) */
    int update_ready;
    int folder_view;
    uint8_t radio_settle; /* PG_RADIO_OFF in ASSOC or SETTLE: A does nothing */
#ifdef MCP_AUTO_UPDATE
    uint8_t phys;          /* the key was pressed on the console itself: 0 no (the default, so a caller that forgets it is refused), 1 yes, 2 the register cannot be read */
    uint8_t input_free;    /* 1 = the link has no input armed (so with phys 2 a real hand is the only source left); 0 = armed, or not set: with phys 2 the press is refused */
    uint8_t trial;         /* a trial record exists: trial mode */
    uint8_t trial_keep_ok; /* A may keep; 0 = not now, or not set: A does nothing */
    uint8_t trial_back_ok; /* a good copy of the record's old build is on the card: X may go back */
    uint8_t auto_view;     /* the auto-update view is open */
    uint8_t auto_on;       /* McpIni.auto_update now */
    uint8_t preset_no_widen; /* 1 = !page_preset_widens(ini) now (this preset only narrows); 0 = it widens, or not set: it needs a real press */
#endif
} PageKeyIn;

/* One key press (one bit; if several are set, A wins, then X, Y, SELECT, R, B). Inert: only B. Folder list: only B and R,
 * both leave it. An update ready: A and X answer it and nothing else but B. A damaged settings file: A resets and nothing
 * else but B acts (a preset on a damaged file would widen it). */
PageAct page_key(const PageKeyIn *in, uint32_t pressed);
/* With MCP_AUTO_UPDATE: page_key first finds the act, then, for an act that needs a real press (PA_UPDATE_USE, PA_TRIAL_KEEP,
 * PA_TRIAL_BACK, PA_NEWCODE, PA_ENABLE, PA_RESET, PA_PRESET unless preset_no_widen, PA_AUTO_SET when it turns auto on), returns PA_NOT_PHYSICAL
 * unless phys is 1 (or 2 with input_free 1). It looks only at the final act, so nothing falls through to another one. In trial mode
 * (in->trial, after the radio states): A keep (trial_keep_ok), X go back (trial_back_ok), B back, nothing else. L opens the auto view where SELECT
 * works (not inert, in the folder list, damaged, update or trial mode); in it A = PA_AUTO_SET, B or L = PA_AUTO, nothing else. */
/* The one rule for A and its legend (B1): RESET on a damaged file, else OFF while the link runs (checked before enabled, so A never
 * starts over a live link), else START when enabled, else ON. page_key maps it: RESET, DISABLE, START, ENABLE. An update ready
 * takes A first in page_key. */
int page_a_mode(const PageKeyIn *in);

#endif

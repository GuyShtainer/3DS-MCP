/* SPDX-License-Identifier: GPL-3.0-or-later
 * Touch navigation of the Rosalina list menus (ROSALINA-TOUCH-PLAN rev 1, section 3). Pure C, no heap, no libctru.
 * The glue feeds one sample per HID scan: the held level, the point, a tick time and the visible selected row.
 * Rules: a touch acts on lift, never on press; the lift uses the last pressed point; the zone a press starts in
 * fixes its kind; nothing but LIFT is reported while no rows are registered.
 */
#ifndef MCP_TOUCHNAV_H
#define MCP_TOUCHNAV_H

#include <stdint.h>

/* Two-tap (first tap selects, a tap on the selected row opens) when 1; one-tap (a tap opens) when 0. Plan Q1. */
#ifndef TOUCHNAV_TWO_TAP
#define TOUCHNAV_TWO_TAP 1
#endif

/* Time unit of `now`: svcGetSystemTick() >> 15, 8182 units per second (about 122 us). Differences are unsigned. */
#define TOUCHNAV_UNITS_PER_SEC 8182u
#define TOUCHNAV_LIFT_MIN_SAMPLES 3u
#define TOUCHNAV_LIFT_MIN_SPAN 246u /* 30 ms */
#define TOUCHNAV_STUCK_SPAN 40910u /* 5 s: a longer press is ignored until it is released */

/* Layout of menuDraw: item k at y 30 + 11k; band y-1 .. y+9, so the bands touch with no gap. Title zone y 0-23. */
#define TOUCHNAV_ROW_Y0 30
#define TOUCHNAV_ROW_STEP 11
#define TOUCHNAV_TITLE_MAX_Y 23
#define TOUCHNAV_MAX_ROWS 25

typedef enum {
    TN_NONE = 0,
    TN_HIGHLIGHT, /* row = visible row to show the cursor on (cursor-only redraw) */
    TN_SELECT, /* row becomes the selection */
    TN_ACTIVATE, /* row becomes the selection and A acts on it */
    TN_BACK, /* same as B */
    TN_CANCEL, /* the press came to nothing; the cursor returns to the selected row */
    TN_LIFT /* rows not registered: one debounced lift of a stroke (the page's "any key") */
} TouchnavKind;

typedef struct {
    TouchnavKind kind;
    int row; /* visible row (0-based) for HIGHLIGHT, SELECT, ACTIVATE; -1 otherwise */
} TouchnavEvent;

typedef struct {
    int nrows; /* visible rows registered by the last draw */
    int rows_reg; /* last rows_registered seen */
    int guard; /* fresh-press rule: ignore touch until a lift has been seen */
    int in_stroke;
    int ignored; /* this stroke acts on nothing (guard or stuck) */
    int zone; /* 0 dead, 1 row, 2 title: where the stroke started */
    int pre_sel; /* selected row when the stroke began */
    int shown; /* row the cursor is previewed on */
    int last_x, last_y; /* last pressed point */
    int rel_n; /* consecutive released samples */
    uint32_t rel_t0; /* time of the first of them */
    uint32_t press_t0;
} TouchnavState;

void touchnav_init(TouchnavState *st);

/* A draw registered `nrows` visible rows (menuShow start, every return from a METHOD page, a submenu change).
 * Arms the fresh-press rule; a stroke in progress is ignored. */
void touchnav_set_rows(TouchnavState *st, int nrows);

/* Visible row under y, or -1 (title zone, dead zone, below the last row). */
int touchnav_row_at(const TouchnavState *st, int y);

/* One sample. held: the touch level (KEY_TOUCH held). (x,y): the point; a released sample reads (0,0) and a held
 * sample at (0,0) is a dropout. sel_row: the selected visible row, or -1. */
TouchnavEvent touchnav_feed(TouchnavState *st, int held, int x, int y, uint32_t now, int sel_row, int rows_registered);

#endif

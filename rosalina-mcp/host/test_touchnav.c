/* SPDX-License-Identifier: GPL-3.0-or-later
 * Touch navigation core (ROSALINA-TOUCH-PLAN rev 1, host rows H1-H4, H6, H7). Time is in milliseconds here and
 * converted to the core's tick units. Built twice: two-tap (default) and with -DTOUCHNAV_TWO_TAP=0 (one-tap).
 */
#include <stdio.h>
#include <string.h>

#include "../src/core/touchnav.h"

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

/* row k centre y, as menuDraw puts it */
#define RY(k) (30 + 11 * (k))

typedef struct {
    TouchnavState st;
    uint32_t t_ms;
    int sel;
    int reg;
    TouchnavEvent log[64];
    int n;
} Rig;

static void rig_init(Rig *r, int sel, int reg)
{
    memset(r, 0, sizeof *r);
    touchnav_init(&r->st);
    touchnav_set_rows(&r->st, 16);
    r->sel = sel;
    r->reg = reg;
    r->t_ms = 1000;
}

static uint32_t units(uint32_t ms)
{
    return ms * TOUCHNAV_UNITS_PER_SEC / 1000u;
}

/* one sample, then advance dt ms */
static TouchnavEvent feed(Rig *r, int held, int x, int y, uint32_t dt)
{
    TouchnavEvent e = touchnav_feed(&r->st, held, x, y, units(r->t_ms), r->sel, r->reg);
    if (e.kind != TN_NONE && r->n < 64) {
        r->log[r->n++] = e;
    }
    r->t_ms += dt;
    return e;
}

/* hold at (x,y) for ms, one sample per 8 ms */
static void hold(Rig *r, int x, int y, uint32_t ms)
{
    uint32_t t;
    for (t = 0; t < ms; t += 8) {
        feed(r, 1, x, y, 8);
    }
}

/* the released samples HID gives: held 0, (0,0), every 8 ms for ms */
static void release(Rig *r, uint32_t ms)
{
    uint32_t t;
    for (t = 0; t < ms; t += 8) {
        feed(r, 0, 0, 0, 8);
    }
}

static void tap(Rig *r, int y)
{
    hold(r, 100, y, 100);
    release(r, 80);
}

static int last_is(const Rig *r, TouchnavKind k, int row)
{
    return r->n > 0 && r->log[r->n - 1].kind == k && r->log[r->n - 1].row == row;
}

static int count_kind(const Rig *r, TouchnavKind k)
{
    int i, c = 0;
    for (i = 0; i < r->n; i++) {
        c += r->log[i].kind == k;
    }
    return c;
}

/* a fresh rig with the fresh-press guard already cleared by one released sample */
static void ready(Rig *r, int sel, int reg)
{
    rig_init(r, sel, reg);
    release(r, 24);
    r->n = 0;
}

static void h1(void)
{
    Rig r;
    int i;
    ready(&r, 3, 1);
    tap(&r, RY(3));
    expect(r.n == 1 && last_is(&r, TN_ACTIVATE, 3), "H1 tap on the selected row 3 activates");

    ready(&r, 1, 1);
    tap(&r, RY(3));
#if TOUCHNAV_TWO_TAP
    expect(last_is(&r, TN_SELECT, 3) && count_kind(&r, TN_ACTIVATE) == 0, "H1 two-tap: tap on row 3 with sel 1 selects it");
#else
    expect(last_is(&r, TN_ACTIVATE, 3), "H1 one-tap: tap on row 3 with sel 1 activates it");
#endif

    /* press row 3, slide to 5, lift; the selection is 5 (a drag that already selected it) */
    ready(&r, 5, 1);
    hold(&r, 100, RY(3), 40);
    hold(&r, 100, RY(4), 40);
    hold(&r, 100, RY(5), 40);
    release(&r, 80);
    expect(r.n == 4 && r.log[0].kind == TN_HIGHLIGHT && r.log[0].row == 3 && r.log[1].kind == TN_HIGHLIGHT &&
               r.log[1].row == 4 && r.log[2].kind == TN_HIGHLIGHT && r.log[2].row == 5 && last_is(&r, TN_ACTIVATE, 5),
           "H1 drag 3,4,5: HIGHLIGHT 3,4,5 each once, then ACTIVATE(5)");
    for (i = 0; i < r.n; i++) {
        expect(r.log[i].kind != TN_BACK, "H1 drag never BACK");
    }

    /* the same drag with sel 1: the lift row 5 is not selected */
    ready(&r, 1, 1);
    hold(&r, 100, RY(3), 40);
    hold(&r, 100, RY(5), 40);
    release(&r, 80);
#if TOUCHNAV_TWO_TAP
    expect(last_is(&r, TN_SELECT, 5), "H1 two-tap: drag to unselected row 5 selects it");
#else
    expect(last_is(&r, TN_ACTIVATE, 5), "H1 one-tap: drag to row 5 activates it");
#endif
    /* a slow tap, with the stylus held for a second, is still one event */
    ready(&r, 3, 1);
    hold(&r, 100, RY(3), 1000);
    release(&r, 80);
    expect(count_kind(&r, TN_ACTIVATE) == 1, "H1 a long hold gives one ACTIVATE");
}

static void h2(void)
{
    Rig r;
    ready(&r, 4, 1);
    hold(&r, 100, RY(2), 60);
    hold(&r, 100, 215, 60);
    release(&r, 80);
    expect(last_is(&r, TN_CANCEL, -1) && count_kind(&r, TN_ACTIVATE) + count_kind(&r, TN_SELECT) == 0,
           "H2 row 2 slid to y 215 = CANCEL");
    /* the cursor was sent back to the selected row on the way out */
    expect(r.log[r.n - 2].kind == TN_HIGHLIGHT && r.log[r.n - 2].row == 4, "H2 off the list the cursor returns to sel 4");

    ready(&r, 4, 1);
    tap(&r, 10);
    expect(r.n == 1 && last_is(&r, TN_BACK, -1), "H2 title tap = BACK");

    ready(&r, 4, 1);
    hold(&r, 100, RY(0), 60);
    hold(&r, 100, 10, 60);
    release(&r, 80);
    expect(last_is(&r, TN_CANCEL, -1) && count_kind(&r, TN_BACK) == 0, "H2 row 0 slid into the title = CANCEL");

    ready(&r, 4, 1);
    hold(&r, 100, 10, 60);
    hold(&r, 100, RY(2), 60);
    release(&r, 80);
    expect(r.n == 1 && last_is(&r, TN_CANCEL, -1), "H2 title press slid to row 2 = CANCEL, no highlight");

    /* a dead-zone press (footer) slid onto a row does nothing */
    ready(&r, 4, 1);
    hold(&r, 100, 225, 60);
    hold(&r, 100, RY(2), 60);
    release(&r, 80);
    expect(r.n == 0, "H2 dead-zone press gives no event");

    /* title band edge: 23 is title, 24 is dead */
    ready(&r, 4, 1);
    tap(&r, 23);
    expect(last_is(&r, TN_BACK, -1), "H2 y 23 is the title");
    ready(&r, 4, 1);
    tap(&r, 24);
    expect(r.n == 0, "H2 y 24 is dead");
}

static void h3(void)
{
    Rig r;
    /* held from the first sample */
    rig_init(&r, 3, 1);
    hold(&r, 100, RY(3), 200);
    release(&r, 80);
    expect(r.n == 0, "H3 held from the first sample: nothing");
    tap(&r, RY(3));
    expect(r.n == 1 && last_is(&r, TN_ACTIVATE, 3), "H3 then a normal tap works");

    /* a release between strokes clears the guard too */
    rig_init(&r, 3, 1);
    release(&r, 8);
    tap(&r, RY(3));
    expect(last_is(&r, TN_ACTIVATE, 3), "H3 one released sample is enough to clear the guard");

    /* rows registered while the stylus is already down */
    ready(&r, 3, 0);
    r.reg = 0;
    hold(&r, 100, RY(3), 60);
    r.reg = 1;
    hold(&r, 100, RY(3), 60);
    release(&r, 80);
    expect(count_kind(&r, TN_ACTIVATE) == 0, "H3 a press already down when rows register is ignored");

    /* a new submenu: set_rows arms the guard again */
    ready(&r, 3, 1);
    touchnav_set_rows(&r.st, 5);
    hold(&r, 100, RY(3), 60);
    release(&r, 80);
    expect(r.n == 0, "H3 set_rows with the stylus down: ignored");
    tap(&r, RY(3));
    expect(last_is(&r, TN_ACTIVATE, 3), "H3 after the lift the rows work");

    /* stuck press: exactly 5 s is fine, 5,001 ms is ignored */
    ready(&r, 3, 1);
    hold(&r, 100, RY(3), 4900);
    release(&r, 80);
    expect(count_kind(&r, TN_ACTIVATE) == 1, "H3 a 4.9 s press still acts");
    ready(&r, 3, 1);
    hold(&r, 100, RY(3), 5100);
    expect(count_kind(&r, TN_ACTIVATE) == 0, "H3 no act while held");
    release(&r, 80);
    expect(count_kind(&r, TN_ACTIVATE) == 0 && count_kind(&r, TN_SELECT) == 0, "H3 a press held over 5 s is ignored on lift");
    tap(&r, RY(3));
    expect(last_is(&r, TN_ACTIVATE, 3), "H3 and the next tap works");
    /* the 5 s limit is exact: 5000 ms still acts, 5001 ms not (sampled every ms) */
    ready(&r, 3, 1);
    {
        uint32_t t;
        for (t = 0; t <= 5000; t++) {
            feed(&r, 1, 100, RY(3), 1);
        }
        release(&r, 80);
        expect(count_kind(&r, TN_ACTIVATE) == 1, "H3 5000 ms acts");
    }
    ready(&r, 3, 1);
    {
        uint32_t t;
        for (t = 0; t <= 5001; t++) {
            feed(&r, 1, 100, RY(3), 1);
        }
        release(&r, 80);
        expect(count_kind(&r, TN_ACTIVATE) == 0, "H3 5001 ms ignored");
    }
}

static void h4(void)
{
    TouchnavState st;
    touchnav_init(&st);
    touchnav_set_rows(&st, 16);
    expect(touchnav_row_at(&st, 28) == -1, "H4 y 28 is above row 0");
    expect(touchnav_row_at(&st, 29) == 0, "H4 y 29 is row 0");
    expect(touchnav_row_at(&st, 39) == 0, "H4 y 39 is row 0");
    expect(touchnav_row_at(&st, 40) == 1, "H4 y 40 is row 1");
    expect(touchnav_row_at(&st, 193) == 14, "H4 y 193 is row 14");
    expect(touchnav_row_at(&st, 195) == 15, "H4 the last row (y 195) is row 15");
    expect(touchnav_row_at(&st, 204) == 15, "H4 y 204 is still row 15");
    expect(touchnav_row_at(&st, 205) == -1, "H4 y 205 is below the list");
    expect(touchnav_row_at(&st, 220) == -1, "H4 the footer is dead");
    expect(touchnav_row_at(&st, 10) == -1, "H4 the title is not a row");
    touchnav_set_rows(&st, 3);
    expect(touchnav_row_at(&st, RY(3)) == -1 && touchnav_row_at(&st, RY(2)) == 2, "H4 only registered rows count");
    touchnav_set_rows(&st, 99);
    expect(st.nrows == TOUCHNAV_MAX_ROWS, "H4 the row count is capped");

    /* hidden rows: the glue's rowItem maps visible row -> item, the core only knows visible rows */
    {
        uint8_t rowItem[25];
        int item, k = 0;
        for (item = 0; item < 8; item++) {
            if (item != 4) {
                rowItem[k++] = (uint8_t)item;
            }
        }
        touchnav_set_rows(&st, k);
        expect(k == 7 && rowItem[3] == 3 && rowItem[4] == 5, "H4 rowItem skips the hidden item 4");
        expect(touchnav_row_at(&st, RY(4)) == 4 && rowItem[touchnav_row_at(&st, RY(4))] == 5,
               "H4 a tap on visible row 4 maps to item 5");
        expect(touchnav_row_at(&st, RY(7)) == -1, "H4 no row past the visible count");
    }
}

static void h6(void)
{
    Rig r;
    int i;
    /* a tap as HID reports it: pressed 100 ms, then (0,0) held 0 every 1 ms */
    ready(&r, 3, 1);
    for (i = 0; i < 100; i++) {
        feed(&r, 1, 100, RY(3), 1);
    }
    for (i = 0; i < 50; i++) {
        feed(&r, 0, 0, 0, 1);
    }
    expect(r.n == 1 && last_is(&r, TN_ACTIVATE, 3) && count_kind(&r, TN_BACK) == 0, "H6 lift at (0,0) uses the last pressed point");
    ready(&r, 1, 1);
    for (i = 0; i < 100; i++) {
        feed(&r, 1, 100, RY(3), 1);
    }
    for (i = 0; i < 50; i++) {
        feed(&r, 0, 0, 0, 1);
    }
#if TOUCHNAV_TWO_TAP
    expect(last_is(&r, TN_SELECT, 3) && count_kind(&r, TN_ACTIVATE) == 0 && count_kind(&r, TN_BACK) == 0, "H6 the same with sel 1: SELECT(3)");
#else
    expect(last_is(&r, TN_ACTIVATE, 3) && count_kind(&r, TN_BACK) == 0, "H6 the same with sel 1, one-tap: ACTIVATE(3)");
#endif

    /* a drag 2 -> 5 with a released dropout at row 3 and a held (0,0) sample */
    ready(&r, 5, 1);
    hold(&r, 100, RY(2), 40);
    hold(&r, 100, RY(3), 24);
    feed(&r, 0, 0, 0, 8); /* one released sample mid-drag */
    hold(&r, 100, RY(3), 8);
    feed(&r, 1, 0, 0, 8); /* held at (0,0) */
    hold(&r, 100, RY(4), 40);
    hold(&r, 100, RY(5), 40);
    for (i = 0; i < 6; i++) {
        feed(&r, 0, 0, 0, 8);
    }
    expect(count_kind(&r, TN_BACK) == 0 && count_kind(&r, TN_CANCEL) == 0, "H6 no BACK or CANCEL at a dropout");
    expect(count_kind(&r, TN_ACTIVATE) + count_kind(&r, TN_SELECT) == 1 && last_is(&r, TN_ACTIVATE, 5), "H6 one lift, at row 5");

    /* two released samples over 40 ms, then a press: no lift, one stroke */
    ready(&r, 3, 1);
    hold(&r, 100, RY(3), 40);
    feed(&r, 0, 0, 0, 40);
    feed(&r, 0, 0, 0, 8);
    expect(r.n == 0, "H6 two released samples over 40 ms are no lift");
    hold(&r, 100, RY(3), 40);
    release(&r, 80);
    expect(count_kind(&r, TN_ACTIVATE) == 1, "H6 the press after them was the same stroke");

    /* three released samples inside 24 ms are no lift (time limit alone) */
    ready(&r, 3, 1);
    hold(&r, 100, RY(3), 40);
    feed(&r, 0, 0, 0, 8);
    feed(&r, 0, 0, 0, 8);
    feed(&r, 0, 0, 0, 8);
    expect(r.n == 0, "H6 three released samples over 16 ms are no lift");
    feed(&r, 0, 0, 0, 8);
    feed(&r, 0, 0, 0, 8);
    expect(r.n == 1, "H6 the lift comes once 30 ms have passed");

    /* tick wrap: the time units are unsigned differences */
    rig_init(&r, 3, 1);
    {
        uint32_t t0 = 0xFFFFFF00u;
        TouchnavEvent e = {TN_NONE, -1};
        int k;
        touchnav_feed(&r.st, 0, 0, 0, t0, 3, 1);
        for (k = 0; k < 10; k++) {
            touchnav_feed(&r.st, 1, 100, RY(3), t0 + (uint32_t)k * 20u, 3, 1);
        }
        for (k = 0; k < 20; k++) {
            TouchnavEvent x = touchnav_feed(&r.st, 0, 0, 0, t0 + 200u + (uint32_t)k * 20u, 3, 1);
            if (x.kind != TN_NONE) {
                e = x;
            }
        }
        expect(e.kind == TN_ACTIVATE && e.row == 3, "H6 a lift across the 32-bit tick wrap");
    }
}

static void h7(void)
{
    Rig r;
    /* the inputs of H1-H3 with no rows registered */
    ready(&r, 3, 0);
    tap(&r, RY(3));
    expect(r.n == 1 && last_is(&r, TN_LIFT, -1), "H7 tap on a row: one LIFT");

    ready(&r, 1, 0);
    hold(&r, 100, RY(3), 40);
    hold(&r, 100, RY(5), 40);
    release(&r, 80);
    expect(r.n == 1 && last_is(&r, TN_LIFT, -1), "H7 drag: no highlight, one LIFT");

    ready(&r, 4, 0);
    hold(&r, 100, RY(2), 60);
    hold(&r, 100, 215, 60);
    release(&r, 80);
    expect(r.n == 1 && last_is(&r, TN_LIFT, -1), "H7 slid to the footer: one LIFT");

    ready(&r, 4, 0);
    tap(&r, 10);
    expect(r.n == 1 && last_is(&r, TN_LIFT, -1), "H7 title tap: LIFT, never BACK");

    ready(&r, 4, 0);
    hold(&r, 100, 10, 60);
    hold(&r, 100, RY(2), 60);
    release(&r, 80);
    expect(r.n == 1 && last_is(&r, TN_LIFT, -1), "H7 title slid to a row: LIFT");

    /* held from the first sample: with no rows the page still gets its LIFT (no guard on pages) */
    rig_init(&r, 3, 0);
    hold(&r, 100, RY(3), 200);
    release(&r, 80);
    expect(r.n == 1 && last_is(&r, TN_LIFT, -1), "H7 a stroke already down: LIFT once on its lift");
    /* never on press, never during a drag */
    ready(&r, 3, 0);
    hold(&r, 100, RY(3), 500);
    expect(r.n == 0, "H7 no event while held");
    /* a held stroke over 5 s: no LIFT */
    {
        uint32_t t;
        for (t = 0; t <= 5001; t++) {
            feed(&r, 1, 100, RY(3), 1);
        }
        release(&r, 80);
        expect(r.n == 0, "H7 a stuck press gives no LIFT");
    }
}

/* extra cases found by the mutation run (H5): the limits pinned to the plan's numbers (30 ms = 246 units, 5 s = 40910 units
 * at 8182 units a second) and the guard's corners */
static uint32_t g_u;
static TouchnavEvent fu(TouchnavState *st, int held, int x, int y, uint32_t du, int sel, int reg)
{
    g_u += du;
    return touchnav_feed(st, held, x, y, g_u, sel, reg);
}

static void h5extra(void)
{
    TouchnavState st;
    TouchnavEvent e;
    /* exactly 3 released samples spanning exactly the limit: lift; one unit less: none */
    touchnav_init(&st);
    touchnav_set_rows(&st, 16);
    g_u = 5000;
    fu(&st, 0, 0, 0, 0, 3, 1);
    fu(&st, 1, 100, RY(3), 10, 3, 1);
    fu(&st, 0, 0, 0, 10, 3, 1);
    e = fu(&st, 0, 0, 0, 123, 3, 1);
    expect(e.kind == TN_NONE, "H5 two released samples: no lift");
    e = fu(&st, 0, 0, 0, 246 - 123, 3, 1);
    expect(e.kind == TN_ACTIVATE, "H5 three released samples spanning exactly the limit: lift");
    touchnav_init(&st);
    touchnav_set_rows(&st, 16);
    g_u = 5000;
    fu(&st, 0, 0, 0, 0, 3, 1);
    fu(&st, 1, 100, RY(3), 10, 3, 1);
    fu(&st, 0, 0, 0, 10, 3, 1);
    fu(&st, 0, 0, 0, 123, 3, 1);
    e = fu(&st, 0, 0, 0, 246 - 123 - 1, 3, 1);
    expect(e.kind == TN_NONE, "H5 three released samples one unit short of the limit: no lift");
    e = fu(&st, 0, 0, 0, 1, 3, 1);
    expect(e.kind == TN_ACTIVATE, "H5 a fourth released sample past the limit: lift");

    /* stuck limit to the unit */
    touchnav_init(&st);
    touchnav_set_rows(&st, 16);
    g_u = 5000;
    fu(&st, 0, 0, 0, 0, 3, 1);
    fu(&st, 1, 100, RY(3), 10, 3, 1);
    fu(&st, 1, 100, RY(3), 40910, 3, 1);
    fu(&st, 0, 0, 0, 10, 3, 1);
    fu(&st, 0, 0, 0, 10, 3, 1);
    e = fu(&st, 0, 0, 0, 300, 3, 1);
    expect(e.kind == TN_ACTIVATE, "H5 a press of exactly the stuck span still acts");
    touchnav_init(&st);
    touchnav_set_rows(&st, 16);
    g_u = 5000;
    fu(&st, 0, 0, 0, 0, 3, 1);
    fu(&st, 1, 100, RY(3), 10, 3, 1);
    fu(&st, 1, 100, RY(3), 40910 + 1, 3, 1);
    fu(&st, 0, 0, 0, 10, 3, 1);
    fu(&st, 0, 0, 0, 10, 3, 1);
    e = fu(&st, 0, 0, 0, 300, 3, 1);
    expect(e.kind == TN_NONE, "H5 a press one unit over the stuck span is ignored");

    /* first held sample arrives in the same feed that registers the rows: ignored (fresh-press) */
    touchnav_init(&st);
    touchnav_set_rows(&st, 16);
    g_u = 5000;
    fu(&st, 0, 0, 0, 0, 3, 0);
    fu(&st, 1, 100, RY(3), 10, 3, 1);
    fu(&st, 1, 100, RY(3), 100, 3, 1);
    fu(&st, 0, 0, 0, 10, 3, 1);
    fu(&st, 0, 0, 0, 10, 3, 1);
    e = fu(&st, 0, 0, 0, 300, 3, 1);
    expect(e.kind == TN_NONE, "H5 a press that starts as the rows register is ignored");

    /* set_rows with a stroke already running ignores that stroke */
    touchnav_init(&st);
    touchnav_set_rows(&st, 16);
    g_u = 5000;
    fu(&st, 0, 0, 0, 0, 3, 1);
    fu(&st, 1, 100, RY(3), 10, 3, 1);
    touchnav_set_rows(&st, 9);
    fu(&st, 1, 100, RY(3), 100, 3, 1);
    fu(&st, 0, 0, 0, 10, 3, 1);
    fu(&st, 0, 0, 0, 10, 3, 1);
    e = fu(&st, 0, 0, 0, 300, 3, 1);
    expect(e.kind == TN_NONE, "H5 a stroke running when rows are re-registered is ignored");

    /* a held (0,0) dropout as the last held sample: the lift still uses the last real point */
    touchnav_init(&st);
    touchnav_set_rows(&st, 16);
    g_u = 5000;
    fu(&st, 0, 0, 0, 0, 3, 1);
    fu(&st, 1, 100, RY(3), 10, 3, 1);
    fu(&st, 1, 100, RY(3), 100, 3, 1);
    fu(&st, 1, 0, 0, 10, 3, 1);
    fu(&st, 0, 0, 0, 10, 3, 1);
    fu(&st, 0, 0, 0, 10, 3, 1);
    e = fu(&st, 0, 0, 0, 300, 3, 1);
    expect(e.kind == TN_ACTIVATE && e.row == 3, "H5 held (0,0) as the last held sample is no point");

    /* held (0,0) is not a release: it does not count toward the lift */
    touchnav_init(&st);
    touchnav_set_rows(&st, 16);
    g_u = 5000;
    fu(&st, 0, 0, 0, 0, 3, 1);
    fu(&st, 1, 100, RY(3), 10, 3, 1);
    fu(&st, 0, 0, 0, 10, 3, 1);
    fu(&st, 1, 0, 0, 10, 3, 1);
    e = fu(&st, 1, 0, 0, 400, 3, 1);
    expect(e.kind == TN_NONE, "H5 held (0,0) samples never lift");

    /* two released, one press, one released: the press reset the count, so no lift yet */
    touchnav_init(&st);
    touchnav_set_rows(&st, 16);
    g_u = 5000;
    fu(&st, 0, 0, 0, 0, 3, 1);
    fu(&st, 1, 100, RY(3), 10, 3, 1);
    fu(&st, 0, 0, 0, 100, 3, 1);
    fu(&st, 0, 0, 0, 100, 3, 1);
    fu(&st, 1, 100, RY(3), 100, 3, 1);
    e = fu(&st, 0, 0, 0, 100, 3, 1);
    expect(e.kind == TN_NONE, "H5 a press between releases restarts the count");
}

int main(void)
{
    h1();
    h2();
    h3();
    h4();
    h6();
    h7();
    h5extra();
    printf("test_touchnav (%s): %d checks, %d failed\n", TOUCHNAV_TWO_TAP ? "two-tap" : "one-tap", g_checks, g_failed);
    return g_failed ? 1 : 0;
}

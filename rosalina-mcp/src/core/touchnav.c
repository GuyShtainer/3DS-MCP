/* SPDX-License-Identifier: GPL-3.0-or-later
 * Touch navigation core, see touchnav.h and ROSALINA-TOUCH-PLAN rev 1 section 3.
 */
#include "small.h"
#include "touchnav.h"

#include <string.h>

enum { ZONE_DEAD = 0, ZONE_ROW = 1, ZONE_TITLE = 2 };

static TouchnavEvent ev(TouchnavKind k, int row)
{
    TouchnavEvent e;
    e.kind = k;
    e.row = row;
    return e;
}

void touchnav_init(TouchnavState *st)
{
    memset(st, 0, sizeof *st);
    st->guard = 1;
}

void touchnav_set_rows(TouchnavState *st, int nrows)
{
    if (nrows < 0) {
        nrows = 0;
    }
    if (nrows > TOUCHNAV_MAX_ROWS) {
        nrows = TOUCHNAV_MAX_ROWS;
    }
    st->nrows = nrows;
    st->guard = 1;
    if (st->in_stroke) {
        st->ignored = 1;
    }
}

int touchnav_row_at(const TouchnavState *st, int y)
{
    int k;
    if (y < TOUCHNAV_ROW_Y0 - 1) {
        return -1;
    }
    k = (y - (TOUCHNAV_ROW_Y0 - 1)) / TOUCHNAV_ROW_STEP;
    return k < st->nrows ? k : -1;
}

static int zone_of(const TouchnavState *st, int y)
{
    if (y <= TOUCHNAV_TITLE_MAX_Y) {
        return ZONE_TITLE;
    }
    return touchnav_row_at(st, y) >= 0 ? ZONE_ROW : ZONE_DEAD;
}

/* The stroke ended (debounced lift) at the last pressed point. */
static TouchnavEvent finish(TouchnavState *st, int sel_row, int reg)
{
    int ignored = st->ignored;
    int zone = st->zone;
    int row = touchnav_row_at(st, st->last_y);
    int in_title = st->last_y <= TOUCHNAV_TITLE_MAX_Y;

    st->in_stroke = 0;
    st->ignored = 0;
    st->rel_n = 0;
    st->guard = 0;
    if (ignored) {
        return ev(TN_NONE, -1);
    }
    if (!reg) {
        return ev(TN_LIFT, -1);
    }
    if (zone == ZONE_TITLE) {
        return in_title ? ev(TN_BACK, -1) : ev(TN_CANCEL, -1);
    }
    if (zone == ZONE_ROW) {
        if (row < 0) { /* off the list; the title band is not a row */
            return ev(TN_CANCEL, -1);
        }
#if TOUCHNAV_TWO_TAP
        return row == sel_row ? ev(TN_ACTIVATE, row) : ev(TN_SELECT, row);
#else
        (void)sel_row;
        return ev(TN_ACTIVATE, row);
#endif
    }
    return ev(TN_NONE, -1);
}

TouchnavEvent touchnav_feed(TouchnavState *st, int held, int x, int y, uint32_t now, int sel_row, int rows_registered)
{
    int reg = rows_registered != 0;

    if (reg && !st->rows_reg) {
        st->guard = 1; /* rows just became registered: a press already down is not ours */
        if (st->in_stroke) {
            st->ignored = 1;
        }
    }
    if (!reg) {
        st->guard = 0;
    }
    st->rows_reg = reg;

    if (held) {
        if (x == 0 && y == 0) {
            return ev(TN_NONE, -1); /* dropout: neither a press nor a release */
        }
        st->rel_n = 0;
        if (!st->in_stroke) {
            st->in_stroke = 1;
            st->ignored = st->guard;
            st->zone = zone_of(st, y);
            st->pre_sel = sel_row;
            st->shown = sel_row;
            st->press_t0 = now;
        }
        st->last_x = x;
        st->last_y = y;
        if (!st->ignored && (uint32_t)(now - st->press_t0) > TOUCHNAV_STUCK_SPAN) {
            st->ignored = 1;
            if (reg && st->shown != st->pre_sel) {
                st->shown = st->pre_sel;
                return ev(TN_CANCEL, -1);
            }
            return ev(TN_NONE, -1);
        }
        if (reg && !st->ignored && st->zone == ZONE_ROW) {
            int row = touchnav_row_at(st, y);
            int want = (row >= 0 && y > TOUCHNAV_TITLE_MAX_Y) ? row : st->pre_sel;
            if (want != st->shown) {
                st->shown = want;
                return ev(TN_HIGHLIGHT, want);
            }
        }
        return ev(TN_NONE, -1);
    }

    /* a released sample */
    if (!st->in_stroke) {
        st->guard = 0; /* a lift has been seen */
        return ev(TN_NONE, -1);
    }
    if (st->rel_n == 0) {
        st->rel_t0 = now;
    }
    st->rel_n++;
    if (st->rel_n >= (int)TOUCHNAV_LIFT_MIN_SAMPLES && (uint32_t)(now - st->rel_t0) >= TOUCHNAV_LIFT_MIN_SPAN) {
        return finish(st, sel_row, reg);
    }
    return ev(TN_NONE, -1);
}

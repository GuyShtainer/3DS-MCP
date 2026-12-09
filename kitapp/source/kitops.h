/* SPDX-License-Identifier: GPL-3.0-or-later
 * The kit app's one run (K10-2b): it serves at most one request per launch, in the order of KIT-PLAN "Start and undo":
 * the journal start, the replays, the pick, `req <n>`, parse, decide (kitrules, pure C), the op's own start (undo of what
 * is open), the archive start check, the op, the result file, `req-<n>.done`. Every step is a call of kitapp/core (1a to 1d)
 * or of the console glue (kitio, kitarch, kitsys); no rule is decided here.
 */
#ifndef KITOPS_H
#define KITOPS_H

#include <stddef.h>

/* Runs once. note receives one line for the screen. Returns 0 when a request was answered, 1 when none was waiting,
 * -1 when the card or journal could not be used (nothing was answered). */
int kitops_run(char *note, size_t cap);

#endif

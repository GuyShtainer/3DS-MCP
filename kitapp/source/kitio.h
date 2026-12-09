/* SPDX-License-Identifier: GPL-3.0-or-later
 * The card side of the kit app (K10-2b): the kitj_fs table of kitapp/core/kitjournal.h over libctru's sdmc: device.
 * Every path the core hands over is absolute ("/luma/kit/journal.txt"); this file adds the "sdmc:" prefix and nothing else.
 * Writes are flushed (fsync = FSFILE_Flush, libctru archive_dev.c:1279-1287) before the call returns, as kitj_fs promises.
 * No path rule lives here: the rules are kitwire_path_ok (journal) and kitrules_* (decisions).
 */
#ifndef KITIO_H
#define KITIO_H

#include <stdint.h>

#include "kitjournal.h"

/* Fills fs with the sdmc: table (ctx is unused). */
void kitio_table(kitj_fs *fs);

/* The card's free bytes (statvfs on sdmc:/), 0 when the call fails (so a bound that needs space refuses). */
uint64_t kitio_free_bytes(void);

#endif

/* SPDX-License-Identifier: GPL-3.0-or-later
 * The archive side of the kit app (K10-2b): the kitsave_arch table of kitapp/core/kitsave.h over libctru's FSUSER_* calls.
 * It opens only the two archives of the request's own title (ARCHIVE_USER_SAVEDATA on SD, ARCHIVE_EXTDATA on SD), after
 * kitrules_archive_ok has said yes to that id; any other id never reaches FSUSER_OpenArchive (IP-e 4).
 */
#ifndef KITARCH_H
#define KITARCH_H

#include "kitsave.h"

/* Fills arch (ctx is unused). */
void kitarch_table(kitsave_arch *arch);

#endif

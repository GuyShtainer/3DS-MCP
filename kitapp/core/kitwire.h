/* SPDX-License-Identifier: GPL-3.0-or-later
 * K10-INT: the join of K10-1b's rules and K10-1c's journal. kitjournal takes its path check as a hook
 * (kitjournal_path_ok); this is the one real function that goes in it. Pure C, no libctru.
 *
 *   kitj_init(&j, &fs, kitwire_path_ok, (void *)&env);   // env: the kitenv (kitrules.h) the op is decided under
 *
 * The journal calls the hook for every path it writes (T, T.kit-tmp, backup, backup.tmp) and every folder it makes,
 * at write time and again at every undo (B1). A path passes when kitrules_write_ok (a file) or kitrules_mkdir_ok
 * (a folder) says KR_OK for it under env. A NULL env, a NULL path or a path 1b refuses is 0, so the hook fails
 * closed; a NULL hook in kitj_init still refuses everything (1c's rule, unchanged).
 */
#ifndef KITWIRE_H
#define KITWIRE_H

#include "kitrules.h"

#if defined(KITCORE_BUILD_SHARED) && defined(_WIN32)
#define KITWIRE_API __declspec(dllexport)
#else
#define KITWIRE_API
#endif

/* user is a const kitenv *. 1 when the path may be touched, 0 when it must not. */
KITWIRE_API int kitwire_path_ok(void *user, const char *path);

#endif

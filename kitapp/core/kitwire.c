/* SPDX-License-Identifier: GPL-3.0-or-later
 * K10-INT: the real path hook of the journal (see kitwire.h). */
#include <stddef.h>

#include "kitwire.h"

int kitwire_path_ok(void *user, const char *path)
{
	const kitenv *env = (const kitenv *)user;
	if (env == NULL || path == NULL) return 0;
	if (kitrules_write_ok(env, path) == KR_OK) return 1;
	return kitrules_mkdir_ok(env, path) == KR_OK;
}

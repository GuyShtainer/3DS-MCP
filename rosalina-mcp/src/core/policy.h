/* SPDX-License-Identifier: GPL-3.0-or-later
 * The console's second wall (PLAN 6.3, 6.3a): which SD paths a file command may read, write, delete, rename, make or
 * be granted. Pure C: <stdint.h>, <stddef.h> and plat.h's constants only, no heap, no state. The Mac's first wall is
 * threeds_mcp/files/policy.py (wall_allows); both read host/policy_vectors.txt and must agree on every line.
 *
 * Rules (every comparison folds ASCII case, the way FAT compares names):
 *  - form: absolute, 1..255 bytes, printable ASCII only, none of " * : < > ? |, no empty component (so no trailing
 *    slash; "/" alone is the root), no ".." component;
 *  - alias forms are refused: a component with "~" followed by a digit, a component starting with " " or ending in
 *    "." or " ", a "\";
 *  - a last component ending in ".mcp-part" (any case) is refused for every operation, read included: it is the part
 *    file of a transfer in flight, and only the internal sequence (which does not call policy) touches it;
 *  - never write, delete, rename, make or grant: /boot.firm, /boot.3dsx, any *.firm in the root, a file named
 *    boot.firm or boot.3dsx in any folder, and everything at or under /luma, /Nintendo 3DS, /gm9, /boot9strap,
 *    /3ds-mcp/link. A grant never overrides this;
 *  - never "/" and never a proper ancestor of a never path (so /3ds-mcp itself) for any state change;
 *  - state changes need an allowed root: /3ds-mcp, /3ds, or a valid granted folder. A file write, delete or rename
 *    needs a path STRICTLY below a root; a folder make may also name the root itself (a grant need not exist yet);
 *  - never delete, rename from or onto, or write a file at exactly /3ds-mcp/probe, /3ds-mcp/testapp or /3ds-mcp/fsmatrix
 *    (POLICY_NEVER); mkdir of them and everything below them follow the rules above;
 *  - read: any well-formed path except /luma/mcp/key.bin.
 */
#ifndef MCP_POLICY_H
#define MCP_POLICY_H

#include <stddef.h>
#include <stdint.h>

#include "plat.h"

#define POLICY_MAX_GRANTS 16u

/* The granted folders as the console last read them from /luma/mcp/grants.txt. Entries that are not grantable are
 * ignored by every check (a bad entry never widens access). */
/* Static or global ONLY (about 4 KB): never a local, Rosalina's threads have 0x3000 to 0x4000 bytes of stack. */
typedef struct {
    uint32_t count; /* entries used, at most POLICY_MAX_GRANTS */
    char folder[POLICY_MAX_GRANTS][PLAT_PATH_MAX + 1u];
} PolicyGrants;

typedef enum {
    POLICY_OK = 0,
    POLICY_BAD_FORM,      /* not a well-formed path */
    POLICY_ALIAS,         /* an alias form */
    POLICY_NEVER,         /* a never-write path */
    POLICY_ROOT_OR_PARENT, /* "/" or an ancestor of a never path */
    POLICY_NOT_ALLOWED,   /* outside the allowed roots and grants */
    POLICY_NOT_READABLE,  /* /luma/mcp/key.bin */
    POLICY_NOT_GRANTABLE, /* a folder that may not be granted */
    POLICY_PART_FILE      /* a name ending in .mcp-part (PROTOCOL 6.2) */
} PolicyVerdict;

/* Each returns POLICY_OK when allowed, else the first rule that refused. grants may be NULL (none). A NULL path is
 * POLICY_BAD_FORM. */
PolicyVerdict policy_check_form(const char *path);
PolicyVerdict policy_may_read(const char *path);
PolicyVerdict policy_may_write(const char *path, const PolicyGrants *grants);
PolicyVerdict policy_may_mkdir(const char *path, const PolicyGrants *grants);
PolicyVerdict policy_may_delete(const char *path, const PolicyGrants *grants);
/* Both ends: the source as a delete, the destination as a write. */
PolicyVerdict policy_may_rename(const char *from, const char *to, const PolicyGrants *grants);
/* exists_as_file: the caller's stat of the folder says it is a file. */
PolicyVerdict policy_may_grant(const char *folder, int exists_as_file);

#endif

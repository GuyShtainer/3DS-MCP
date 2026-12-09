/* SPDX-License-Identifier: GPL-3.0-or-later
 * See kitarch.h. Every function returns 0 or the FS result code, as kitsave_arch asks. At most KITARCH_OPEN archives are open
 * at once (kitsave opens one, closes it, then may open another). Names come back as plain ASCII; any other character becomes
 * 0x01 so kitsave's name check refuses the whole archive (save_unsupported) instead of copying a wrong path. */
#include "kitarch.h"

#include <3ds.h>
#include <string.h>

#include "kitrules.h"
#include "kitsys.h"

#define KITARCH_OPEN 2u
#define ARCH_PATH_MAX 192u
#define FS_MEDIA_SD 1u

typedef struct {
	int used;
	FS_Archive arc;
} slot;

static slot g_slot[KITARCH_OPEN];

static uint32_t am_extdata_id(void *ctx, const char *title, char out[17])
{
	uint64_t id;
	(void)ctx;
	if (kittitle_parse(title, &id) != 0) return 0xFFFFFFFFu;
	return kitsys_am_extdata_id(id, out);
}

static int hex_id(const char *s, uint64_t *id)
{
	return kittitle_parse(s, id);
}

static uint32_t arch_open(void *ctx, int kind, const char *title, const char *ext, int write, void **h)
{
	uint64_t tid = 0, pid = 0;
	u32 binary[3];
	unsigned i;
	FS_ArchiveID aid = kind == 0 ? ARCHIVE_USER_SAVEDATA : ARCHIVE_EXTDATA;
	FS_Path path;
	Result rc;
	(void)ctx;
	(void)write; /* the table has one open for both; a restore is "write" by the calls it makes after */
	if (h == NULL || title == NULL || (kind != 0 && kind != 1)) return 0xFFFFFFFFu;
	*h = NULL;
	if (hex_id(title, &tid) != 0) return 0xFFFFFFFFu;
	pid = tid;
	if (kind == 1) {
		if (ext == NULL || hex_id(ext, &pid) != 0) return 0xFFFFFFFFu;
	}
	/* the allow table (IP-e 4): the archive id, SD media and the request's own title; an extdata id is the one AM or the
	 * manifest gave for that title, so the title is the id checked against */
	if (kitrules_archive_ok((uint32_t)aid, 1, kind == 0 ? pid : tid, tid) != KR_OK) return 0xFFFFFFFEu;
	for (i = 0; i < KITARCH_OPEN && g_slot[i].used; i++) {
	}
	if (i == KITARCH_OPEN) return 0xFFFFFFFDu;
	binary[0] = FS_MEDIA_SD;
	binary[1] = (u32)(pid & 0xFFFFFFFFu);
	binary[2] = (u32)(pid >> 32);
	path.type = PATH_BINARY;
	path.size = sizeof binary;
	path.data = binary;
	rc = FSUSER_OpenArchive(&g_slot[i].arc, aid, path);
	if (R_FAILED(rc)) return (uint32_t)rc;
	g_slot[i].used = 1;
	*h = &g_slot[i];
	return 0u;
}

static slot *as_slot(void *h)
{
	unsigned i;
	for (i = 0; i < KITARCH_OPEN; i++) {
		if (h == (void *)&g_slot[i] && g_slot[i].used) return &g_slot[i];
	}
	return NULL;
}

static int ascii_path(const char *in, char *out, size_t cap)
{
	if (in == NULL || in[0] != '/' || strlen(in) >= cap) return 0;
	strcpy(out, in);
	return 1;
}

typedef struct {
	kitsave_list_cb cb;
	void *user;
} listctx;

static uint32_t arch_list(void *ctx, void *h, const char *dir, kitsave_list_cb cb, void *user)
{
	slot *s = as_slot(h);
	char p[ARCH_PATH_MAX];
	Handle dh = 0;
	Result rc;
	unsigned seen = 0;
	(void)ctx;
	if (s == NULL || cb == NULL || !ascii_path(dir, p, sizeof p)) return 0xFFFFFFFFu;
	rc = FSUSER_OpenDirectory(&dh, s->arc, fsMakePath(PATH_ASCII, p));
	if (R_FAILED(rc)) return (uint32_t)rc;
	for (;;) {
		FS_DirectoryEntry e;
		u32 got = 0;
		char name[0x106];
		unsigned k;
		rc = FSDIR_Read(dh, &got, 1, &e);
		if (R_FAILED(rc) || got == 0u || ++seen > 4096u) break;
		for (k = 0; k < 0x105u && e.name[k] != 0u; k++) name[k] = (e.name[k] >= 0x21u && e.name[k] <= 0x7Eu) ? (char)e.name[k] : '\x01';
		name[k] = '\0';
		if (cb(user, name, (e.attributes & FS_ATTRIBUTE_DIRECTORY) != 0u ? 1 : 0, (uint32_t)e.fileSize) != 0) break;
	}
	(void)FSDIR_Close(dh);
	return R_FAILED(rc) ? (uint32_t)rc : 0u;
}

static uint32_t arch_read(void *ctx, void *h, const char *path, uint32_t off, uint8_t *buf, uint32_t cap, uint32_t *got)
{
	slot *s = as_slot(h);
	char p[ARCH_PATH_MAX];
	Handle fh = 0;
	Result rc;
	u32 n = 0;
	(void)ctx;
	if (got != NULL) *got = 0;
	if (s == NULL || buf == NULL || !ascii_path(path, p, sizeof p)) return 0xFFFFFFFFu;
	rc = FSUSER_OpenFile(&fh, s->arc, fsMakePath(PATH_ASCII, p), FS_OPEN_READ, 0);
	if (R_FAILED(rc)) return (uint32_t)rc;
	rc = FSFILE_Read(fh, &n, off, buf, cap);
	(void)FSFILE_Close(fh);
	if (R_FAILED(rc)) return (uint32_t)rc;
	if (got != NULL) *got = n;
	return 0u;
}

static uint32_t arch_create(void *ctx, void *h, const char *path, uint32_t size)
{
	slot *s = as_slot(h);
	char p[ARCH_PATH_MAX];
	(void)ctx;
	if (s == NULL || !ascii_path(path, p, sizeof p)) return 0xFFFFFFFFu;
	return (uint32_t)FSUSER_CreateFile(s->arc, fsMakePath(PATH_ASCII, p), 0, size);
}

static uint32_t arch_write(void *ctx, void *h, const char *path, uint32_t off, const uint8_t *data, uint32_t n)
{
	slot *s = as_slot(h);
	char p[ARCH_PATH_MAX];
	Handle fh = 0;
	Result rc;
	u32 wrote = 0;
	(void)ctx;
	if (s == NULL || data == NULL || !ascii_path(path, p, sizeof p)) return 0xFFFFFFFFu;
	rc = FSUSER_OpenFile(&fh, s->arc, fsMakePath(PATH_ASCII, p), FS_OPEN_WRITE, 0);
	if (R_FAILED(rc)) return (uint32_t)rc;
	rc = FSFILE_Write(fh, &wrote, off, data, n, FS_WRITE_FLUSH);
	(void)FSFILE_Close(fh);
	if (R_FAILED(rc)) return (uint32_t)rc;
	return wrote == n ? 0u : 0xFFFFFFFCu;
}

static uint32_t arch_mkdir(void *ctx, void *h, const char *path)
{
	slot *s = as_slot(h);
	char p[ARCH_PATH_MAX];
	(void)ctx;
	if (s == NULL || !ascii_path(path, p, sizeof p)) return 0xFFFFFFFFu;
	return (uint32_t)FSUSER_CreateDirectory(s->arc, fsMakePath(PATH_ASCII, p), 0);
}

static uint32_t arch_remove_file(void *ctx, void *h, const char *path)
{
	slot *s = as_slot(h);
	char p[ARCH_PATH_MAX];
	(void)ctx;
	if (s == NULL || !ascii_path(path, p, sizeof p)) return 0xFFFFFFFFu;
	return (uint32_t)FSUSER_DeleteFile(s->arc, fsMakePath(PATH_ASCII, p));
}

static uint32_t arch_remove_dir(void *ctx, void *h, const char *path)
{
	slot *s = as_slot(h);
	char p[ARCH_PATH_MAX];
	(void)ctx;
	if (s == NULL || !ascii_path(path, p, sizeof p)) return 0xFFFFFFFFu;
	return (uint32_t)FSUSER_DeleteDirectory(s->arc, fsMakePath(PATH_ASCII, p));
}

static uint32_t arch_commit(void *ctx, void *h)
{
	slot *s = as_slot(h);
	(void)ctx;
	if (s == NULL) return 0xFFFFFFFFu;
	return (uint32_t)FSUSER_ControlArchive(s->arc, ARCHIVE_ACTION_COMMIT_SAVE_DATA, NULL, 0, NULL, 0);
}

static uint32_t arch_close(void *ctx, void *h)
{
	slot *s = as_slot(h);
	Result rc;
	(void)ctx;
	if (s == NULL) return 0xFFFFFFFFu;
	rc = FSUSER_CloseArchive(s->arc);
	s->used = 0;
	return (uint32_t)rc;
}

void kitarch_table(kitsave_arch *arch)
{
	if (arch == NULL) return;
	memset(arch, 0, sizeof *arch);
	arch->extdata_id = am_extdata_id;
	arch->open = arch_open;
	arch->list = arch_list;
	arch->read = arch_read;
	arch->create = arch_create;
	arch->write = arch_write;
	arch->mkdir = arch_mkdir;
	arch->remove_file = arch_remove_file;
	arch->remove_dir = arch_remove_dir;
	arch->commit = arch_commit;
	arch->close = arch_close;
}

/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe ctr layer: the SD card through raw FSUSER_* calls on the probe's own SDMC archive handle.
   One probe thread uses this file, so its few static buffers need no lock. No heap. Every call is one platform
   operation for the core (the core wraps it in the busy / in_flight protocol). Compiled only with devkitARM. */
#include <3ds.h>

#include <string.h>

#include "mcpprobe_ctr.h"

static FS_Archive g_arch;
static int g_arch_open;
static Handle g_wh; /* the one answer file being written */
static FS_DirectoryEntry g_ents[8];

/* paths from the core are "sdmc:/..."; the archive wants "/..." */
static const char *rel(const char *path)
{
	return strncmp(path, "sdmc:", 5) == 0 ? path + 5 : path;
}

/* 0 ok, MCPPROBE_FS_ENOENT for "not found", else the (negative) libctru result. FS reports a missing name as
   description 100 or 120 ([Mac]: PM1 confirms which). */
static int map(Result rc)
{
	if (R_SUCCEEDED(rc)) {
		return MCPPROBE_FS_OK;
	}
	if (R_DESCRIPTION(rc) == 100 || R_DESCRIPTION(rc) == 120 || R_DESCRIPTION(rc) == RD_NOT_FOUND) {
		return MCPPROBE_FS_ENOENT;
	}
	return (int)rc;
}

int mcpprobe_ctr_fs_open(void)
{
	Result rc;
	if (g_arch_open) {
		return 0;
	}
	rc = FSUSER_OpenArchive(&g_arch, ARCHIVE_SDMC, fsMakePath(PATH_EMPTY, ""));
	if (R_FAILED(rc)) {
		return (int)rc;
	}
	g_arch_open = 1;
	return 0;
}

void mcpprobe_ctr_fs_close(void)
{
	if (g_arch_open) {
		FSUSER_CloseArchive(g_arch);
		g_arch_open = 0;
	}
}

/* One fs:USER request: create. 0 when created; an error otherwise, which includes "already exists" (its result code is
   not relied on, [FC] (c)): the core then asks fs_isdir, a request of its own, so the busy bound stays per request. */
static int fs_mkdir(void *ctx, const char *path)
{
	(void)ctx;
	return map(FSUSER_CreateDirectory(g_arch, fsMakePath(PATH_ASCII, rel(path)), 0));
}

/* One open + close of a directory handle: 0 when the folder exists. */
static int fs_isdir(void *ctx, const char *path)
{
	Handle dh;
	Result rc;
	(void)ctx;
	rc = FSUSER_OpenDirectory(&dh, g_arch, fsMakePath(PATH_ASCII, rel(path)));
	if (R_FAILED(rc)) {
		return map(rc);
	}
	FSDIR_Close(dh);
	return MCPPROBE_FS_OK;
}

static int fs_list(void *ctx, const char *dir, mcpprobe_list_cb cb, void *cbctx)
{
	Handle dh;
	Result rc;
	int stop = 0;
	(void)ctx;
	rc = FSUSER_OpenDirectory(&dh, g_arch, fsMakePath(PATH_ASCII, rel(dir)));
	if (R_FAILED(rc)) {
		return map(rc);
	}
	while (!stop) { /* the core's callback returns nonzero once the app is busy / the probe halts: no further batch is read */
		u32 n = 0, i;
		rc = FSDIR_Read(dh, &n, 8, g_ents);
		if (R_FAILED(rc) || n == 0) {
			break;
		}
		for (i = 0; i < n && !stop; i++) {
			char name[0x106];
			u32 k;
			if ((g_ents[i].attributes & FS_ATTRIBUTE_DIRECTORY) != 0) {
				continue;
			}
			for (k = 0; k < sizeof name - 1 && g_ents[i].name[k] != 0; k++) {
				name[k] = g_ents[i].name[k] < 0x80 ? (char)g_ents[i].name[k] : '?';
			}
			name[k] = '\0';
			stop = cb(name, cbctx);
		}
	}
	FSDIR_Close(dh);
	return R_FAILED(rc) ? map(rc) : MCPPROBE_FS_OK;
}

static int fs_read(void *ctx, const char *path, uint8_t *buf, uint32_t cap, uint32_t *got)
{
	Handle fh;
	Result rc;
	u32 n = 0;
	(void)ctx;
	rc = FSUSER_OpenFile(&fh, g_arch, fsMakePath(PATH_ASCII, rel(path)), FS_OPEN_READ, 0);
	if (R_FAILED(rc)) {
		return map(rc);
	}
	rc = FSFILE_Read(fh, &n, 0, buf, cap);
	FSFILE_Close(fh);
	*got = n;
	return map(rc);
}

static int fs_open_w(void *ctx, const char *path, int *handle)
{
	Result rc;
	(void)ctx;
	rc = FSUSER_OpenFile(&g_wh, g_arch, fsMakePath(PATH_ASCII, rel(path)), FS_OPEN_WRITE | FS_OPEN_CREATE, 0);
	if (R_FAILED(rc)) {
		return map(rc);
	}
	rc = FSFILE_SetSize(g_wh, 0); /* create does not truncate an existing file */
	if (R_FAILED(rc)) {
		FSFILE_Close(g_wh);
		return map(rc);
	}
	*handle = 1;
	return MCPPROBE_FS_OK;
}

static int fs_write(void *ctx, int handle, uint32_t off, const void *data, uint32_t len)
{
	Result rc;
	u32 n = 0;
	(void)ctx;
	(void)handle;
	rc = FSFILE_Write(g_wh, &n, off, data, len, 0);
	if (R_FAILED(rc)) {
		return map(rc);
	}
	return n == len ? MCPPROBE_FS_OK : -2;
}

static int fs_close(void *ctx, int handle)
{
	Result rc;
	(void)ctx;
	(void)handle;
	rc = FSFILE_Flush(g_wh);
	FSFILE_Close(g_wh);
	return map(rc);
}

static int fs_rename(void *ctx, const char *from, const char *to)
{
	(void)ctx;
	return map(FSUSER_RenameFile(g_arch, fsMakePath(PATH_ASCII, rel(from)), g_arch, fsMakePath(PATH_ASCII, rel(to))));
}

static int fs_delete(void *ctx, const char *path)
{
	(void)ctx;
	return map(FSUSER_DeleteFile(g_arch, fsMakePath(PATH_ASCII, rel(path))));
}

static int fs_append(void *ctx, const char *path, const void *data, uint32_t len)
{
	Handle fh;
	Result rc;
	u64 size = 0;
	u32 n = 0;
	(void)ctx;
	rc = FSUSER_OpenFile(&fh, g_arch, fsMakePath(PATH_ASCII, rel(path)), FS_OPEN_WRITE | FS_OPEN_CREATE, 0);
	if (R_FAILED(rc)) {
		return map(rc);
	}
	rc = FSFILE_GetSize(fh, &size);
	if (R_SUCCEEDED(rc)) {
		rc = FSFILE_Write(fh, &n, size, data, len, FS_WRITE_FLUSH); /* append only: never truncated */
	}
	FSFILE_Close(fh);
	if (R_SUCCEEDED(rc) && n != len) {
		return -2;
	}
	return map(rc);
}

void mcpprobe_ctr_fs_fill(mcpprobe_plat *p)
{
	p->fs_mkdir = fs_mkdir;
	p->fs_isdir = fs_isdir;
	p->fs_list = fs_list;
	p->fs_read = fs_read;
	p->fs_open_w = fs_open_w;
	p->fs_write = fs_write;
	p->fs_close = fs_close;
	p->fs_rename = fs_rename;
	p->fs_delete = fs_delete;
	p->fs_append = fs_append;
}

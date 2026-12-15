/* SPDX-License-Identifier: GPL-3.0-or-later
 * See kitio.h. Plain POSIX calls on libctru's sdmc: device; each is checked, none retried. */
#include "kitio.h"

#include <stdio.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <unistd.h>

#define SD_PATH_MAX 300u
#define IO_CHUNK 4096u

/* "sdmc:" + path into out; 0 when the path is not absolute or does not fit. */
static int sd_path(const char *path, char *out)
{
	size_t n;
	if (path == NULL || path[0] != '/') return 0;
	n = strlen(path);
	if (n + 6u > SD_PATH_MAX) return 0;
	memcpy(out, "sdmc:", 5u);
	memcpy(out + 5u, path, n + 1u);
	return 1;
}

static int map_errno(void)
{
	if (errno == ENOENT) return KITJ_FS_NOENT;
	if (errno == EEXIST) return KITJ_FS_EXISTS;
	return KITJ_FS_ERR;
}

static int io_stat(void *ctx, const char *path, int *is_dir, uint32_t *size)
{
	char p[SD_PATH_MAX];
	struct stat st;
	(void)ctx;
	if (!sd_path(path, p)) return KITJ_FS_ERR;
	if (stat(p, &st) != 0) return map_errno();
	if (is_dir != NULL) *is_dir = S_ISDIR(st.st_mode) ? 1 : 0;
	if (size != NULL) *size = (uint32_t)st.st_size;
	return KITJ_FS_OK;
}

static int io_read(void *ctx, const char *path, uint32_t off, uint8_t *buf, uint32_t cap, uint32_t *got)
{
	char p[SD_PATH_MAX];
	int fd, rc = KITJ_FS_OK;
	uint32_t have = 0;
	(void)ctx;
	if (got != NULL) *got = 0;
	if (buf == NULL || !sd_path(path, p)) return KITJ_FS_ERR;
	fd = open(p, O_RDONLY);
	if (fd < 0) return map_errno();
	if (off != 0u && lseek(fd, (off_t)off, SEEK_SET) < 0) rc = KITJ_FS_ERR;
	while (rc == KITJ_FS_OK && have < cap) {
		uint32_t want = cap - have;
		ssize_t r = read(fd, buf + have, want > IO_CHUNK ? IO_CHUNK : want);
		if (r < 0) rc = KITJ_FS_ERR;
		else if (r == 0) break;
		else have += (uint32_t)r;
	}
	if (close(fd) != 0 && rc == KITJ_FS_OK) rc = KITJ_FS_ERR;
	if (got != NULL) *got = have;
	return rc;
}

/* create (or truncate, or append to) path, write n bytes and fsync them. */
static int put(const char *path, int flags, const uint8_t *data, uint32_t n)
{
	char p[SD_PATH_MAX];
	int fd, rc = KITJ_FS_OK;
	uint32_t done = 0;
	if ((data == NULL && n != 0u) || !sd_path(path, p)) return KITJ_FS_ERR;
	fd = open(p, flags, 0666);
	if (fd < 0) return map_errno();
	while (rc == KITJ_FS_OK && done < n) {
		uint32_t want = n - done;
		ssize_t w = write(fd, data + done, want > IO_CHUNK ? IO_CHUNK : want);
		if (w <= 0) rc = KITJ_FS_ERR;
		else done += (uint32_t)w;
	}
	if (rc == KITJ_FS_OK && fsync(fd) != 0) rc = KITJ_FS_ERR;
	if (close(fd) != 0 && rc == KITJ_FS_OK) rc = KITJ_FS_ERR;
	return rc;
}

static int io_write_new(void *ctx, const char *path, const uint8_t *data, uint32_t n)
{
	(void)ctx;
	return put(path, O_WRONLY | O_CREAT | O_TRUNC, data, n);
}

static int io_append(void *ctx, const char *path, const uint8_t *data, uint32_t n)
{
	(void)ctx;
	return put(path, O_WRONLY | O_CREAT | O_APPEND, data, n);
}

static int io_remove(void *ctx, const char *path)
{
	char p[SD_PATH_MAX];
	int is_dir = 0, rc;
	(void)ctx;
	rc = io_stat(NULL, path, &is_dir, NULL);
	if (rc != KITJ_FS_OK) return rc;
	if (!sd_path(path, p)) return KITJ_FS_ERR;
	return (is_dir ? rmdir(p) : unlink(p)) == 0 ? KITJ_FS_OK : map_errno();
}

static int io_rename(void *ctx, const char *from, const char *to)
{
	char a[SD_PATH_MAX], b[SD_PATH_MAX];
	struct stat st;
	(void)ctx;
	if (!sd_path(from, a) || !sd_path(to, b)) return KITJ_FS_ERR;
	if (stat(b, &st) == 0) return KITJ_FS_EXISTS; /* FAT's rename does not replace */
	return rename(a, b) == 0 ? KITJ_FS_OK : map_errno();
}

static int io_mkdir(void *ctx, const char *path)
{
	char p[SD_PATH_MAX];
	(void)ctx;
	if (!sd_path(path, p)) return KITJ_FS_ERR;
	return mkdir(p, 0777) == 0 ? KITJ_FS_OK : map_errno();
}

static int io_list(void *ctx, const char *dir, kitj_list_cb cb, void *user)
{
	char p[SD_PATH_MAX];
	DIR *d;
	struct dirent *e;
	unsigned seen = 0;
	(void)ctx;
	if (cb == NULL || !sd_path(dir, p)) return KITJ_FS_ERR;
	d = opendir(p);
	if (d == NULL) return map_errno();
	while ((e = readdir(d)) != NULL && seen < 100000u) {
		seen++;
		if (strcmp(e->d_name, ".") == 0 || strcmp(e->d_name, "..") == 0) continue;
		if (cb(user, e->d_name, e->d_type == DT_DIR ? 1 : 0) != 0) break;
	}
	(void)closedir(d);
	return KITJ_FS_OK;
}

void kitio_table(kitj_fs *fs)
{
	if (fs == NULL) return;
	memset(fs, 0, sizeof *fs);
	fs->stat = io_stat;
	fs->read = io_read;
	fs->write_new = io_write_new;
	fs->append = io_append;
	fs->remove = io_remove;
	fs->rename = io_rename;
	fs->mkdir = io_mkdir;
	fs->list = io_list;
}

uint64_t kitio_free_bytes(void)
{
	struct statvfs sv;
	if (statvfs("sdmc:/", &sv) != 0) return 0u;
	return (uint64_t)sv.f_bavail * (uint64_t)sv.f_frsize;
}

// PM0 FS sharing matrix, libctru side (the matrix-only build FSMATRIX=1 and the debug build MCPPROBE=1). The table, the
// rule, the stop policy and the CSV text are the engine in ../core/fsmatrix_core.c (host-tested with a fake file system).
// This file only implements its callbacks against the 3DS FS service, and does the arming, the CSV file and stop.txt.
//
// Execution is sequential on the calling thread: several handles are held open across other handles' calls, which
// is what a sharing rule can see; no second thread is used (a true race could not keep the no-corruption rule:
// a rename of an open file that succeeds could not be followed by "no more I/O"). Side A is the app's own session
// and archive; side B is reached per mode: the same archive, a second SDMC archive, or a second fs:USER session
// (srvGetServiceHandle + FSUSER_Initialize + fsUseSession) with its own archive. That is the closest in-app model of
// Rosalina, with the caveat that it is the same process ID: if the FS keys sharing by PID, "allowed" here does not
// prove that Rosalina's read is safe (review of lane T, m7). Record this caveat with every R-while-W result.
//
// The no-corruption rule in this file:
//   * every close is checked. When FSFILE_Close / FSDIR_Close fails the handle is dropped with svcCloseHandle (no
//     further I/O on it; the FS closes the file as process exit would) and both codes go to the CSV; the engine then
//     treats it as a hard stop (STOP_CLOSE) and nothing touches a cell file again;
//   * the pattern is written once per file, through one handle, while nothing else is open;
//   * every write-open is FS_OPEN_WRITE without create or truncate and writes at the end (append).
#include <3ds.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#include "fsmatrix.h"
#include "fsmatrix_core.h"

#define FSM_ROOT_STD "sdmc:/3ds-mcp"
#define FSM_TESTAPP_STD "sdmc:/3ds-mcp/testapp"
#define FSM_DIR_STD "sdmc:/3ds-mcp/fsmatrix"
#define FSM_ARM_STD FSM_DIR_STD "/arm.txt"
#define FSM_STOP_STD FSM_DIR_STD "/stop.txt"
#define FSM_CSV_STD FSM_TESTAPP_STD "/fsmatrix.csv"
#define FSM_CSV_PREV_STD FSM_TESTAPP_STD "/fsmatrix.csv.prev"
#define FSM_DIR_FS "/3ds-mcp/fsmatrix"   // the same folder, relative to the SDMC archive
#define FSM_DRAIN_BATCH 16u
#define FSM_DRAIN_MAX_BATCHES 64u        // 1024 entries: far above the ~340 the matrix can leave

typedef struct {
	FS_Archive ar_a;   // side A
	FS_Archive ar_b;   // side B's archive; the same value as ar_a in MODE_SAME
	int own_b;         // ar_b was opened by this context and is closed by it
	Handle sess;       // MODE_SESSION2: the second fs:USER session, else 0
	unsigned mode;
} fsm_ctx;

typedef struct {
	Handle h;
	uint8_t used, is_dir;
} fsm_slot;

typedef struct {
	fsm_ctx x;
	fsm_slot sl[FSMATRIX_MAX_SLOTS];
	int csv_started;   // the header is written by the first append to the fresh file
} fsm_env;

static fsm_env g_env;
static fsmatrix_work g_work;
static int g_prior;                 // stop.txt existed at start
static unsigned g_result;           // fsmatrix_result of this run
static FS_DirectoryEntry g_ent[FSM_DRAIN_BATCH];

// ---- screen ----
static void show(const char *a, const char *b) {
	printf("%s%s\n", a, b);
	gfxFlushBuffers();
	gfxSwapBuffers();
}

// ---- paths and sessions ----
static void make_path(char *out, size_t cap, unsigned cell_no, unsigned mode, unsigned file, int renamed) {
	char name[12];
	(void)fsmatrix_file_name(name, sizeof(name), cell_no, mode, file, renamed);
	(void)snprintf(out, cap, FSM_DIR_FS "/%s", name);
}

static FS_Archive archive_of(const fsm_ctx *x, unsigned side) {
	return side == FSMATRIX_SIDE_B ? x->ar_b : x->ar_a;
}

// Session-level calls of side B in MODE_SESSION2 go through the second session (the override is per thread).
static void enter(const fsm_ctx *x, unsigned side) {
	if (side == FSMATRIX_SIDE_B && x->mode == FSMATRIX_MODE_SESSION2) {
		fsUseSession(x->sess);
	}
}

static void leave(const fsm_ctx *x, unsigned side) {
	if (side == FSMATRIX_SIDE_B && x->mode == FSMATRIX_MODE_SESSION2) {
		fsEndUseSession();
	}
}

// Close a file or directory handle and CHECK it. On a failure the handle is dropped with svcCloseHandle, which sends
// nothing to the file: the FS closes the file as it would at process exit. No other thread runs while the matrix does,
// so the handle value cannot have been reused by the time svcCloseHandle gets it. *rc = the close's Result, *rc2 =
// svcCloseHandle's Result when it was needed (else 0).
static int close_handle(Handle h, int is_dir, uint32_t *rc, uint32_t *rc2) {
	Result r = is_dir ? FSDIR_Close(h) : FSFILE_Close(h);
	*rc = (uint32_t)r;
	*rc2 = 0;
	if (R_FAILED(r)) {
		*rc2 = (uint32_t)svcCloseHandle(h);
		return FSMATRIX_STEP_CLOSE_FAILED;
	}
	return FSMATRIX_STEP_OK;
}

// ---- callbacks ----
// 0 ready; non-zero: this mode cannot be set up (a stop, not a skipped mode: review M3), *rc = the failing call.
static int io_mode_open(void *ctx, unsigned mode, uint32_t *rc) {
	fsm_env *v = ctx;
	fsm_ctx *x = &v->x;
	Result r;
	Handle h = 0;
	memset(x, 0, sizeof(*x));
	memset(v->sl, 0, sizeof(v->sl));
	x->mode = mode;
	*rc = 0;
	r = FSUSER_OpenArchive(&x->ar_a, ARCHIVE_SDMC, fsMakePath(PATH_EMPTY, ""));
	if (R_FAILED(r)) {
		*rc = (uint32_t)r;
		return -1;
	}
	x->ar_b = x->ar_a;
	if (mode == FSMATRIX_MODE_TWO_ARCHIVES) {
		r = FSUSER_OpenArchive(&x->ar_b, ARCHIVE_SDMC, fsMakePath(PATH_EMPTY, ""));
		if (R_FAILED(r)) {
			*rc = (uint32_t)r;
			(void)FSUSER_CloseArchive(x->ar_a);
			return -1;
		}
		x->own_b = 1;
	} else if (mode == FSMATRIX_MODE_SESSION2) {
		r = srvGetServiceHandle(&h, "fs:USER");
		if (R_FAILED(r)) {
			*rc = (uint32_t)r;
			(void)FSUSER_CloseArchive(x->ar_a);
			return -1;
		}
		r = FSUSER_Initialize(h);
		if (R_FAILED(r)) {
			*rc = (uint32_t)r;
			(void)svcCloseHandle(h);
			(void)FSUSER_CloseArchive(x->ar_a);
			return -1;
		}
		x->sess = h;
		fsUseSession(h);
		r = FSUSER_OpenArchive(&x->ar_b, ARCHIVE_SDMC, fsMakePath(PATH_EMPTY, ""));
		fsEndUseSession();
		if (R_FAILED(r)) {
			*rc = (uint32_t)r;
			(void)svcCloseHandle(h);
			x->sess = 0;
			(void)FSUSER_CloseArchive(x->ar_a);
			return -1;
		}
		x->own_b = 1;
	}
	return 0;
}

static void io_mode_close(void *ctx) {
	fsm_ctx *x = &((fsm_env *)ctx)->x;
	if (x->own_b) {
		enter(x, FSMATRIX_SIDE_B);
		(void)FSUSER_CloseArchive(x->ar_b);
		leave(x, FSMATRIX_SIDE_B);
	}
	if (x->sess != 0) {
		(void)svcCloseHandle(x->sess);
	}
	(void)FSUSER_CloseArchive(x->ar_a);
	memset(x, 0, sizeof(*x));
}

static void io_clean_names(void *ctx, unsigned cell_no, unsigned mode, unsigned nfiles) {
	fsm_ctx *x = &((fsm_env *)ctx)->x;
	unsigned i, nm;
	char p[64];
	for (i = 0; i < nfiles; i++) {
		for (nm = 0; nm < 2; nm++) {
			make_path(p, sizeof(p), cell_no, mode, i, (int)nm);
			(void)FSUSER_DeleteFile(x->ar_a, fsMakePath(PATH_ASCII, p));
		}
	}
}

static void io_remove_file(void *ctx, unsigned cell_no, unsigned mode, unsigned file) {
	fsm_ctx *x = &((fsm_env *)ctx)->x;
	unsigned nm;
	char p[64];
	for (nm = 0; nm < 2; nm++) {
		make_path(p, sizeof(p), cell_no, mode, file, (int)nm);
		(void)FSUSER_DeleteFile(x->ar_a, fsMakePath(PATH_ASCII, p));
	}
}

// Create the file at its base size, then write the known pattern into it through ONE handle. Nothing else is open.
static int io_make_file(void *ctx, unsigned cell_no, unsigned mode, unsigned file, uint32_t *rc, uint32_t *rc2) {
	fsm_ctx *x = &((fsm_env *)ctx)->x;
	char p[64];
	u8 pat[FSMATRIX_BASE_BYTES];
	Handle h = 0;
	u32 n = 0;
	Result r;
	int written, cr;
	uint32_t crc = 0;
	*rc = *rc2 = 0;
	make_path(p, sizeof(p), cell_no, mode, file, 0);
	r = FSUSER_CreateFile(x->ar_a, fsMakePath(PATH_ASCII, p), 0, FSMATRIX_BASE_BYTES);
	if (R_FAILED(r)) {
		*rc = (uint32_t)r;
		return FSMATRIX_STEP_FAILED;
	}
	r = FSUSER_OpenFile(&h, x->ar_a, fsMakePath(PATH_ASCII, p), FS_OPEN_WRITE, 0);
	if (R_FAILED(r)) {
		*rc = (uint32_t)r;
		return FSMATRIX_STEP_FAILED;
	}
	fsmatrix_pattern(pat, cell_no, mode, file);
	r = FSFILE_Write(h, &n, 0, pat, FSMATRIX_BASE_BYTES, FS_WRITE_FLUSH);
	written = R_SUCCEEDED(r) && n == FSMATRIX_BASE_BYTES;
	*rc = (uint32_t)r;
	cr = close_handle(h, 0, &crc, rc2);
	if (cr != FSMATRIX_STEP_OK) {
		*rc = crc;
		return FSMATRIX_STEP_CLOSE_FAILED;
	}
	return written ? FSMATRIX_STEP_OK : FSMATRIX_STEP_FAILED;
}

static int io_step(void *ctx, const fsmatrix_step *s, unsigned cell_no, unsigned mode, const fsmatrix_expect *e,
	uint32_t *rc, uint32_t *val, uint32_t *rc2) {
	fsm_env *v = ctx;
	fsm_ctx *x = &v->x;
	char p1[64], p2[64];
	FS_Archive ar = archive_of(x, s->side);
	Result r, r2;
	Handle h = 0;
	u32 n = 0, total = 0, batches;
	int cr, anomaly = 0;
	fsm_slot *own = (s->slot < FSMATRIX_MAX_SLOTS) ? &v->sl[s->slot] : NULL;
	*rc = 0;
	*val = 0;
	*rc2 = 0;
	if (own != NULL && s->op != FSMATRIX_OP_OPEN_R && s->op != FSMATRIX_OP_OPEN_W && s->op != FSMATRIX_OP_DIR_OPEN &&
		!own->used) {
		return FSMATRIX_STEP_SKIPPED;
	}
	switch (s->op) {
	case FSMATRIX_OP_OPEN_R:
	case FSMATRIX_OP_OPEN_W:
		make_path(p1, sizeof(p1), cell_no, mode, s->file, e->renamed[s->file]);
		enter(x, s->side);
		r = FSUSER_OpenFile(&h, ar, fsMakePath(PATH_ASCII, p1),
			s->op == FSMATRIX_OP_OPEN_R ? FS_OPEN_READ : FS_OPEN_WRITE, 0);
		leave(x, s->side);
		*rc = (uint32_t)r;
		if (R_FAILED(r)) {
			return FSMATRIX_STEP_FAILED;
		}
		own->h = h;
		own->used = 1;
		own->is_dir = 0;
		return FSMATRIX_STEP_OK;
	case FSMATRIX_OP_READ: {
		u8 buf[FSMATRIX_MAX_FILE_BYTES];
		r = FSFILE_Read(own->h, &n, 0, buf, sizeof(buf));
		*rc = (uint32_t)r;
		*val = n;
		return (R_SUCCEEDED(r) && n >= FSMATRIX_BASE_BYTES) ? FSMATRIX_STEP_OK : FSMATRIX_STEP_FAILED;
	}
	case FSMATRIX_OP_WRITE: {
		u8 pat[FSMATRIX_APPEND_BYTES];
		memset(pat, FSMATRIX_WRITE_BYTE, sizeof(pat));
		r = FSFILE_Write(own->h, &n, e->size[s->file], pat, FSMATRIX_APPEND_BYTES, FS_WRITE_FLUSH);
		*rc = (uint32_t)r;
		*val = n;
		return (R_SUCCEEDED(r) && n == FSMATRIX_APPEND_BYTES) ? FSMATRIX_STEP_OK : FSMATRIX_STEP_FAILED;
	}
	case FSMATRIX_OP_CLOSE:
	case FSMATRIX_OP_DIR_CLOSE:
		cr = close_handle(own->h, own->is_dir, rc, rc2);
		own->used = 0;
		return cr;
	case FSMATRIX_OP_CREATE:
		make_path(p1, sizeof(p1), cell_no, mode, s->file, e->renamed[s->file]);
		enter(x, s->side);
		r = FSUSER_CreateFile(ar, fsMakePath(PATH_ASCII, p1), 0, 0);
		leave(x, s->side);
		*rc = (uint32_t)r;
		return R_SUCCEEDED(r) ? FSMATRIX_STEP_OK : FSMATRIX_STEP_FAILED;
	case FSMATRIX_OP_DELETE:
		make_path(p1, sizeof(p1), cell_no, mode, s->file, e->renamed[s->file]);
		enter(x, s->side);
		r = FSUSER_DeleteFile(ar, fsMakePath(PATH_ASCII, p1));
		leave(x, s->side);
		*rc = (uint32_t)r;
		return R_SUCCEEDED(r) ? FSMATRIX_STEP_OK : FSMATRIX_STEP_FAILED;
	case FSMATRIX_OP_RENAME:
		make_path(p1, sizeof(p1), cell_no, mode, s->file, 0);
		make_path(p2, sizeof(p2), cell_no, mode, s->file, 1);
		enter(x, s->side);
		r = FSUSER_RenameFile(ar, fsMakePath(PATH_ASCII, p1), ar, fsMakePath(PATH_ASCII, p2));
		leave(x, s->side);
		*rc = (uint32_t)r;
		return R_SUCCEEDED(r) ? FSMATRIX_STEP_OK : FSMATRIX_STEP_FAILED;
	case FSMATRIX_OP_DIR_OPEN:
		enter(x, s->side);
		r = FSUSER_OpenDirectory(&h, ar, fsMakePath(PATH_ASCII, FSM_DIR_FS));
		leave(x, s->side);
		*rc = (uint32_t)r;
		if (R_FAILED(r)) {
			return FSMATRIX_STEP_FAILED;
		}
		own->h = h;
		own->used = 1;
		own->is_dir = 1;
		return FSMATRIX_STEP_OK;
	case FSMATRIX_OP_DIR_READ1:
		r = FSDIR_Read(own->h, &n, 1, g_ent);
		*rc = (uint32_t)r;
		*val = n;
		return R_SUCCEEDED(r) ? FSMATRIX_STEP_OK : FSMATRIX_STEP_FAILED;
	case FSMATRIX_OP_DIR_DRAIN:
		r = 0;
		for (batches = 0; batches < FSM_DRAIN_MAX_BATCHES; batches++) {
			n = 0;
			r = FSDIR_Read(own->h, &n, FSM_DRAIN_BATCH, g_ent);
			if (R_FAILED(r) || n == 0) {
				break;
			}
			total += n;
		}
		*rc = (uint32_t)r;
		*val = total;
		return R_SUCCEEDED(r) ? FSMATRIX_STEP_OK : FSMATRIX_STEP_FAILED;
	case FSMATRIX_OP_STAT_FOLDER:
		// As Luma's Stat does: open the path as a file (a folder must refuse), then as a directory. *rc = the file
		// open's Result, *rc2 = the directory open's (review m3: both are recorded).
		enter(x, s->side);
		r = FSUSER_OpenFile(&h, ar, fsMakePath(PATH_ASCII, FSM_DIR_FS), FS_OPEN_READ, 0);
		if (R_SUCCEEDED(r)) {
			cr = close_handle(h, 0, rc, rc2);
			if (cr != FSMATRIX_STEP_OK) {
				leave(x, s->side);
				return cr;
			}
			*val |= 1u;   // the folder opened as a file: not what a folder should do
			anomaly = 1;
		}
		h = 0;
		r2 = FSUSER_OpenDirectory(&h, ar, fsMakePath(PATH_ASCII, FSM_DIR_FS));
		if (R_SUCCEEDED(r2)) {
			cr = close_handle(h, 1, rc, rc2);
			if (cr != FSMATRIX_STEP_OK) {
				leave(x, s->side);
				return cr;
			}
		}
		leave(x, s->side);
		*rc = (uint32_t)r;
		*rc2 = (uint32_t)r2;
		if (anomaly) {
			return FSMATRIX_STEP_ANOMALY;
		}
		return R_SUCCEEDED(r2) ? FSMATRIX_STEP_OK : FSMATRIX_STEP_FAILED;   // a refused directory open is a refusal
	case FSMATRIX_OP_STAT_MISSING:
		// A name that does not exist must fail both opens; any open that succeeds is an anomaly, never a refusal.
		make_path(p1, sizeof(p1), cell_no, mode, s->file, e->renamed[s->file]);
		enter(x, s->side);
		r = FSUSER_OpenFile(&h, ar, fsMakePath(PATH_ASCII, p1), FS_OPEN_READ, 0);
		if (R_SUCCEEDED(r)) {
			cr = close_handle(h, 0, rc, rc2);
			if (cr != FSMATRIX_STEP_OK) {
				leave(x, s->side);
				return cr;
			}
			*val |= 1u;
			anomaly = 1;
		}
		h = 0;
		r2 = FSUSER_OpenDirectory(&h, ar, fsMakePath(PATH_ASCII, p1));
		if (R_SUCCEEDED(r2)) {
			cr = close_handle(h, 1, rc, rc2);
			if (cr != FSMATRIX_STEP_OK) {
				leave(x, s->side);
				return cr;
			}
			*val |= 2u;
			anomaly = 1;
		}
		leave(x, s->side);
		*rc = (uint32_t)r;
		*rc2 = (uint32_t)r2;
		return anomaly ? FSMATRIX_STEP_ANOMALY : FSMATRIX_STEP_OK;
	default:
		return FSMATRIX_STEP_FAILED;
	}
}

static int io_close_slot(void *ctx, unsigned slot, uint32_t *rc, uint32_t *rc2) {
	fsm_slot *sl = &((fsm_env *)ctx)->sl[slot];
	int cr;
	*rc = *rc2 = 0;
	if (slot >= FSMATRIX_MAX_SLOTS || !sl->used) {
		return FSMATRIX_STEP_OK;
	}
	cr = close_handle(sl->h, sl->is_dir, rc, rc2);
	sl->used = 0;
	return cr;
}

// Check one file of a cell: the names, the size AND the bytes (review M2). Nothing else is open, side A's archive only.
// Every handle opened here is closed and the close is checked (a failed close is a hard stop).
static const char *io_verify(void *ctx, unsigned cell_no, unsigned mode, const fsmatrix_expect *e, unsigned file,
	uint32_t *rc, uint32_t *val, uint32_t *rc2) {
	fsm_ctx *x = &((fsm_env *)ctx)->x;
	char p[64];
	unsigned nm;
	*rc = *val = *rc2 = 0;
	for (nm = 0; nm < 2; nm++) {
		int should_exist = e->exists[file] && ((nm == 1) == (e->renamed[file] != 0));
		Handle h = 0;
		Result r;
		u64 size = 0;
		const char *out = FSMATRIX_V_OK;
		make_path(p, sizeof(p), cell_no, mode, file, (int)nm);
		r = FSUSER_OpenFile(&h, x->ar_a, fsMakePath(PATH_ASCII, p), FS_OPEN_READ, 0);
		if (R_FAILED(r)) {
			if (should_exist) {
				*rc = (uint32_t)r;
				return "missing";
			}
			continue;
		}
		if (!should_exist) {
			out = "present";   // a name that should not exist is there
		} else {
			r = FSFILE_GetSize(h, &size);
			*val = (uint32_t)size;
			if (R_FAILED(r)) {
				*rc = (uint32_t)r;
				out = "size_unreadable";
			} else if (size != e->size[file] || size > FSMATRIX_MAX_FILE_BYTES) {
				out = "size";
			} else if (size > 0) {
				u8 buf[FSMATRIX_MAX_FILE_BYTES];
				u32 n = 0;
				long off;
				r = FSFILE_Read(h, &n, 0, buf, (u32)size);
				if (R_FAILED(r) || n != (u32)size) {
					*rc = (uint32_t)r;
					out = "read_failed";
				} else if ((off = fsmatrix_expect_check(e, cell_no, mode, file, buf, n)) >= 0) {
					*val = (uint32_t)off;   // the offset of the first wrong byte
					out = "content";
				}
			}
		}
		{
			uint32_t crc = 0;
			if (close_handle(h, 0, &crc, rc2) != FSMATRIX_STEP_OK) {
				*rc = crc;
				return FSMATRIX_V_CLOSE_FAILED;
			}
		}
		if (strcmp(out, FSMATRIX_V_OK) != 0) {
			return out;
		}
	}
	return FSMATRIX_V_OK;
}

// fsmatrix.csv: opened, appended to and closed per write, never held open while a cell runs. The first append to the
// fresh file (the previous one was moved to fsmatrix.csv.prev) writes the header.
static int io_csv_append(void *ctx, const char *text, size_t len) {
	fsm_env *v = ctx;
	FILE *fp = fopen(FSM_CSV_STD, "ab");
	int ok = 1;
	if (fp == NULL) {
		return -1;
	}
	if (!v->csv_started) {
		if (fputs(FSMATRIX_CSV_HEADER, fp) < 0) {
			ok = 0;
		} else {
			v->csv_started = 1;
		}
	}
	if (len > 0 && fwrite(text, 1, len, fp) != len) {
		ok = 0;
	}
	if (fclose(fp) != 0) {
		ok = 0;
	}
	return ok ? 0 : -1;
}

static void io_progress(void *ctx, const char *cell, unsigned mode, unsigned done, unsigned total) {
	(void)ctx;
	printf("%2u/%u %s %s\n", done + 1u, total, cell, fsmatrix_mode_name(mode));
	gfxFlushBuffers();
	gfxSwapBuffers();
}

static void io_setup(fsmatrix_io *io) {
	memset(io, 0, sizeof(*io));
	io->ctx = &g_env;
	io->mode_open = io_mode_open;
	io->mode_close = io_mode_close;
	io->clean_names = io_clean_names;
	io->make_file = io_make_file;
	io->step = io_step;
	io->close_slot = io_close_slot;
	io->verify = io_verify;
	io->remove_file = io_remove_file;
	io->csv_append = io_csv_append;
	io->progress = io_progress;
}

// ---- arming, the previous CSV, stop.txt ----
// Move the previous run's CSV aside (review M5): fsmatrix.csv.prev, an older .prev deleted first. Nothing holds either.
static int rotate_csv(void) {
	struct stat st;
	if (stat(FSM_CSV_STD, &st) != 0) {
		return 0;   // nothing to move
	}
	if (stat(FSM_CSV_PREV_STD, &st) == 0 && unlink(FSM_CSV_PREV_STD) != 0) {
		return -1;
	}
	if (rename(FSM_CSV_STD, FSM_CSV_PREV_STD) != 0) {
		return -1;
	}
	return stat(FSM_CSV_STD, &st) == 0 ? -1 : 0;   // the fresh file must start empty
}

// A stop is persisted (review m5): the probe stays off at later starts, armed or not, until a human deletes stop.txt.
// Best effort: no cell file is touched here.
static void write_stop_txt(unsigned result, const char *where) {
	FILE *fp = fopen(FSM_STOP_STD, "wb");
	if (fp != NULL) {
		(void)fprintf(fp, "fsmatrix stopped: %s at %s\n", fsmatrix_result_name(result), where);
		(void)fprintf(fp, "Check the SD card on a computer (read-only FAT check), then delete this file.\n");
		(void)fclose(fp);
	}
}

// Keep a stop on the screen: the app clears its consoles every frame, so a stop would be gone at once. START goes on
// without the probe; HOME (aptMainLoop false) leaves.
static void hold_stop_screen(void) {
	show("START = go on WITHOUT the probe; HOME = close.", "");
	while (aptMainLoop()) {
		hidScanInput();
		if (hidKeysDown() & KEY_START) {
			break;
		}
		gfxFlushBuffers();
		gfxSwapBuffers();
		gspWaitForVBlank();
	}
}

int fsmatrix_stopped(void) {
	return g_prior || g_result != FSMATRIX_PASS;
}

int fsmatrix_run_if_armed(void) {
	struct stat st;
	fsmatrix_io io;
	int arm_left;
	(void)mkdir(FSM_ROOT_STD, 0777);
	(void)mkdir(FSM_TESTAPP_STD, 0777);
	(void)mkdir(FSM_DIR_STD, 0777);
	if (stat(FSM_STOP_STD, &st) == 0) {
		g_prior = 1;
		show("FSMATRIX: an earlier run STOPPED (stop.txt exists).", "");
		show("The probe is NOT started. Check the card on a computer,", "");
		show("then delete sdmc:/3ds-mcp/fsmatrix/stop.txt.", "");
		hold_stop_screen();
		return 1;
	}
	if (stat(FSM_ARM_STD, &st) != 0) {
		return 0;   // not armed: nothing runs
	}
	// Delete the flag FIRST, so that a crash or a hang cannot run the matrix again at the next start.
	(void)unlink(FSM_ARM_STD);
	arm_left = (stat(FSM_ARM_STD, &st) == 0);
	show("FSMATRIX armed: running. Do NOT power off.", "");
	show("If this screen does not change for 60 s, hold POWER,", "");
	show("then check the card on a computer.", "");
	// A fresh CSV for this run: the previous one is moved aside, whatever this run does.
	io_setup(&io);
	memset(&g_env, 0, sizeof(g_env));
	g_work.where = "";
	if (rotate_csv() != 0 || io_csv_append(&g_env, "", 0) != 0) {
		g_result = FSMATRIX_STOP_CSV;
		g_work.where = "fsmatrix.csv";
	} else if (arm_left) {
		g_result = fsmatrix_end_without_run(&io, &g_work, FSMATRIX_STOP_ARM);
	} else {
		g_result = fsmatrix_run(&io, &g_work);
	}
	if (g_result == FSMATRIX_PASS) {
		show("FSMATRIX pass: the probe may start", "");
		return 0;
	}
	show("FSMATRIX STOP: ", fsmatrix_result_name(g_result));
	show("  at: ", g_work.where != NULL ? g_work.where : "");
	write_stop_txt(g_result, g_work.where != NULL ? g_work.where : "");
	show("The probe is NOT started (stop.txt written).", "");
	hold_stop_screen();
	return 1;
}

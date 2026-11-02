/* See fsmatrix_core.h. Pure C: <stddef.h>, <stdint.h> only. */
#include "fsmatrix_core.h"

#define N FSMATRIX_NONE
#define ST(op, side, slot, file, probe, risky) \
	{ (uint8_t)FSMATRIX_OP_##op, (uint8_t)FSMATRIX_SIDE_##side, (uint8_t)(slot), (uint8_t)(file), (uint8_t)(probe), (uint8_t)(risky) }

/* Side A = the app's own session and archive (the lister, the app that renames into place). Side B = the other party,
 * reached the way the cell's mode says (the closest in-app model of Rosalina is MODE_SESSION2). The probe flags follow
 * the derived rule the checker enforces (a refusable op with another slot open; never a read, write or close); the
 * checker rejects a table whose flags disagree with it. The R-while-W cell is first (H0 asks for it first). */
static const fsmatrix_cell kCells[] = {
	/* ---- per-file cells ---- */
	/* R-while-W: the case Phase 1 meets today (a get of edges.csv while the app holds it). All three modes. */
	{ "f_rw_while", FSMATRIX_KIND_FILE, FSMATRIX_M_ALL, 1, 0, 6, {
		ST(OPEN_W, A, 0, 0, 0, 0), ST(OPEN_R, B, 1, 0, 1, 0), ST(WRITE, A, 0, 0, 0, 0),
		ST(READ, B, 1, 0, 0, 0), ST(CLOSE, B, 1, 0, 0, 0), ST(CLOSE, A, 0, 0, 0, 0) } },
	{ "f_rr", FSMATRIX_KIND_FILE, FSMATRIX_M_SAME, 1, 0, 6, {
		ST(OPEN_R, A, 0, 0, 0, 0), ST(OPEN_R, B, 1, 0, 1, 0), ST(READ, A, 0, 0, 0, 0),
		ST(READ, B, 1, 0, 0, 0), ST(CLOSE, B, 1, 0, 0, 0), ST(CLOSE, A, 0, 0, 0, 0) } },
	{ "f_r_then_w", FSMATRIX_KIND_FILE, FSMATRIX_M_SAME, 1, 0, 7, {
		ST(OPEN_R, A, 0, 0, 0, 0), ST(READ, A, 0, 0, 0, 0), ST(OPEN_W, B, 1, 0, 1, 0),
		ST(WRITE, B, 1, 0, 0, 0), ST(READ, A, 0, 0, 0, 0), ST(CLOSE, B, 1, 0, 0, 0),
		ST(CLOSE, A, 0, 0, 0, 0) } },
	{ "f_w_then_r", FSMATRIX_KIND_FILE, FSMATRIX_M_SAME, 1, 0, 6, {
		ST(OPEN_W, A, 0, 0, 0, 0), ST(WRITE, A, 0, 0, 0, 0), ST(OPEN_R, B, 1, 0, 1, 0),
		ST(READ, B, 1, 0, 0, 0), ST(CLOSE, B, 1, 0, 0, 0), ST(CLOSE, A, 0, 0, 0, 0) } },
	/* Second write-open allowed? No write through it. Risky: after it only closes. */
	{ "f_ww_second", FSMATRIX_KIND_FILE, FSMATRIX_M_SAME, 1, 0, 5, {
		ST(OPEN_W, A, 0, 0, 0, 0), ST(WRITE, A, 0, 0, 0, 0), ST(OPEN_W, B, 1, 0, 1, 1),
		ST(CLOSE, B, 1, 0, 0, 0), ST(CLOSE, A, 0, 0, 0, 0) } },
	/* Delete / rename of a file a READ-ONLY holder has open. Risky: after it only the holder's close. */
	{ "f_del_open_ro", FSMATRIX_KIND_FILE, FSMATRIX_M_SAME, 1, 0, 4, {
		ST(OPEN_R, A, 0, 0, 0, 0), ST(READ, A, 0, 0, 0, 0), ST(DELETE, B, N, 0, 1, 1),
		ST(CLOSE, A, 0, 0, 0, 0) } },
	{ "f_ren_open_ro", FSMATRIX_KIND_FILE, FSMATRIX_M_SAME, 1, 0, 4, {
		ST(OPEN_R, A, 0, 0, 0, 0), ST(READ, A, 0, 0, 0, 0), ST(RENAME, B, N, 0, 1, 1),
		ST(CLOSE, A, 0, 0, 0, 0) } },
	/* ---- directory-level cells: each runs in all three modes ---- */
	{ "d_create_while_list", FSMATRIX_KIND_DIR, FSMATRIX_M_ALL, 3, 0x04, 5, {
		ST(DIR_OPEN, A, 0, N, 0, 0), ST(DIR_READ1, A, 0, N, 0, 0), ST(CREATE, B, N, 2, 1, 0),
		ST(DIR_DRAIN, A, 0, N, 0, 0), ST(DIR_CLOSE, A, 0, N, 0, 0) } },
	{ "d_delete_while_list", FSMATRIX_KIND_DIR, FSMATRIX_M_ALL, 3, 0, 5, {
		ST(DIR_OPEN, A, 0, N, 0, 0), ST(DIR_READ1, A, 0, N, 0, 0), ST(DELETE, B, N, 1, 1, 0),
		ST(DIR_DRAIN, A, 0, N, 0, 0), ST(DIR_CLOSE, A, 0, N, 0, 0) } },
	{ "d_rename_while_list", FSMATRIX_KIND_DIR, FSMATRIX_M_ALL, 3, 0, 5, {
		ST(DIR_OPEN, A, 0, N, 0, 0), ST(DIR_READ1, A, 0, N, 0, 0), ST(RENAME, B, N, 1, 1, 0),
		ST(DIR_DRAIN, A, 0, N, 0, 0), ST(DIR_CLOSE, A, 0, N, 0, 0) } },
	/* The Rosalina model (review M4): the app (A) lists and renames a name into place; the other party (B) opens what it
	 * finds. Here B holds `a` open (read-only) across the rename of `b`, then opens `c`. */
	{ "d_open_other_in_rename", FSMATRIX_KIND_DIR, FSMATRIX_M_ALL, 3, 0, 11, {
		ST(DIR_OPEN, A, 0, N, 0, 0), ST(DIR_READ1, A, 0, N, 0, 0), ST(OPEN_R, B, 1, 0, 1, 0),
		ST(READ, B, 1, 0, 0, 0), ST(RENAME, A, N, 1, 1, 0), ST(OPEN_R, B, 2, 2, 1, 0),
		ST(READ, B, 2, 2, 0, 0), ST(CLOSE, B, 2, 2, 0, 0), ST(CLOSE, B, 1, 0, 0, 0),
		ST(DIR_DRAIN, A, 0, N, 0, 0), ST(DIR_CLOSE, A, 0, N, 0, 0) } },
	/* OpenDirectory while another session lists. */
	{ "d_dir_open_while_list", FSMATRIX_KIND_DIR, FSMATRIX_M_ALL, 1, 0, 7, {
		ST(DIR_OPEN, A, 0, N, 0, 0), ST(DIR_READ1, A, 0, N, 0, 0), ST(DIR_OPEN, B, 1, N, 1, 0),
		ST(DIR_DRAIN, B, 1, N, 0, 0), ST(DIR_CLOSE, B, 1, N, 0, 0), ST(DIR_DRAIN, A, 0, N, 0, 0),
		ST(DIR_CLOSE, A, 0, N, 0, 0) } },
	/* OpenFile-read of a name being renamed into place (review M4): the app (A) renames a file nobody holds open, B opens it. */
	{ "d_open_renamed_in_place", FSMATRIX_KIND_DIR, FSMATRIX_M_ALL, 1, 0, 8, {
		ST(DIR_OPEN, A, 0, N, 0, 0), ST(DIR_READ1, A, 0, N, 0, 0), ST(RENAME, A, N, 0, 1, 0),
		ST(OPEN_R, B, 1, 0, 1, 0), ST(READ, B, 1, 0, 0, 0), ST(CLOSE, B, 1, 0, 0, 0),
		ST(DIR_DRAIN, A, 0, N, 0, 0), ST(DIR_CLOSE, A, 0, N, 0, 0) } },
	/* A stat as Luma makes it (OpenFile-read, then OpenDirectory) of the folder and of a missing name. */
	{ "d_stat_while_list", FSMATRIX_KIND_DIR, FSMATRIX_M_ALL, 3, 0x04, 6, {
		ST(DIR_OPEN, A, 0, N, 0, 0), ST(DIR_READ1, A, 0, N, 0, 0), ST(STAT_FOLDER, B, N, N, 1, 0),
		ST(STAT_MISSING, B, N, 2, 0, 0), ST(DIR_DRAIN, A, 0, N, 0, 0), ST(DIR_CLOSE, A, 0, N, 0, 0) } },
};
#define NCELLS (sizeof(kCells) / sizeof(kCells[0]))

size_t fsmatrix_cell_count(void) {
	return NCELLS;
}

const fsmatrix_cell *fsmatrix_cell_at(size_t index) {
	return index < NCELLS ? &kCells[index] : NULL;
}

size_t fsmatrix_run_count(void) {
	size_t i, n = 0;
	unsigned m;
	for (i = 0; i < NCELLS; i++) {
		for (m = 0; m < FSMATRIX_MODE__COUNT; m++) {
			if ((kCells[i].modes >> m) & 1u) {
				n++;
			}
		}
	}
	return n;
}

/* ---- the checker ---- */
typedef struct {
	uint8_t open, dir, writable, writer, side, file;
} slot_t;
typedef struct {
	uint8_t exists, renamed, nopen, nwopen;
	uint32_t size;
} file_t;

static int is_idchar(char c) {
	return (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_';
}

static int id_ok(const char *id) {
	size_t n = 0;
	if (id == NULL) {
		return 0;
	}
	while (id[n] != '\0') {
		if (!is_idchar(id[n]) || ++n > 24u) {
			return 0;
		}
	}
	return n > 0;
}

static int op_uses_slot(unsigned op) {
	return op == FSMATRIX_OP_OPEN_R || op == FSMATRIX_OP_OPEN_W || op == FSMATRIX_OP_READ ||
		op == FSMATRIX_OP_WRITE || op == FSMATRIX_OP_CLOSE || op == FSMATRIX_OP_DIR_OPEN ||
		op == FSMATRIX_OP_DIR_READ1 || op == FSMATRIX_OP_DIR_DRAIN || op == FSMATRIX_OP_DIR_CLOSE;
}

static int op_uses_file(unsigned op) {
	return op == FSMATRIX_OP_OPEN_R || op == FSMATRIX_OP_OPEN_W || op == FSMATRIX_OP_READ ||
		op == FSMATRIX_OP_WRITE || op == FSMATRIX_OP_CLOSE || op == FSMATRIX_OP_CREATE ||
		op == FSMATRIX_OP_DELETE || op == FSMATRIX_OP_RENAME || op == FSMATRIX_OP_STAT_MISSING;
}

int fsmatrix_op_refusable(unsigned op) {
	return op == FSMATRIX_OP_OPEN_R || op == FSMATRIX_OP_OPEN_W || op == FSMATRIX_OP_DIR_OPEN ||
		op == FSMATRIX_OP_CREATE || op == FSMATRIX_OP_DELETE || op == FSMATRIX_OP_RENAME ||
		op == FSMATRIX_OP_STAT_FOLDER;
}

const char *fsmatrix_validate_ex(const fsmatrix_cell *c, int *bad_step) {
	slot_t sl[FSMATRIX_MAX_SLOTS];
	file_t fl[FSMATRIX_MAX_FILES];
	unsigned i, k, nwriters = 0, nmut = 0, mut_side = 0, after_risky = 0;
	int dummy;
	if (bad_step == NULL) {
		bad_step = &dummy;
	}
	*bad_step = -1;
	if (c == NULL) {
		return "null cell";
	}
	if (!id_ok(c->id)) {
		return "bad cell id";
	}
	if (c->kind > FSMATRIX_KIND_DIR) {
		return "bad kind";
	}
	if (c->modes == 0 || (c->modes & ~FSMATRIX_M_ALL) != 0) {
		return "bad modes";
	}
	if (c->nfiles < 1 || c->nfiles > FSMATRIX_MAX_FILES) {
		return "bad file count";
	}
	if ((c->late_mask & ~((1u << c->nfiles) - 1u)) != 0) {
		return "late_mask names a file that does not exist";
	}
	if (c->nsteps < 1 || c->nsteps > FSMATRIX_MAX_STEPS) {
		return "bad step count";
	}
	for (i = 0; i < FSMATRIX_MAX_SLOTS; i++) {
		sl[i].open = sl[i].dir = sl[i].writable = sl[i].writer = sl[i].side = sl[i].file = 0;
	}
	for (i = 0; i < FSMATRIX_MAX_FILES; i++) {
		int late = (i < c->nfiles) && ((c->late_mask >> i) & 1u);
		fl[i].exists = (uint8_t)((i < c->nfiles) && !late);
		fl[i].renamed = fl[i].nopen = fl[i].nwopen = 0;
		fl[i].size = fl[i].exists ? FSMATRIX_BASE_BYTES : 0u;
	}
	for (i = 0; i < c->nsteps; i++) {
		const fsmatrix_step *s = &c->steps[i];
		unsigned others = 0, want_risky = 0, want_probe, slotted, filed;
		slot_t *own = NULL;
		file_t *f = NULL;
		*bad_step = (int)i;
		if (s->op == FSMATRIX_OP_NONE || s->op >= FSMATRIX_OP__COUNT) {
			return "bad op";
		}
		if (s->side > FSMATRIX_SIDE_B || s->probe > 1u || s->risky > 1u) {
			return "bad side / probe / risky value";
		}
		if (after_risky && s->op != FSMATRIX_OP_CLOSE && s->op != FSMATRIX_OP_DIR_CLOSE) {
			return "I/O after a risky step (only closes may follow)";
		}
		slotted = (unsigned)op_uses_slot(s->op);
		filed = (unsigned)op_uses_file(s->op);
		if (slotted ? (s->slot >= FSMATRIX_MAX_SLOTS) : (s->slot != FSMATRIX_NONE)) {
			return "bad slot field";
		}
		if (filed ? (s->file >= c->nfiles) : (s->file != FSMATRIX_NONE)) {
			return "bad file field";
		}
		if (slotted) {
			own = &sl[s->slot];
		}
		if (filed) {
			f = &fl[s->file];
		}
		for (k = 0; k < FSMATRIX_MAX_SLOTS; k++) {
			if (sl[k].open && &sl[k] != own) {
				others++;
			}
		}
		want_probe = (unsigned)fsmatrix_op_refusable(s->op) && others > 0;
		switch (s->op) {
		case FSMATRIX_OP_OPEN_R:
		case FSMATRIX_OP_OPEN_W:
			if (own->open) {
				return "slot already open";
			}
			if (!f->exists) {
				return "open of a file that does not exist at that point";
			}
			if (s->op == FSMATRIX_OP_OPEN_W && f->nwopen > 0) {
				want_risky = 1;   /* a second write-open */
			}
			own->open = 1;
			own->dir = 0;
			own->writable = (uint8_t)(s->op == FSMATRIX_OP_OPEN_W);
			own->writer = 0;
			own->side = s->side;
			own->file = s->file;
			f->nopen++;
			if (own->writable) {
				f->nwopen++;
			}
			break;
		case FSMATRIX_OP_READ:
		case FSMATRIX_OP_WRITE:
		case FSMATRIX_OP_CLOSE:
			if (!own->open || own->dir) {
				return "file step on a slot that is not an open file";
			}
			if (own->side != s->side || own->file != s->file) {
				return "slot step disagrees with the open (side or file)";
			}
			if (s->op == FSMATRIX_OP_WRITE) {
				if (!own->writable) {
					return "write through a read-only handle";
				}
				if (!own->writer) {
					own->writer = 1;
					if (++nwriters > 1u) {
						return "more than one writing slot";
					}
				}
				f->size += FSMATRIX_APPEND_BYTES;
				if (f->size > FSMATRIX_MAX_FILE_BYTES) {
					return "file would outgrow the one-cluster ceiling";
				}
			} else if (s->op == FSMATRIX_OP_CLOSE) {
				f->nopen--;
				if (own->writable) {
					f->nwopen--;
				}
			}
			break;
		case FSMATRIX_OP_CREATE:
			if (f->exists || !((c->late_mask >> s->file) & 1u)) {
				return "create of a file that is not late or already exists";
			}
			f->exists = 1;
			f->size = 0;
			break;
		case FSMATRIX_OP_DELETE:
		case FSMATRIX_OP_RENAME:
			if (!f->exists) {
				return "delete / rename of a file that does not exist";
			}
			if (s->op == FSMATRIX_OP_RENAME) {
				if (f->renamed) {
					return "file renamed twice";
				}
			}
			if (f->nopen > 0) {
				want_risky = 1;
				if (f->nwopen > 0) {
					return "delete / rename of a file with a write handle open";
				}
			}
			if (s->op == FSMATRIX_OP_DELETE) {
				f->exists = 0;
			} else {
				f->renamed = 1;
			}
			break;
		case FSMATRIX_OP_DIR_OPEN:
			if (own->open) {
				return "slot already open";
			}
			own->open = 1;
			own->dir = 1;
			own->writable = own->writer = 0;
			own->side = s->side;
			own->file = FSMATRIX_NONE;
			break;
		case FSMATRIX_OP_DIR_READ1:
		case FSMATRIX_OP_DIR_DRAIN:
		case FSMATRIX_OP_DIR_CLOSE:
			if (!own->open || !own->dir) {
				return "directory step on a slot that is not an open directory";
			}
			if (own->side != s->side) {
				return "slot step disagrees with the open (side)";
			}
			break;
		case FSMATRIX_OP_STAT_FOLDER:
			break;
		case FSMATRIX_OP_STAT_MISSING:
			if (f->exists) {
				return "stat of a missing name that exists at that point";
			}
			break;
		default:
			return "bad op";
		}
		if (s->op == FSMATRIX_OP_CREATE || s->op == FSMATRIX_OP_DELETE || s->op == FSMATRIX_OP_RENAME) {
			if (nmut > 0 && mut_side != s->side) {
				return "mutations from two sides";
			}
			nmut++;
			mut_side = s->side;
		}
		if (s->risky != want_risky) {
			return "risky flag disagrees with the rule";
		}
		if (s->probe != want_probe) {
			return "probe flag disagrees with the rule";
		}
		if (s->op == FSMATRIX_OP_CLOSE || s->op == FSMATRIX_OP_DIR_CLOSE) {
			own->open = 0;
		}
		if (want_risky) {
			after_risky = 1;
		}
	}
	*bad_step = -1;
	if (nwriters > 0 && nmut > 0) {
		return "a cell that writes also mutates (two writers)";
	}
	for (k = 0; k < FSMATRIX_MAX_SLOTS; k++) {
		if (sl[k].open) {
			return "slot left open at the end";
		}
	}
	return NULL;
}

const char *fsmatrix_validate(const fsmatrix_cell *cell) {
	return fsmatrix_validate_ex(cell, NULL);
}

/* ---- names ---- */
size_t fsmatrix_file_name(char *out, size_t cap, unsigned cell_no, unsigned mode, unsigned file, int renamed) {
	size_t n = 0;
	if (out == NULL || cap == 0) {
		return 0;
	}
	out[0] = '\0';
	if (cell_no > 99u || mode >= FSMATRIX_MODE__COUNT || file >= FSMATRIX_MAX_FILES || cap < (renamed ? 8u : 7u)) {
		return 0;
	}
	out[n++] = 'c';
	out[n++] = (char)('0' + cell_no / 10u);
	out[n++] = (char)('0' + cell_no % 10u);
	out[n++] = 'm';
	out[n++] = (char)('0' + mode);
	out[n++] = (char)('a' + file);
	if (renamed) {
		out[n++] = 'r';
	}
	out[n] = '\0';
	return n;
}

/* ---- expected state ---- */
void fsmatrix_expect_init(fsmatrix_expect *e, const fsmatrix_cell *cell) {
	unsigned i;
	for (i = 0; i < FSMATRIX_MAX_FILES; i++) {
		int live = cell != NULL && i < cell->nfiles && !((cell->late_mask >> i) & 1u);
		e->exists[i] = (uint8_t)live;
		e->renamed[i] = 0;
		e->patterned[i] = (uint8_t)live;
		e->size[i] = live ? FSMATRIX_BASE_BYTES : 0u;
	}
}

void fsmatrix_expect_apply(fsmatrix_expect *e, const fsmatrix_step *step) {
	if (step->file >= FSMATRIX_MAX_FILES) {
		return;
	}
	switch (step->op) {
	case FSMATRIX_OP_WRITE:
		e->size[step->file] += FSMATRIX_APPEND_BYTES;
		break;
	case FSMATRIX_OP_CREATE:
		e->exists[step->file] = 1;
		e->patterned[step->file] = 0;
		e->size[step->file] = 0;
		break;
	case FSMATRIX_OP_DELETE:
		e->exists[step->file] = 0;
		break;
	case FSMATRIX_OP_RENAME:
		e->renamed[step->file] = 1;
		break;
	default:
		break;
	}
}

/* ---- known contents ---- */
void fsmatrix_pattern(uint8_t out[FSMATRIX_BASE_BYTES], unsigned cell_no, unsigned mode, unsigned file) {
	static const char tail[] = "-fsmatrix-";
	char name[8];
	unsigned i;
	for (i = 0; i < FSMATRIX_BASE_BYTES; i++) {
		out[i] = (uint8_t)'?';
	}
	if (fsmatrix_file_name(name, sizeof(name), cell_no, mode, file, 0) != 6u) {
		return;
	}
	for (i = 0; i < 6u; i++) {
		out[i] = (uint8_t)name[i];
	}
	for (i = 0; i < 10u; i++) {
		out[6u + i] = (uint8_t)tail[i];
	}
}

uint8_t fsmatrix_expect_byte(const fsmatrix_expect *e, unsigned cell_no, unsigned mode, unsigned file, uint32_t offset) {
	if (e != NULL && file < FSMATRIX_MAX_FILES && e->patterned[file] && offset < FSMATRIX_BASE_BYTES) {
		uint8_t pat[FSMATRIX_BASE_BYTES];
		fsmatrix_pattern(pat, cell_no, mode, file);
		return pat[offset];
	}
	return (uint8_t)FSMATRIX_WRITE_BYTE;
}

long fsmatrix_expect_check(const fsmatrix_expect *e, unsigned cell_no, unsigned mode, unsigned file,
	const uint8_t *got, size_t n) {
	size_t i, want;
	if (e == NULL || got == NULL || file >= FSMATRIX_MAX_FILES) {
		return 0;
	}
	want = e->size[file];
	for (i = 0; i < n && i < want; i++) {
		if (got[i] != fsmatrix_expect_byte(e, cell_no, mode, file, (uint32_t)i)) {
			return (long)i;
		}
	}
	return n == want ? -1L : (long)i;
}

/* ---- verdicts ---- */
const char *fsmatrix_verdict(const fsmatrix_cell *cell, const uint8_t *step_results) {
	unsigned i, ran = 0, refused = 0;
	if (cell == NULL || step_results == NULL) {
		return "none";
	}
	for (i = 0; i < cell->nsteps && i < FSMATRIX_MAX_STEPS; i++) {
		if (!cell->steps[i].probe) {
			continue;
		}
		if (step_results[i] == FSMATRIX_RES_FAIL) {
			refused = 1;
		} else if (step_results[i] == FSMATRIX_RES_OK) {
			ran = 1;
		}
	}
	return refused ? "refused" : (ran ? "allowed" : "none");
}

const char *fsmatrix_result_name(unsigned result) {
	static const char *const names[FSMATRIX_RESULT__COUNT] = {
		"pass", "stop_unexpected", "stop_size", "stop_dir_refused", "stop_arm", "stop_csv", "stop_close", "stop_mode"
	};
	return result < FSMATRIX_RESULT__COUNT ? names[result] : "?";
}

/* ---- CSV ---- */
const char *fsmatrix_op_name(unsigned op) {
	static const char *const names[FSMATRIX_OP__COUNT] = {
		"none", "open_r", "open_w", "read", "write", "close", "create", "delete", "rename",
		"dir_open", "dir_read1", "dir_drain", "dir_close", "stat_folder", "stat_missing"
	};
	return op < FSMATRIX_OP__COUNT ? names[op] : "?";
}

const char *fsmatrix_mode_name(unsigned mode) {
	static const char *const names[FSMATRIX_MODE__COUNT] = { "same", "two_archives", "session2" };
	return mode < FSMATRIX_MODE__COUNT ? names[mode] : "?";
}

typedef struct {
	char *p;
	size_t cap, len;
	int ok;
} buf_t;

static void put_ch(buf_t *b, char c) {
	if (b->len + 1u < b->cap) {
		b->p[b->len] = c;
	} else {
		b->ok = 0;
	}
	b->len++;
}

static void put_str(buf_t *b, const char *s) {
	if (s == NULL) {
		b->ok = 0;
		return;
	}
	if (*s == '\0') {
		b->ok = 0;   /* an empty field would shift the columns */
		return;
	}
	for (; *s != '\0'; s++) {
		if (!is_idchar(*s)) {
			b->ok = 0;
			return;
		}
		put_ch(b, *s);
	}
}

static void put_dec(buf_t *b, uint32_t v, int negative) {
	char tmp[11];
	unsigned n = 0;
	if (negative) {
		put_ch(b, '-');
	}
	do {
		tmp[n++] = (char)('0' + v % 10u);
		v /= 10u;
	} while (v != 0 && n < sizeof(tmp));
	while (n > 0) {
		put_ch(b, tmp[--n]);
	}
}

static void put_hex8(buf_t *b, uint32_t v) {
	int sh;
	put_ch(b, '0');
	put_ch(b, 'x');
	for (sh = 28; sh >= 0; sh -= 4) {
		put_ch(b, "0123456789abcdef"[(v >> sh) & 0xFu]);
	}
}

size_t fsmatrix_csv_row(char *out, size_t cap, const fsmatrix_row *row) {
	buf_t b;
	if (out == NULL || cap == 0) {
		return 0;
	}
	out[0] = '\0';
	if (row == NULL || row->mode >= FSMATRIX_MODE__COUNT) {
		return 0;
	}
	b.p = out;
	b.cap = cap;
	b.len = 0;
	b.ok = 1;
	put_str(&b, row->cell);
	put_ch(&b, ',');
	put_str(&b, fsmatrix_mode_name(row->mode));
	put_ch(&b, ',');
	put_dec(&b, row->step < 0 ? (uint32_t)(-(row->step + 1)) + 1u : (uint32_t)row->step, row->step < 0);
	put_ch(&b, ',');
	put_str(&b, row->op);
	put_ch(&b, ',');
	put_hex8(&b, row->rc);
	put_ch(&b, ',');
	put_dec(&b, row->val, 0);
	put_ch(&b, ',');
	put_str(&b, row->outcome);
	put_ch(&b, '\n');
	if (!b.ok || b.len + 1u > cap) {
		out[0] = '\0';
		return 0;
	}
	out[b.len] = '\0';
	return b.len;
}

/* ---- the engine ---- */
static int str_eq(const char *a, const char *b) {
	while (*a != '\0' && *a == *b) {
		a++;
		b++;
	}
	return *a == *b;
}

static int is_close_op(unsigned op) {
	return op == FSMATRIX_OP_CLOSE || op == FSMATRIX_OP_DIR_CLOSE;
}

static int is_open_op(unsigned op) {
	return op == FSMATRIX_OP_OPEN_R || op == FSMATRIX_OP_OPEN_W || op == FSMATRIX_OP_DIR_OPEN;
}

static void flush_rows(const fsmatrix_io *io, fsmatrix_work *w) {
	if (w->rlen > 0) {
		if (io->csv_append == NULL || io->csv_append(io->ctx, w->rows, w->rlen) != 0) {
			w->csv_bad = 1;
		}
		w->rlen = 0;
	}
}

/* may_flush = 0 inside a cell: a row that does not fit is dropped and csv_bad is set (the buffer holds a whole run, so
 * this cannot happen for the table; review m2). */
static void put_row(const fsmatrix_io *io, fsmatrix_work *w, int may_flush, const char *cell, unsigned mode, int step,
	const char *op, uint32_t rc, uint32_t val, const char *outcome) {
	char line[FSMATRIX_ROW_MAX];
	fsmatrix_row r;
	size_t n, i;
	r.cell = cell;
	r.mode = mode;
	r.step = step;
	r.op = op;
	r.rc = rc;
	r.val = val;
	r.outcome = outcome;
	n = fsmatrix_csv_row(line, sizeof(line), &r);
	if (n == 0) {
		w->csv_bad = 1;   /* a field the formatter refuses: cannot happen for the table's own text */
		return;
	}
	if (w->rlen + n > sizeof(w->rows)) {
		if (!may_flush) {
			w->csv_bad = 1;
			return;
		}
		flush_rows(io, w);
	}
	for (i = 0; i < n; i++) {
		w->rows[w->rlen + i] = line[i];
	}
	w->rlen += n;
}

/* A close that failed: its own row, then the svcCloseHandle row that followed it (review B1: record both codes). */
static void close_failed_rows(const fsmatrix_io *io, fsmatrix_work *w, const char *cell, unsigned mode, int step,
	const char *op, uint32_t rc, uint32_t rc2) {
	put_row(io, w, 0, cell, mode, step, op, rc, 0, "close_failed");
	put_row(io, w, 0, cell, mode, step, "svc_close", rc2, 0, rc2 == 0u ? "ok" : "fail");
}

/* The slots still open, in the order they were opened (review m1: they close newest first). */
typedef struct {
	uint8_t slot[FSMATRIX_MAX_SLOTS];
	uint8_t dir[FSMATRIX_MAX_SLOTS];
	unsigned n;
} order_t;

static void order_push(order_t *o, unsigned slot, int dir) {
	if (o->n < FSMATRIX_MAX_SLOTS) {
		o->slot[o->n] = (uint8_t)slot;
		o->dir[o->n] = (uint8_t)dir;
		o->n++;
	}
}

static void order_remove(order_t *o, unsigned slot) {
	unsigned i, k = 0;
	for (i = 0; i < o->n; i++) {
		if (o->slot[i] != slot) {
			o->slot[k] = o->slot[i];
			o->dir[k] = o->dir[i];
			k++;
		}
	}
	o->n = k;
}

/* Check every file of a run. Returns PASS, STOP_SIZE (something differs; every file is still recorded) or STOP_CLOSE. */
static unsigned verify_run(const fsmatrix_io *io, fsmatrix_work *w, const fsmatrix_cell *c, unsigned cell_no,
	unsigned mode, const fsmatrix_expect *e, const char *op, int may_flush) {
	unsigned f, stop = FSMATRIX_PASS;
	for (f = 0; f < c->nfiles; f++) {
		uint32_t rc = 0, val = 0, rc2 = 0;
		const char *out = io->verify(io->ctx, cell_no, mode, e, f, &rc, &val, &rc2);
		put_row(io, w, may_flush, c->id, mode, -2, op, rc, val, out);
		if (str_eq(out, FSMATRIX_V_CLOSE_FAILED)) {
			put_row(io, w, may_flush, c->id, mode, -2, "svc_close", rc2, 0, rc2 == 0u ? "ok" : "fail");
			return FSMATRIX_STOP_CLOSE;
		}
		if (!str_eq(out, FSMATRIX_V_OK)) {
			stop = FSMATRIX_STOP_SIZE;
		}
	}
	return stop;
}

/* One cell in one mode. Returns PASS or a stop; *dir_refused is set when a directory-level cell was refused. Every cell
 * that reaches its begin row ends with exactly one sum row unless the process hangs. */
static unsigned run_cell(const fsmatrix_io *io, fsmatrix_work *w, unsigned cell_no, const fsmatrix_cell *c,
	unsigned mode, int *dir_refused) {
	fsmatrix_expect e;
	uint8_t res[FSMATRIX_MAX_STEPS];
	order_t ord;
	unsigned i, stop = FSMATRIX_PASS, hard = 0, risky_seen = 0;
	uint32_t rc = 0, val = 0, rc2 = 0;
	const char *verdict = "none";
	int r;

	ord.n = 0;
	for (i = 0; i < FSMATRIX_MAX_STEPS; i++) {
		res[i] = FSMATRIX_RES_NOT_EXECUTED;
	}
	/* The begin row is flushed first: a hang inside the cell leaves it as the last line of fsmatrix.csv. */
	put_row(io, w, 1, c->id, mode, -1, "begin", 0, 0, "start");
	flush_rows(io, w);
	if (io->mode_open(io->ctx, mode, &rc) != 0) {
		put_row(io, w, 0, c->id, mode, -1, "mode", rc, 0, "open_failed");
		put_row(io, w, 0, c->id, mode, -1, "sum", 0, 0, fsmatrix_result_name(FSMATRIX_STOP_MODE));
		return FSMATRIX_STOP_MODE;
	}
	/* Setup: nothing is open. Stale names go, then each file is created and given its known pattern. */
	io->clean_names(io->ctx, cell_no, mode, c->nfiles);
	fsmatrix_expect_init(&e, c);
	for (i = 0; i < c->nfiles && stop == FSMATRIX_PASS; i++) {
		if ((c->late_mask >> i) & 1u) {
			continue;
		}
		r = io->make_file(io->ctx, cell_no, mode, i, &rc, &rc2);
		if (r == FSMATRIX_STEP_OK) {
			continue;
		}
		if (r == FSMATRIX_STEP_CLOSE_FAILED) {
			put_row(io, w, 0, c->id, mode, -1, "setup", rc, i, "close_failed");
			put_row(io, w, 0, c->id, mode, -1, "svc_close", rc2, i, rc2 == 0u ? "ok" : "fail");
			hard = 1;
			stop = FSMATRIX_STOP_CLOSE;
		} else {
			put_row(io, w, 0, c->id, mode, -1, "setup", rc, i, "create_failed");
			stop = FSMATRIX_STOP_UNEXPECTED;
		}
	}
	for (i = 0; i < c->nsteps && stop == FSMATRIX_PASS; i++) {
		const fsmatrix_step *s = &c->steps[i];
		const char *opn = fsmatrix_op_name(s->op);
		rc = val = rc2 = 0;
		if (risky_seen && !is_close_op(s->op)) {
			put_row(io, w, 0, c->id, mode, (int)i, opn, 0, 0, "skip");   /* never reached: the table forbids it */
			continue;
		}
		r = io->step(io->ctx, s, cell_no, mode, &e, &rc, &val, &rc2);
		if (r == FSMATRIX_STEP_SKIPPED) {
			put_row(io, w, 0, c->id, mode, (int)i, opn, 0, 0, "skip");
			continue;
		}
		if (r == FSMATRIX_STEP_CLOSE_FAILED || (is_close_op(s->op) && r != FSMATRIX_STEP_OK)) {
			close_failed_rows(io, w, c->id, mode, (int)i, opn, rc, rc2);
			if (s->slot < FSMATRIX_MAX_SLOTS) {
				order_remove(&ord, s->slot);   /* dropped by the executor: it is not closed again */
			}
			hard = 1;
			stop = FSMATRIX_STOP_CLOSE;
			break;
		}
		res[i] = (uint8_t)(r == FSMATRIX_STEP_OK ? FSMATRIX_RES_OK : FSMATRIX_RES_FAIL);
		put_row(io, w, 0, c->id, mode, (int)i, opn, rc, val, r == FSMATRIX_STEP_OK ? "ok" : (r == FSMATRIX_STEP_ANOMALY ? "unexpected" : "fail"));
		if (s->op == FSMATRIX_OP_STAT_FOLDER || s->op == FSMATRIX_OP_STAT_MISSING) {
			put_row(io, w, 0, c->id, mode, (int)i, "stat_dir", rc2, 0, rc2 == 0u ? "ok" : "fail");
		}
		if (r == FSMATRIX_STEP_OK) {
			fsmatrix_expect_apply(&e, s);
			if (is_open_op(s->op) && s->slot < FSMATRIX_MAX_SLOTS) {
				order_push(&ord, s->slot, s->op == FSMATRIX_OP_DIR_OPEN);
			} else if (is_close_op(s->op) && s->slot < FSMATRIX_MAX_SLOTS) {
				order_remove(&ord, s->slot);
			}
		}
		if (s->risky) {
			risky_seen = 1;   /* allowed or refused: only closes may follow */
		}
		if (r == FSMATRIX_STEP_ANOMALY || (r != FSMATRIX_STEP_OK && !s->probe)) {
			stop = FSMATRIX_STOP_UNEXPECTED;   /* a step that has to succeed did not */
		}
	}
	/* Close whatever is still open, newest first, and do nothing else: this is the "no further I/O" exit. */
	if (ord.n > 0 && stop == FSMATRIX_PASS) {
		stop = FSMATRIX_STOP_UNEXPECTED;   /* the table left a slot open: cannot happen, and never passes */
	}
	while (ord.n > 0) {
		unsigned slot = ord.slot[ord.n - 1u];
		int dir = ord.dir[ord.n - 1u];
		ord.n--;
		r = io->close_slot(io->ctx, slot, &rc, &rc2);
		if (r == FSMATRIX_STEP_OK) {
			put_row(io, w, 0, c->id, mode, -3, dir ? "dir_close" : "close", rc, 0, "ok");
		} else {
			close_failed_rows(io, w, c->id, mode, -3, dir ? "dir_close" : "close", rc, rc2);
			hard = 1;
			stop = FSMATRIX_STOP_CLOSE;
		}
	}
	if (stop == FSMATRIX_PASS) {
		unsigned v = verify_run(io, w, c, cell_no, mode, &e, "verify", 0);
		if (v != FSMATRIX_PASS) {
			stop = v;
			hard = (v == FSMATRIX_STOP_CLOSE);
		}
	}
	if (!hard) {
		io->mode_close(io->ctx);
	}
	if (stop == FSMATRIX_PASS) {
		verdict = fsmatrix_verdict(c, res);
		if (c->kind == FSMATRIX_KIND_DIR && str_eq(verdict, "refused")) {
			*dir_refused = 1;   /* a measurement; the matrix goes on, then ends as a stop */
		}
		if (w->npassed < FSMATRIX_MAX_RUNS) {
			w->passed[w->npassed].cell_no = cell_no;
			w->passed[w->npassed].mode = mode;
			w->passed[w->npassed].e = e;
			w->npassed++;
		}
	}
	put_row(io, w, 0, c->id, mode, -1, "sum", 0, 0, stop == FSMATRIX_PASS ? verdict : fsmatrix_result_name(stop));
	return stop;
}

static unsigned finish(const fsmatrix_io *io, fsmatrix_work *w, unsigned result, const char *where) {
	w->result = result;
	w->where = where;
	put_row(io, w, 1, "matrix", FSMATRIX_MODE_SAME, -1, "end", 0, w->npassed, fsmatrix_result_name(result));
	flush_rows(io, w);
	return result;
}

static void work_init(fsmatrix_work *w) {
	w->rlen = 0;
	w->csv_bad = 0;
	w->npassed = 0;
	w->result = FSMATRIX_PASS;
	w->where = "";
}

unsigned fsmatrix_end_without_run(const fsmatrix_io *io, fsmatrix_work *w, unsigned result) {
	work_init(w);
	put_row(io, w, 1, "matrix", FSMATRIX_MODE_SAME, -1, "begin", 0, (uint32_t)fsmatrix_run_count(), "armed");
	return finish(io, w, result, "");
}

/* After the whole matrix: re-open every file of every passed run once and check it again (names, sizes, bytes). */
static unsigned final_pass(const fsmatrix_io *io, fsmatrix_work *w) {
	unsigned i, stop = FSMATRIX_PASS, hard = 0;
	uint32_t rc = 0;
	if (w->npassed == 0) {
		return FSMATRIX_PASS;
	}
	if (io->mode_open(io->ctx, FSMATRIX_MODE_SAME, &rc) != 0) {
		put_row(io, w, 1, "matrix", FSMATRIX_MODE_SAME, -1, "mode", rc, 0, "open_failed");
		return FSMATRIX_STOP_MODE;
	}
	for (i = 0; i < w->npassed && !hard; i++) {
		const fsmatrix_cell *c = fsmatrix_cell_at(w->passed[i].cell_no);
		unsigned v = verify_run(io, w, c, w->passed[i].cell_no, w->passed[i].mode, &w->passed[i].e, "final", 1);
		if (v == FSMATRIX_STOP_CLOSE) {
			hard = 1;
			stop = v;
		} else if (v != FSMATRIX_PASS) {
			stop = v;
		}
	}
	if (!hard) {
		io->mode_close(io->ctx);
	}
	return stop;
}

unsigned fsmatrix_run(const fsmatrix_io *io, fsmatrix_work *w) {
	size_t ci, n = fsmatrix_cell_count();
	unsigned mode, stop, done = 0, i, f, total = (unsigned)fsmatrix_run_count();
	int dir_refused = 0;
	const char *where = "";
	work_init(w);
	if (total > FSMATRIX_MAX_RUNS) {
		return finish(io, w, FSMATRIX_STOP_UNEXPECTED, "table");   /* the final pass could not keep every run */
	}
	put_row(io, w, 1, "matrix", FSMATRIX_MODE_SAME, -1, "begin", 0, total, "armed");
	flush_rows(io, w);
	for (ci = 0; ci < n; ci++) {
		const fsmatrix_cell *c = fsmatrix_cell_at(ci);
		for (mode = 0; mode < FSMATRIX_MODE__COUNT; mode++) {
			int refused = 0;
			if (!((c->modes >> mode) & 1u)) {
				continue;
			}
			if (io->progress != NULL) {
				io->progress(io->ctx, c->id, mode, done, total);
			}
			done++;
			stop = run_cell(io, w, (unsigned)ci, c, mode, &refused);
			flush_rows(io, w);   /* between cells only: no handle is open here */
			if (stop == FSMATRIX_PASS && w->csv_bad) {
				stop = FSMATRIX_STOP_CSV;
			}
			if (stop != FSMATRIX_PASS) {
				return finish(io, w, stop, c->id);
			}
			if (refused && where[0] == '\0') {
				where = c->id;
			}
			dir_refused |= refused;
		}
	}
	stop = final_pass(io, w);
	flush_rows(io, w);
	if (stop != FSMATRIX_PASS) {
		return finish(io, w, stop, "final pass");
	}
	for (i = 0; i < w->npassed; i++) {   /* clean-up: only here, after everything verified */
		const fsmatrix_cell *c = fsmatrix_cell_at(w->passed[i].cell_no);
		for (f = 0; f < c->nfiles; f++) {
			io->remove_file(io->ctx, w->passed[i].cell_no, w->passed[i].mode, f);
		}
	}
	if (dir_refused) {
		return finish(io, w, FSMATRIX_STOP_DIR_REFUSED, where);
	}
	return finish(io, w, w->csv_bad ? FSMATRIX_STOP_CSV : FSMATRIX_PASS, "");
}

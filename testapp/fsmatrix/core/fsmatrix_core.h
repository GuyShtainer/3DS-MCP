/* Pure-C core of the PM0 file-system sharing matrix (Phase 3 plan v3, section 11 and 12.2).
 * No libctru; only <stddef.h> and <stdint.h>, so it builds on the host.
 *
 * What lives here: the TABLE of cells (data, no I/O), the checker that holds the table to the
 * no-corruption rule (review 2 B3), the expected-state tracker, the file-name builder and the
 * CSV formatter. The calls that touch the file system live in ../ctr/.
 *
 * The no-corruption rule, as the checker enforces it on every cell:
 *   1. At most one writer. At most one slot ever writes, a cell that writes mutates nothing
 *      (no create / delete / rename), and every mutation of a cell comes from one side.
 *   2. A second write-open of a file, and a delete or rename of a file that has an open handle,
 *      are the RISKY steps. They are marked risky, the holders of the file are read-only, and
 *      once a risky step has run only CLOSE steps follow, whatever its outcome: no read, write
 *      or other I/O after an allowed delete / rename / second write-open.
 *   3. Every write-open is an append-style open: there is no truncate step and no create-write.
 *   4. Files are tiny (FSMATRIX_BASE_BYTES, plus FSMATRIX_APPEND_BYTES per write), so one cluster.
 *   5. A step is a PROBE (its failure is a measurement, "refused") exactly when it is an open / create / delete /
 *      rename (a REFUSABLE op) and another slot is open while it runs. Every other step must succeed, or the matrix
 *      stops: a read, write or directory read through a handle that opened, a stat that opened what it must not,
 *      and every CLOSE. A close is never a measurement (review of lane T, B1).
 *   6. A failed close is a hard stop: the executor drops the handle (svcCloseHandle), the matrix runs nothing else
 *      that touches a cell file (no later cell, no verify, no clean-up), and only closes the other open slots,
 *      newest first.
 *
 * The same file also holds the ENGINE (fsmatrix_run): the whole matrix as a state machine over an `fsmatrix_io`
 * of callbacks, so that the stop policy and the CSV text are host-tested with a fake file system. The libctru side
 * (../ctr) only implements the callbacks.
 */
#ifndef FSMATRIX_CORE_H
#define FSMATRIX_CORE_H

#include <stddef.h>
#include <stdint.h>

#define FSMATRIX_MAX_STEPS 16u
#define FSMATRIX_MAX_FILES 4u
#define FSMATRIX_MAX_SLOTS 4u
#define FSMATRIX_BASE_BYTES 16u      /* size of each file the setup creates */
#define FSMATRIX_APPEND_BYTES 16u    /* bytes one WRITE step appends */
#define FSMATRIX_MAX_FILE_BYTES 64u  /* hard ceiling: far below one cluster (512 B at the smallest) */
#define FSMATRIX_MAX_RUNS 48u        /* cells x modes the engine keeps expectations for */
#define FSMATRIX_WRITE_BYTE 'W'      /* what every WRITE step appends */
#define FSMATRIX_NONE 0xFFu          /* "no slot" / "no file" in a step */

typedef enum {
	FSMATRIX_OP_NONE = 0,
	FSMATRIX_OP_OPEN_R,       /* open file for read into a slot */
	FSMATRIX_OP_OPEN_W,       /* open file for write (no create, no truncate: appends) */
	FSMATRIX_OP_READ,         /* read the slot's file from offset 0 */
	FSMATRIX_OP_WRITE,        /* append FSMATRIX_APPEND_BYTES through a write slot */
	FSMATRIX_OP_CLOSE,        /* close a file slot */
	FSMATRIX_OP_CREATE,       /* create a late (not set up) file, size 0 */
	FSMATRIX_OP_DELETE,
	FSMATRIX_OP_RENAME,       /* to the file's alternate name */
	FSMATRIX_OP_DIR_OPEN,     /* open the matrix folder for listing into a slot */
	FSMATRIX_OP_DIR_READ1,    /* read one entry */
	FSMATRIX_OP_DIR_DRAIN,    /* read the rest */
	FSMATRIX_OP_DIR_CLOSE,
	FSMATRIX_OP_STAT_FOLDER,  /* as Luma stats: open the folder as a file (fails), then as a directory */
	FSMATRIX_OP_STAT_MISSING, /* the same for a name that does not exist; "ok" = both opens fail */
	FSMATRIX_OP__COUNT
} fsmatrix_op;

typedef enum { FSMATRIX_SIDE_A = 0, FSMATRIX_SIDE_B = 1 } fsmatrix_side;

/* How side B reaches the file system. Side A always uses the app's own session and archive. */
typedef enum {
	FSMATRIX_MODE_SAME = 0,       /* side B uses side A's archive handle */
	FSMATRIX_MODE_TWO_ARCHIVES,   /* side B opens its own SDMC archive on the same session */
	FSMATRIX_MODE_SESSION2,       /* side B uses a second fs:USER session and its own archive */
	FSMATRIX_MODE__COUNT
} fsmatrix_mode;
#define FSMATRIX_M_SAME (1u << FSMATRIX_MODE_SAME)
#define FSMATRIX_M_TWO (1u << FSMATRIX_MODE_TWO_ARCHIVES)
#define FSMATRIX_M_SESS2 (1u << FSMATRIX_MODE_SESSION2)
#define FSMATRIX_M_ALL (FSMATRIX_M_SAME | FSMATRIX_M_TWO | FSMATRIX_M_SESS2)

typedef enum { FSMATRIX_KIND_FILE = 0, FSMATRIX_KIND_DIR = 1 } fsmatrix_kind;

typedef struct {
	uint8_t op;      /* fsmatrix_op */
	uint8_t side;    /* fsmatrix_side that issues it */
	uint8_t slot;    /* handle slot, or FSMATRIX_NONE */
	uint8_t file;    /* file index (a=0..), or FSMATRIX_NONE; also set on READ/WRITE/CLOSE of a file slot */
	uint8_t probe;   /* 1 = failure is a measurement ("refused"): a refusable op while another slot is open; derived rule, checked */
	uint8_t risky;   /* 1 = second write-open / delete / rename of a file with an open handle */
} fsmatrix_step;

typedef struct {
	const char *id;        /* [a-z0-9_]{1,24}: appears in the CSV and in file names' cell number only */
	uint8_t kind;          /* fsmatrix_kind: a DIR cell counts as "directory-level" */
	uint8_t modes;         /* FSMATRIX_M_* bitmask */
	uint8_t nfiles;        /* files a, b, ... (index 0..nfiles-1) */
	uint8_t late_mask;     /* bit i = file i is NOT created by the setup (a CREATE step makes it, or it stays missing) */
	uint8_t nsteps;
	fsmatrix_step steps[FSMATRIX_MAX_STEPS];
} fsmatrix_cell;

/* ---- the table ---- */
size_t fsmatrix_cell_count(void);
const fsmatrix_cell *fsmatrix_cell_at(size_t index);   /* NULL when out of range */
/* Cells x modes = executions. */
size_t fsmatrix_run_count(void);

/* 1 for the ops whose failure can be a sharing answer (open file / open directory / create / delete / rename /
 * the directory part of a stat); 0 for everything else, which must succeed. */
int fsmatrix_op_refusable(unsigned op);

/* NULL when the cell obeys the rule above; else a short static reason. Never reads out of range. */
const char *fsmatrix_validate(const fsmatrix_cell *cell);
/* The same, and *bad_step (when not NULL) gets the index of the offending step, or -1 for a whole-cell fault. */
const char *fsmatrix_validate_ex(const fsmatrix_cell *cell, int *bad_step);

/* ---- names ---- */
/* "c07m1a" (cell 7, mode 1, file a); with `renamed`, "c07m1ar". Returns the length, 0 on a bad argument or a
 * buffer too small (then out[0] = 0 when cap > 0). Cells and modes are numbered from 0. */
size_t fsmatrix_file_name(char *out, size_t cap, unsigned cell_no, unsigned mode, unsigned file, int renamed);

/* ---- expected state of a cell's files after the steps that succeeded ---- */
typedef struct {
	uint8_t exists[FSMATRIX_MAX_FILES];
	uint8_t renamed[FSMATRIX_MAX_FILES];   /* the file now carries its alternate name */
	uint8_t patterned[FSMATRIX_MAX_FILES]; /* the setup wrote the known pattern into the first FSMATRIX_BASE_BYTES */
	uint32_t size[FSMATRIX_MAX_FILES];
} fsmatrix_expect;

void fsmatrix_expect_init(fsmatrix_expect *e, const fsmatrix_cell *cell);
/* Call only for a step that succeeded. */
void fsmatrix_expect_apply(fsmatrix_expect *e, const fsmatrix_step *step);

/* ---- known contents (review M2): the bytes a file must hold ---- */
/* The first FSMATRIX_BASE_BYTES of a set-up file: its own name ("c07m1a"), then "-fsmatrix-". The setup writes it
 * through ONE handle while nothing else is open; every WRITE step appends FSMATRIX_APPEND_BYTES of FSMATRIX_WRITE_BYTE. */
void fsmatrix_pattern(uint8_t out[FSMATRIX_BASE_BYTES], unsigned cell_no, unsigned mode, unsigned file);
/* The byte `file` must hold at `offset` (given the writes that succeeded). */
uint8_t fsmatrix_expect_byte(const fsmatrix_expect *e, unsigned cell_no, unsigned mode, unsigned file, uint32_t offset);
/* -1 when got[0..n) is exactly the expected content of `file`; else the offset of the first byte that differs, or the
 * shorter length when one side is shorter. */
long fsmatrix_expect_check(const fsmatrix_expect *e, unsigned cell_no, unsigned mode, unsigned file,
	const uint8_t *got, size_t n);

/* ---- verdicts ---- */
typedef enum { FSMATRIX_RES_NOT_EXECUTED = 0, FSMATRIX_RES_OK = 1, FSMATRIX_RES_FAIL = 2 } fsmatrix_step_result;
/* "none" (no probe step ran), "allowed" (every probe that ran succeeded) or "refused" (a probe failed). */
const char *fsmatrix_verdict(const fsmatrix_cell *cell, const uint8_t *step_results);

typedef enum {
	FSMATRIX_PASS = 0,
	FSMATRIX_STOP_UNEXPECTED,    /* a non-probe step failed */
	FSMATRIX_STOP_SIZE,          /* a size or an existence differs from the expected state */
	FSMATRIX_STOP_DIR_REFUSED,   /* a directory-level cell was refused: PM1 does not run, the design goes back to review */
	FSMATRIX_STOP_ARM,           /* arm.txt could not be deleted: the matrix does not run */
	FSMATRIX_STOP_CSV,           /* fsmatrix.csv could not be moved aside or written */
	FSMATRIX_STOP_CLOSE,         /* a close failed (any handle, any step): no clean-up, nothing more touches the cell files */
	FSMATRIX_STOP_MODE,          /* a mode (an archive or the second fs:USER session) could not be set up */
	FSMATRIX_RESULT__COUNT
} fsmatrix_result;
const char *fsmatrix_result_name(unsigned result);

/* ---- CSV: cell,mode,step,op,rc,val,outcome (the contract is ../CSV.md) ---- */
#define FSMATRIX_CSV_HEADER "cell,mode,step,op,rc,val,outcome\n"
typedef struct {
	const char *cell;      /* [a-z0-9_]+ */
	unsigned mode;         /* fsmatrix_mode */
	int step;              /* step index; -1 a run / cell level row; -2 a verify or final row; -3 a close after a stop */
	const char *op;        /* [a-z0-9_]+ */
	uint32_t rc;           /* the libctru Result, 0 for success or not applicable */
	uint32_t val;          /* bytes read / entries listed / size seen */
	const char *outcome;   /* [a-z0-9_]+ */
} fsmatrix_row;

const char *fsmatrix_op_name(unsigned op);        /* "?" when out of range */
const char *fsmatrix_mode_name(unsigned mode);    /* "?" when out of range */
/* Writes one line ending in "\n" and a NUL; returns its length without the NUL, or 0 (nothing written beyond
 * out[0] = 0) when a field has a character outside [a-z0-9_] or the buffer is too small. */
size_t fsmatrix_csv_row(char *out, size_t cap, const fsmatrix_row *row);


/* ---- the engine ---- */
/* What a step callback returns. */
#define FSMATRIX_STEP_OK 1
#define FSMATRIX_STEP_FAILED 0           /* the op failed: a refusal when the step is a probe, else a stop */
#define FSMATRIX_STEP_SKIPPED (-1)       /* its slot never opened: nothing was issued */
#define FSMATRIX_STEP_CLOSE_FAILED (-2)  /* a close failed and the handle was dropped (svcCloseHandle): hard stop */
#define FSMATRIX_STEP_ANOMALY (-3)       /* an open succeeded that must not (a stat of a folder / a missing name): a stop */

/* Outcome words a verify callback returns (they are CSV outcomes). */
#define FSMATRIX_V_OK "ok"
#define FSMATRIX_V_CLOSE_FAILED "close_failed"   /* a hard stop; every other word except "ok" is stop_size */

typedef struct fsmatrix_io {
	void *ctx;
	/* Set up side B's way of reaching the file system (and side A's archive). 0 ready; else *rc = the failing call. */
	int (*mode_open)(void *ctx, unsigned mode, uint32_t *rc);
	void (*mode_close)(void *ctx);
	/* Nothing is open: delete the stale names (both spellings) of the cell's files; errors are ignored. */
	void (*clean_names)(void *ctx, unsigned cell_no, unsigned mode, unsigned nfiles);
	/* Create one file of FSMATRIX_BASE_BYTES holding fsmatrix_pattern, through ONE handle closed (and checked) before it
	 * returns. FSMATRIX_STEP_OK, _FAILED (*rc), or _CLOSE_FAILED (*rc, and *rc2 = svcCloseHandle's result). */
	int (*make_file)(void *ctx, unsigned cell_no, unsigned mode, unsigned file, uint32_t *rc, uint32_t *rc2);
	/* One step. Fills *rc (the call's Result), *val (bytes / entries / flags) and, for a close that failed or a stat, *rc2. */
	int (*step)(void *ctx, const fsmatrix_step *s, unsigned cell_no, unsigned mode, const fsmatrix_expect *e,
		uint32_t *rc, uint32_t *val, uint32_t *rc2);
	/* Close one still-open slot after a stop. FSMATRIX_STEP_OK or _CLOSE_FAILED (handle dropped, *rc2 = svc result). */
	int (*close_slot)(void *ctx, unsigned slot, uint32_t *rc, uint32_t *rc2);
	/* Check one file of a cell against the expected state (names, size AND the bytes: review M2); returns an outcome word
	 * (FSMATRIX_V_OK, FSMATRIX_V_CLOSE_FAILED, "missing", "present", "size", "size_unreadable", "read_failed", "content"). */
	const char *(*verify)(void *ctx, unsigned cell_no, unsigned mode, const fsmatrix_expect *e, unsigned file,
		uint32_t *rc, uint32_t *val, uint32_t *rc2);
	/* Delete both spellings of one file; errors are ignored. Only called after everything verified. */
	void (*remove_file)(void *ctx, unsigned cell_no, unsigned mode, unsigned file);
	/* Append text to fsmatrix.csv; 0 ok. The engine calls it only when no cell is running. */
	int (*csv_append)(void *ctx, const char *text, size_t len);
	/* May be NULL: "run `done` of `total` is starting". */
	void (*progress)(void *ctx, const char *cell, unsigned mode, unsigned done, unsigned total);
} fsmatrix_io;

/* The longest CSV line (with its newline) and the most rows one run can write: 1 begin + 1 setup/mode + 16 steps + 1
 * second-code row + 2 x 4 close rows + 4 verify + 1 sum, rounded up. The row buffer holds a whole run, so the
 * engine never flushes inside a cell (review m2). */
#define FSMATRIX_ROW_MAX 96u
#define FSMATRIX_RUN_ROWS_MAX 36u
#define FSMATRIX_ROWS_CAP 4096u
typedef char fsmatrix_rows_hold_a_run[(FSMATRIX_RUN_ROWS_MAX * FSMATRIX_ROW_MAX <= FSMATRIX_ROWS_CAP) ? 1 : -1];

typedef struct {
	unsigned cell_no, mode;
	fsmatrix_expect e;
} fsmatrix_passed;

/* The engine's memory; the caller zeroes nothing, fsmatrix_run / fsmatrix_end_without_run initialise it. */
typedef struct {
	char rows[FSMATRIX_ROWS_CAP];
	size_t rlen;
	int csv_bad;                      /* a row was dropped or a csv_append failed */
	unsigned npassed;                 /* runs that passed (cell x mode) */
	fsmatrix_passed passed[FSMATRIX_MAX_RUNS];
	unsigned result;                  /* fsmatrix_result */
	const char *where;                /* the cell id (or "final pass") that stopped the matrix; "" when it passed */
} fsmatrix_work;

/* The whole matrix: begin row, every cell in its modes, the final pass, the clean-up, the end row. Returns the result
 * (also in w->result). On any stop the clean-up is skipped; on STOP_CLOSE nothing touches a cell file after the close. */
unsigned fsmatrix_run(const fsmatrix_io *io, fsmatrix_work *w);
/* Only the begin and end rows (the matrix could not run: STOP_ARM, STOP_CSV). */
unsigned fsmatrix_end_without_run(const fsmatrix_io *io, fsmatrix_work *w, unsigned result);

#endif

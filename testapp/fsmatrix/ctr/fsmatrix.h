/* The PM0 matrix, libctru side (the matrix-only build FSMATRIX=1 and the debug build MCPPROBE=1). See
 * ../core/fsmatrix_core.h for the rule and ../CSV.md for the file it writes. */
#ifndef FSMATRIX_H
#define FSMATRIX_H

/* Runs the matrix once if sdmc:/3ds-mcp/fsmatrix/arm.txt exists: it deletes arm.txt FIRST (so a crash cannot re-run
 * the matrix), moves the previous sdmc:/3ds-mcp/testapp/fsmatrix.csv to fsmatrix.csv.prev, runs every cell in its
 * modes under the no-corruption rule, closes every handle, and writes a fresh fsmatrix.csv (opened and closed per
 * write, never held open). Console must be initialised: it prints its progress and any stop on the current console.
 * On a stop it also writes sdmc:/3ds-mcp/fsmatrix/stop.txt and holds the stop on the screen until START or HOME.
 * If stop.txt exists at start nothing runs (armed or not) and the probe stays off. Returns 0 when it did not run or
 * passed, 1 when it stopped. Without arm.txt it only creates the empty folders (/3ds-mcp, /3ds-mcp/testapp,
 * /3ds-mcp/fsmatrix). */
int fsmatrix_run_if_armed(void);

/* 1 once a stop has happened in this run (or stop.txt existed): the probe must not be initialised or started. */
int fsmatrix_stopped(void);

#endif

# fsmatrix.csv: the PM0 result file (frozen contract between lane T and lane R)

The test app writes it; `tools/phase3_rows.py` (lane R) reads it. Lane T's formatter
(`core/fsmatrix_core.c`, `fsmatrix_csv_row`) is the one definition; the files in `golden/` are what it and the
engine produce, and `tests/test_fsmatrix_core.py` and the host test (`make -C core test`) fail if they drift.
Lane R's parser must read every golden file.

## Where

| Path | What |
|---|---|
| `sdmc:/3ds-mcp/testapp/fsmatrix.csv` | this run's result. It is in the manifest's `logs`. |
| `sdmc:/3ds-mcp/testapp/fsmatrix.csv.prev` | the previous run's file (moved aside at arming; an older `.prev` is deleted first). Ignore it. |
| `sdmc:/3ds-mcp/fsmatrix/arm.txt` | the flag lane R writes (the folder must exist; the app also makes it at every start). The app deletes it first. |
| `sdmc:/3ds-mcp/fsmatrix/stop.txt` | written by the app on any stop. While it exists the app runs no matrix and starts no probe. Delete it by hand after the card has been checked. R must not arm while it exists. |
| `sdmc:/3ds-mcp/fsmatrix/c<NN>m<M><a-d>[r]` | the cell files (<= 64 bytes each). Deleted after a clean run; kept after a stop. |

`fsmatrix.csv` is opened, appended to and closed per write, never held open while a cell runs. Read it only after the
app has closed it (a `hello` answered, or the app closed). One run = one file: every file starts with the header and a
`matrix,same,-1,begin` row.

## Format

Header, written once: `cell,mode,step,op,rc,val,outcome`. One row per line, `\n` line ends, no quoting (no field can
hold a comma, a space or a quote).

| Column | Type | Meaning |
|---|---|---|
| `cell` | `[a-z0-9_]+` | a cell id, or `matrix` for the run-level rows |
| `mode` | `same` `two_archives` `session2` | how side B reached the file system (`same` = the same archive handle, `two_archives` = a second SDMC archive on the same session, `session2` = a second `fs:USER` session: the closest in-app model of Rosalina). Run-level `matrix` rows say `same` as a placeholder. |
| `step` | integer | `>= 0` a step of the cell's table; `-1` a run-level or cell-level row; `-2` a verify or final row; `-3` a close made after a stop |
| `op` | `[a-z0-9_]+` | see below |
| `rc` | `0x%08x` | the libctru `Result` of the call; `0x00000000` for success or not applicable. Hex of the raw 32 bits. |
| `val` | decimal | bytes read / written, entries listed, the size seen, the file index, a flag word; see the rows |
| `outcome` | `[a-z0-9_]+` | see below |

The cell kind comes from the id prefix: `f_` = a per-file cell, `d_` = a directory-level cell. R must use the prefix
(not the mode) to tell a directory-level refusal from a per-file one.

## Rows, in the order the app writes them

| Row | `cell,mode,step,op` | `val` | `outcome` |
|---|---|---|---|
| run begins | `matrix,same,-1,begin` | the number of runs planned (30) | `armed` |
| a cell run begins (flushed to the card at once) | `<cell>,<mode>,-1,begin` | 0 | `start` |
| the mode cannot be set up | `<cell>,<mode>,-1,mode` (`rc` = the failing call) | 0 | `open_failed` |
| a file of the cell cannot be set up | `<cell>,<mode>,-1,setup` (`rc`) | the file index | `create_failed`, or `close_failed` (then an `svc_close` row, same step -1) |
| a step | `<cell>,<mode>,<n>,<op>` | bytes / entries / flags | `ok`, `fail`, `skip` (its slot never opened), `unexpected` (a stat opened what it must not), `close_failed` |
| the second code of a step | `<cell>,<mode>,<n>,svc_close` (after `close_failed`) or `stat_dir` (after `stat_folder` / `stat_missing`) | 0 | `ok` or `fail` (the call's own result is in `rc`) |
| a close after a stop | `<cell>,<mode>,-3,close` or `dir_close` | 0 | `ok` or `close_failed` (then `svc_close`) |
| a verify of one file | `<cell>,<mode>,-2,verify` | the size seen; for `content` the offset of the first wrong byte | see below |
| the cell's verdict | `<cell>,<mode>,-1,sum` | 0 | `none` `allowed` `refused`, or `stop_unexpected` `stop_size` `stop_close` `stop_mode` |
| a re-check of one file after all cells | `<cell>,<mode>,-2,final` | as `verify` | as `verify` |
| the final pass cannot open its mode | `matrix,same,-1,mode` (`rc`) | 0 | `open_failed` |
| run ends | `matrix,same,-1,end` | the number of runs that passed | `pass`, or one of the stops below |

Step ops: `open_r open_w read write close create delete rename dir_open dir_read1 dir_drain dir_close stat_folder
stat_missing` (a stat's `rc` is the file-open result, its `stat_dir` row carries the directory-open result), plus
`svc_close` and `stat_dir` as second-code rows.

Verify / final outcomes: `ok`, `missing` (a file that should exist did not open), `present` (a name that should not
exist opened), `size`, `size_unreadable`, `read_failed`, `content` (the bytes are not the known pattern), `close_failed`.
The expected bytes are the file's own name plus `-fsmatrix-` (16 bytes) and 16 bytes of `W` per write that succeeded.

## Verdicts, stops, and how to read them

* `sum` verdicts: `allowed` (every probe step that ran succeeded), `refused` (a probe step failed: an open / create /
  delete / rename / directory open that was refused while another handle was open), `none` (no probe step ran).
  A refusal is the open or mutate step failing with the handle count and the size unchanged; the card-fault result
  classes (media corrupted, not formatted) are **not** pinned from a source yet, so read the raw `rc` of every
  `refused`. A failed read, write, directory read or close is never a refusal: it is a stop.
* `R-while-W` (H0, `f_rw_while`): its `session2` row is the Rosalina model; all three rows must be `allowed` for
  `live_read_ok`. Caveat for every result: `session2` is the same process ID as the app, so if the FS keys sharing by
  process, "allowed" here does not prove that Rosalina's read is safe.
* End outcomes (`matrix,same,-1,end`): `pass`; `stop_unexpected` (a step that has to succeed failed, or a setup
  failed); `stop_size` (a verify or the final pass found a wrong name, size or byte); `stop_dir_refused` (the matrix ran
  to the end and cleaned up, but a `d_` cell was `refused`: PM1 does not run, the design goes back to review);
  `stop_arm` (arm.txt could not be deleted; only a `begin` and an `end` row); `stop_csv` (the CSV could not be moved
  aside or written; usually no file); `stop_close` (a close failed: nothing touched a cell file afterwards, no
  clean-up, and the app told Guy to check the card on the Mac); `stop_mode` (a mode could not be set up, e.g. the
  second `fs:USER` session: PM1 does not run).
* The cell that stopped is the one whose `sum` row carries the `stop_*` outcome; a stop in the final pass has no such
  row (look for a `final` row that is not `ok`, or the `matrix,same,-1,mode` row).
* Every cell that gets as far as its `begin` row writes exactly one `sum` row, unless the process hangs.
* **A hang** shows as a `<cell>,<mode>,-1,begin,...,start` row with no later `sum` for that cell and mode, and a file
  with no `matrix,same,-1,end` row. The `begin` row is flushed before the cell's first call, so it is the last line. A
  file with every `begin` matched by a `sum` but no `end` row hung (or lost power) in the final pass or the clean-up.
  The app tells the user to hold POWER after 60 s of no change; the card must then be checked on a computer.
* A file that ends in the middle of a run (no `end` row) is never a pass.
* `not_run` is retired (a mode that cannot be set up is a stop now); a parser should still treat an unknown outcome as a
  problem, not as a pass.

## Examples

`golden/fsmatrix-clean.csv` is a full passing run (two probe steps were refused on purpose, with synthetic `rc`
values `0xdead....`), `fsmatrix-stop.csv` a `stop_unexpected`, `fsmatrix-stop-close.csv` a `stop_close`,
`fsmatrix-stop-mode.csv` a `stop_mode`, `fsmatrix-stop-dir.csv` a `stop_dir_refused`, `fsmatrix-stop-size.csv` a
`stop_size`. They are produced by the engine against a fake file system (`core/test_fsmatrix_core.c`); regenerate with
`make -C core regen` after a deliberate change of the format, and say so in the commit.

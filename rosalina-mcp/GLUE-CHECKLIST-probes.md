# GLUE-CHECKLIST-probes: `src/glue/mcp_probe.c` (debug builds only)

One line per handle, allocation and result code of the probe code. "Where" is the function that closes, frees or checks it.
Written by lane "probes" (G0 2026-11-18, M1s-2). The Opus review starts here.

## Handles

| Handle | Opened in | Closed / freed in | Notes |
|---|---|---|---|
| AM service session (`amInit`) | `am_enter` | `am_leave` (`amExit`), called on every path of `am_run` and `McpProbe_AmAfterBoot`; `g_am.open` guards it | an `amInit` failure leaves `open` false: no exit owed |
| CIA install handle, part 1 / 3 (`AM_StartCiaInstall`) | `am_start` | consumed by `AM_CancelCIAInstall` in `am_cancel` (the call moves the handle) | part 1 cancels after a failed write too; part 3 cancels `h1` and `h2` when their start succeeded |
| CIA install handle, part 2 | `am_start` | consumed by `AM_FinishCiaInstall` (moved) or, after a failed write, by `am_cancel` | a failed finish cannot be cancelled: the handle was moved into the call. The pending title it leaves is removed by `am-after-boot` (`AM_DeletePendingTitle`). Differs from the plan's "a failed write or finish cancels": reported in the hand-back |
| CIA file `IFile` (`am_load_cia`) | `sd_open` | `IFile_Close` before the tid compare, every path | |
| CIA file `IFile` (`am_write_cia`) | `sd_open` | `IFile_Close` after the loop, every path (an open that failed leaves a zeroed file, closing it is harmless) | |
| 4962 listener socket (`nl_listener`) | `nl_accept` | `socClose(lfd)` right after the accept or the timeout; `nl_listener` closes it itself on a bind/listen failure | one per connection |
| 4962 client socket | `nl_accept` (`socAccept`) | `socClose(cfd)` in `nl_run` (every path after a good accept) and in `nl_gate` | |
| NL file `IFile` (`probe-nl.bin`) | `nl_run` (`sd_open`) | `IFile_Close` in `nl_run`, only if the open succeeded | |
| Second `soc:U` session (`g_nl.h2`) | `nl_sess2_open` (`srvGetServiceHandle`, blocking policy set true for the call and left true, Rosalina's default) | `nl_sess2_close` (`svcCloseHandle`), called after the runs of step d and not reached only if the open failed (handle 0) | no second `SOCU_Initialize`: the session is used only for the receive IPC |
| Receiver thread handle | `nl_spawn_recv` (`MyThread_Create` into a sub slot) | `nl_join_recv`: closed only on a wait result of exactly 0; otherwise the slot is marked leaked, the handle kept and `g_nl_leaked` set: the arena then stays mapped (`arena kept: receiver leaked`), `g_server_hold` stays set and a later net-levers run is refused (review B1) | same rule as `run_limited` |
| Probe thread handle | `McpProbe_Start` | closed at the next `McpProbe_Start` before the new create | |
| Server thread handle | `server_start` | `server_reap`: closed when the thread ended (wait result 0), then `g_server_up` is cleared so `server_start` can start it again (G0 rev3) | a still-running thread is left alone |
| `miniSocInit` reference (`g_soc_ref`) | `net_up` | `net_down` (once), called by the server thread when it ends, and by `server_start` if the thread could not be created | `net-levers` calls `net_up` and does not take a second reference (the flag) |
| `cdc:CHK` session of `loudness` and `route` (`SsCtx.cdc`, set h1b-setsense) | `ss_open_codec` (`srvGetServiceHandle`, blocking policy set true for the call, Rosalina's default) | `ss_close` (`svcCloseHandle`), after the plan and also when the originals could not be read | the probe's own session, never libctru's shared one; a failed open leaves 0 and writes nothing |

## Allocations (memory maps)

| Allocation | Made in | Freed in | Notes |
|---|---|---|---|
| 512 KB arena at 0x0E000000 (or 256 KB fallback), `svcControlMemoryEx` | `nl_map_arena` (result checked, `out == addr` checked, floor check against `HOLD_FLOOR` first) | `nl_unmap_arena` (`MEMOP_FREE`, result logged) at the end of `McpProbe_NetLevers`, only if the map succeeded and no receiver leaked | the `hold` probe uses the same address: run one or the other, not both held at once |
| Hold blocks (H0-11), 3 maps | `hold_map` (floor check, result checked) | `hold_release` | unchanged; `HOLD_FLOOR` is now 8 MB |
| Static buffers (log, io, scratch, stacks, `g_am`, `g_nl`, `g_nls`) | none: static | none | `_Static_asserts` keep them inside the 112 KB dummy (`PROBE_STATICS`, `PROBE_MISC`) |

## Result codes

| Call | Where its result is checked |
|---|---|
| `amInit` | `am_enter`: logged, failure ends the probe, no AM call made |
| `AM_GetPendingTitleList`, `AM_GetTicketCount`, `AM_GetTicketList`, `AM_GetTitleCount`, `AM_GetTitleList` | `am_find_pending`, `am_find_ticket`, `am_find_installed`: each result is returned and logged by `am_reads` (`pend_res`, `tk_res`, `tkl_res`, `tl_res`); a failed read gives -1 (not 0) for its flag; `am_refused` refuses on any failed read. `am_find_ticket` returns `AM_ERR_SCAN` (0xFFFF0004, log `ticket scan incomplete`) with found -1 when the scan ends before `total` tickets are read (review S1) |
| `AM_StartCiaInstall` | `am_start`: logged with `invalid_state`; part 1 stops on a failure (`am_stop`), part 2 returns it, part 3 uses the code as the measurement |
| `FSFILE_Write` to the install | `am_write_cia`: result and short write both end the loop; the caller logs `bytes` |
| `AM_CancelCIAInstall` | `am_cancel`: logged; part 1 stops on a failure; parts 2 and 3 log and go on |
| `AM_FinishCiaInstall` | `am_install_full`: logged, returned to `am_part2` (`result install=`) |
| `AM_QueryAvailableExternalTitleDatabase` | `am_install_full`: logged (`res`, `available`) |
| `AM_DeleteTicket`, `AM_DeleteTitle`, `AM_DeletePendingTitle` | `am_part1`, `am_part2`, `McpProbe_AmAfterBoot`: each result is logged in its own line, followed by a new reads line. `am-after-boot` with the title installed (first read `installed == 1`) logs `boot step=refused installed=1` and deletes neither the title nor its ticket; the ticket goes only when `installed == 0` in the same pass; the pending title may go (review B2) |
| `IFile_*` on the CIA | `am_load_cia`, `am_write_cia`, `am_read_at` (a short read is `AM_ERR_SHORT`) |
| `srvGetServiceHandle("soc:U")` | `nl_sess2_open`: logged; a failure skips step d's runs and logs "the lever is dead" |
| `svcSendSyncRequest` (second session recv) | `soc2_recv`: a non-zero result is returned as the error; `nl_recv` records it in `g_nl.err`; the static-buffer words are restored on every path |
| `socSetsockopt` (RCVBUF, SNDBUF), `socFcntl` | `nl_client_opts`: logged (`rcvbuf_res`, `sndbuf_res`, `setfl`, `nonblock_bit`); on the second session a read-back `nonblock_bit=0` refuses the run (`nl_run`: `failed code=0xFFFF0011`) (review B1) |
| `socSocket`, `socBind`, `socListen`, `socAccept` | `nl_listener`, `nl_accept`: failure logged, step run reported `failed accept=` and the next run goes on |
| `IFile_Write` (arena half) | `nl_write_half`: failure and short write stop the writer (`g_nls.res`), logged as `write_res` |
| `IFile_SetSize`, `IFile_Flush` | `nl_run` (`failed open=... setsize=...`), `nl_run_go` (`flush=`, `flush_ms=`; not in the rate) |
| `svcControlMemoryEx` (arena) | `nl_map_arena`, `nl_unmap_arena`: logged |
| `svcGetSystemInfo(0x10001, 0..2)` | `nl_clock_read`: the first failure is kept in `res`; step c is skipped when the read fails |
| `svcKernelSetState(10, 3)` / restore | `nl_clock_boost`, `nl_clock_restore`: logged; step c is skipped if the boost fails; the restore is skipped (logged) if an app started; `triple_equal` compares the saved and the restored triple |
| `MyThread_Create` (receiver) | `nl_spawn_recv`: a failure frees nothing (slot unchanged), the run reports `NL_ERR_SLOT` |
| `svcWaitSynchronization` (receiver join) | `nl_join_recv`: only 0 frees the slot |
| `svcWaitSynchronization` (server reap) | `server_reap`: only 0 ends the thread |
| `srvGetServiceHandle("cdc:CHK")` | `ss_open_codec`: logged (`open res=`), a failure ends the probe |
| `cdc:CHK` ReadRegisters2 / WriteRegisters2 (`svcSendSyncRequest` and the reply's code) | `ss_cdc` returns the first failure; `ss_read` counts it (`calls failed=`), `ss_write` logs it (`call res=`); a failed original read writes nothing, a failed write ends the phases and the restore still runs (`sense_hold_run`) |

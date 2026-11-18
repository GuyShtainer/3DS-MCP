# Glue checklist (M1s-2)

One line per handle, allocation and result code of `src/glue/`. Format: what, where made, where it is closed, freed or
checked. "Process life" means it lives until Luma ends the module; nothing frees it.

## Handles

| Handle | Made | Closed |
|---|---|---|
| work event (`g_work_event`) | `Mcp_Init` (mcp_main.c), `svcCreateEvent` ONESHOT; failure leaves the link off | Process life (one per boot) |
| `mcp_work` thread handle | `Mcp_Init`, `MyThread_Create` | Process life; the thread ends by return when the stop flag is set |
| `mcp_net` thread handle | `McpNet_Start` (mcp_net.c) | `MyThread_Join` in `McpNet_Start` (restart) or `McpNet_Join` (pre-termination); a failed join leaves it for the next call |
| listening socket (`g_listen`) | `listen_try` | `close_fd` on every exit of the serve loop and in `teardown`; a failed step closes it at once |
| accepted sockets (`g_fd[i]`) | `accept_one` then `admit` | `close_conn` (session closed by the core, Wi-Fi loss, stop) and `close_all_conns`; a refused or non-blocking-failed socket is closed in `admit` |
| soc:U session (`miniSocInit`) | `McpNet_ThreadMain`, after `McpMem_SocFloorOk` | `miniSocExit` in `teardown` (refcounted; pre-termination then unlocks the state as stock does) |
| SD file handles (`g_file[]`, 8 slots) | `plat_fs_open` | `plat_fs_close`; every open in mcp_work.c and mcp_plat.c is paired with a close on all paths |
| directory handle (`g_dir.h`) | `plat_fs_list` | `dir_cache_close` on end of listing, on a read error, on a different folder, and before delete or rename |
| archive handles | `sd_open_archive` | `FSUSER_CloseArchive` on the same call path, success or failure |
| PS service (`psInit`) | `plat_random` | `psExit` in the same call |
| `FSUSER_OpenFileDirectly` handles | `kind_of` | `FSFILE_Close` in the same call |
| `FSUSER_OpenDirectory` handle in `kind_of` | `kind_of` | `FSDIR_Close` in the same call |
| LightLocks (`g_lock` in mcp_plat.c and mcp_mem.c) | `McpPlat_Init`, `McpMem_Init` (from `Mcp_Init`, before any thread of ours) | Never closed (no kernel object) |

## Allocations

| Allocation | Made | Freed |
|---|---|---|
| job arena, 0x0E000000, 512 KB | `McpMem_Take` (mcp_mem.c); the slice's only user is the debug hold | `McpMem_Give` (debug toggle), `McpMem_GiveAll` in `teardown` |
| stream output arena, 0x0E100000, 64 KB | `McpMem_Take`, debug hold only in this slice | `McpMem_Give`, `McpMem_GiveAll` |
| stream snapshot arena, 0x0E180000, 384 KB | `McpMem_Take`, debug hold only in this slice | `McpMem_Give`, `McpMem_GiveAll` |
| shot arena, 0x0E200000, up to 1,075,200 B | `plat_arena_take` (the core, per shot, never while the menu is open) | `plat_arena_give` (the core ends every shot), `McpMem_GiveAll` as the last guard |
| mapping that landed at the wrong address | `McpMem_Take` | freed in the same call (`MEMOP_FREE`) |
| arena whose free was refused | `McpMem_Give` | keeps its size, so the address is never taken twice; the next `McpMem_Give` retries |
| static buffers (stacks, sessions, `CmdCtx`, journal) | link time | none; sized in `stack-entries.txt` and checked by `stack_sum.py` |
| the soc block (0x60000 bytes, inside miniSocInit) | `miniSocInit` | `miniSocExit` |

## Result codes

| Call | Checked in |
|---|---|
| `svcCreateEvent`, `MyThread_Create` (work) | `Mcp_Init`: a failure leaves state OFF and the page's A ignored (`g_work_made`) |
| `svcSignalEvent` | ignored on purpose (`McpMain_RequestStart`, `Mcp_OnPreTerm`): every wait has a timeout |
| `svcWaitSynchronization` (work event) | ignored on purpose: a timeout is the normal wake |
| `MyThread_Create` (net) | `McpNet_Start` returns it; `start_link` sets START_FAILED with the code |
| `MyThread_Join` | `McpNet_Start` (returns the error), `McpNet_Join` (returns it; `Mcp_OnPreTerm` goes on either way, Luma is ending) |
| `miniSocInit` | `McpNet_ThreadMain`: failure shows "waiting for Wi-Fi" with the code and retries after 1 s |
| `socGethostid` | `wifi_up`: 0 means no Wi-Fi |
| `socSocket`, `socBind`, `socListen` | `listen_try`: the step number (1 socket, 2 non-blocking, 3 bind, 4 listen) is the page's code; the socket is closed |
| `socFcntl` (GETFL, SETFL, read back) | `make_nonblocking`; a socket whose bit did not set is closed and counted in `McpNet_BadSockets` |
| `socSetsockopt` (REUSEADDR) | ignored on purpose (an option only) |
| `socAccept` | `accept_one`: a negative value means nothing taken (poll said readable first) |
| `socPoll` | `plat_net_send`, `plat_net_recv`, `serve_step`: negative or ERR/HUP/NVAL ends the connection or the listen |
| `socSend`, `socRecv` | `plat_net_send` (negative = PLAT_E_IO), `plat_net_recv` (0 = PLAT_E_CLOSED, negative = PLAT_E_IO) |
| `socClose` | ignored on purpose (nothing more can be done) |
| `miniSocExit` | ignored on purpose in `teardown` |
| `svcControlMemoryEx` | `McpMem_Take` (address and result both checked), `McpMem_Give` (refused free keeps the size) |
| `svcFlushDataCacheRange` | no result; the range is checked first (`shot_range_ok`) in `plat_scr_flush` |
| `svcCustomBackdoor` | `plat_scr_copy`: failure is PLAT_E_IO |
| `FSUSER_*`, `FSFILE_*`, `FSDIR_*` | `map_res` in mcp_plat.c: exists, not found, card full, else PLAT_E_IO; no code is hard-coded in the core |
| `FSFILE_Write` short count | `plat_fs_write`: a short write is PLAT_E_IO |
| `FSFILE_Flush` in `plat_fs_close` | its result is returned if the close itself was fine |
| `PS_GenerateRandomBytes` | `plat_random`: failure is PLAT_E_IO |
| `epoch_next`, `plat_key_write` | write to a `.tmp`, flush, close, delete the old name, rename; any failure returns a PLAT_E_* and the old file is kept or absent, never half (the key's RAM copy changes only after the SD copy is durable) |
| `journal_load`, `fsseq_recover` | return values are read for effect only: the core reports what it left undone for the next start (`FsSeqReport`) |
| `cmd_worker_step` | the loop ends when it returns 0 |
| `session_open` (2 = full) | `admit`: evicts the oldest pre-AUTH session and asks once more; any other non-zero closes the socket |
| `session_pump` (non-zero) | `pump_all`: `close_conn` |
| `plat_arm`, `plat_disarm`, `plat_stop_link`, `plat_reboot`, `plat_net_release`, `plat_running_title` | answer PLAT_E_NOSYS in this slice (the core already maps it to UNSUPPORTED or a cancelled reboot) |

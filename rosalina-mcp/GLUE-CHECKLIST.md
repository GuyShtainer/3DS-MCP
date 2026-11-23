# Glue checklist (M1s-2, updated M2-2)

One line per handle, allocation and result code of `src/glue/`. Format: what, where made, where it is closed, freed or
checked. "Process life" means it lives until Luma ends the module; nothing frees it.

## Handles

| Handle | Made | Closed |
|---|---|---|
| work event (`g_work_event`) | `Mcp_Init` (mcp_main.c), `svcCreateEvent` ONESHOT; failure leaves the link off | Process life (one per boot) |
| `mcp_work` thread handle | `Mcp_Init`, `MyThread_Create` | Process life; the thread ends by return when the stop flag is set |
| `mcp_net` thread handle | `McpNet_Start` (mcp_net.c) | `join_handle` (mcp_net.c) in `McpNet_Start` (restart) or `McpNet_Join` (pre-termination): it waits itself and closes only when the wait returns 0, so a timed-out join keeps the handle and `g_created` for the next call (Luma's `MyThread_Join` would close it on a timeout; it is not used) |
| net wake event (`g_wake`) | `McpNet_Start`, once, `svcCreateEvent` ONESHOT; failure makes Start return it | Process life (never closed: `McpNet_Wake` from `Mcp_OnPreTerm` may run at any time, so no handle is ever stale). Signalled by `McpNet_Wake`; the serve loop waits on it for 5 ms (clients) or 50 ms (idle) after a `socPoll` of timeout 0 |
| listening socket (`g_listen`) | `listen_try` | `close_fd` on every exit of the serve loop and in `teardown`; a failed step closes it at once |
| accepted sockets (`g_fd[i]`) | `accept_one` then `admit` | `close_conn` (session closed by the core, Wi-Fi loss, stop) and `close_all_conns`; a refused or non-blocking-failed socket is closed in `admit` |
| soc:U session (`miniSocInit`) | `McpNet_ThreadMain`, after `McpMem_SocFloorOk` | `miniSocExit` in `teardown` (refcounted; at pre-termination the stock forced unlock has already run, see "P5 order") |
| SD file handles (`g_file[]`, 8 slots) | `plat_fs_open` | `plat_fs_close`; every open in mcp_work.c and mcp_plat.c is paired with a close on all paths |
| directory handle (`g_dir.h`) | `plat_fs_list` | `dir_cache_close` on end of listing, on a read error, on a different folder, and before delete or rename |
| archive handles | `sd_open_archive` | `FSUSER_CloseArchive` on the same call path, success or failure |
| PS service (`psInit`) | `ps_random` (mcp_plat.c; `plat_random` and `McpPlat_RandomPrime`) | `psExit` in the same call |
| `/3ds-mcp/link/starting` (boot marker) | `decide_and_mark` (mcp_main.c), `plat_fs_open` CREATE then `plat_fs_close` at once; only when the decision is RUN | `marker_delete`: 10 s after the later of its create call returning and the link being up (`McpMain_MarkerTick`), at once on a failed start (`McpMain_StartEnded`), or by the page's A (`McpMain_PrepareStart`). A cut leaves it: that is the escape (PLAN 3.3 E2) |
| `/3ds-mcp/link/boot.log` | `McpBoot_Log` (mcp_boot.c): open, one append, close per line; mcp_work only | Closed in the same call. Reset at each boot by `McpBoot_Reset` (delete); capped at 16384 bytes, past which lines stop |
| `/3ds-mcp`, `/3ds-mcp/link`, `/luma`, `/luma/mcp` | `McpBoot_MakeFolders` (boot) and `start_link`; `plat_fs_mkdir`, exists is fine | Never removed |
| `/luma/mcp/mcp.ini` read | `load_ini` (mcp_main.c): `plat_fs_open` READ, one read into `g_ini_buf`, `plat_fs_close` | Same call. NOENT = defaults; any other open or read failure = damaged |
| `g_inert` | `Mcp_Init` (the self-check), set once | Never cleared; inert means no event, no thread, no lock, no soc |
| pad register (`HID_PAD`) | `start_delay`, every 50 ms for the 5 s | A register read, no handle |
| `FSUSER_OpenFileDirectly` handles | `kind_of` | `FSFILE_Close` in the same call |
| `FSUSER_OpenDirectory` handle in `kind_of` | `kind_of` | `FSDIR_Close` in the same call |
| LightLocks (`g_lock` in mcp_plat.c and mcp_mem.c) | `McpPlat_Init`, which calls `McpMem_Init` (`Mcp_Init` calls `McpPlat_Init` first, before any thread of ours) | Never closed (no kernel object) |

## Allocations

| Allocation | Made | Freed |
|---|---|---|
| job arena, 0x0E000000, 512 KB | `McpMem_Take` (mcp_mem.c); the slice's only user is the debug hold | `McpMem_Give` (debug toggle), `McpMem_GiveAll` in `teardown` |
| stream output arena, 0x0E100000, 64 KB | `McpMem_Take`, debug hold only in this slice | `McpMem_Give`, `McpMem_GiveAll` |
| stream snapshot arena, 0x0E180000, 384 KB | `McpMem_Take`, debug hold only in this slice | `McpMem_Give`, `McpMem_GiveAll` |
| shot arena, 0x0E200000, up to 1,075,200 B | `plat_arena_take` (the core, per shot, never while the menu is open) | `plat_arena_give` (the core ends every shot), `McpMem_GiveAll` as the last guard |
| mapping that landed at the wrong address | `McpMem_Take` | freed in the same call (`MEMOP_FREE`) |
| arena whose free was refused | `McpMem_Give` | keeps its size, so the address is never taken twice; the next `McpMem_Give` retries |
| `g_ini_buf` (4097 B), `g_ini`, `g_cfg`, fallback seed and button ring (mcp_plat.c) | link time | none; the ini buffer is on `.bss`, not the stack (`load_ini` uses no local buffer) |
| static buffers (stacks, sessions, `CmdCtx`, journal) | link time | none; sized in `stack-entries.txt` and checked by `stack_sum.py` |
| the soc block (0x60000 bytes, inside miniSocInit) | `miniSocInit` | `miniSocExit` |

## Result codes

| Call | Checked in |
|---|---|
| `svcCreateEvent`, `MyThread_Create` (work) | `Mcp_Init`: a failure leaves state OFF and the page's A ignored (`g_work_made`) |
| `svcSignalEvent` | ignored on purpose (`McpMain_RequestStart`, `Mcp_OnPreTerm`): every wait has a timeout |
| `svcWaitSynchronization` (work event) | ignored on purpose: a timeout is the normal wake |
| `MyThread_Create` (net) | `McpNet_Start` returns it; `start_link` sets START_FAILED with the code |
| `svcWaitSynchronization` (net thread handle, `join_handle`) | `McpNet_Start` (returns a non-zero result, the timeout included), `McpNet_Join` (returns it; `Mcp_OnPreTerm` goes on either way, Luma is ending). Close only on 0 |
| `svcWaitSynchronization` (`g_wake`) | ignored on purpose: a timeout is the normal wake |
| `miniSocInit` | `McpNet_ThreadMain`: failure shows "waiting for Wi-Fi" with the code and retries after 1 s |
| `socGethostid` | `wifi_up`: 0 means no Wi-Fi. As built, this stands in for the Wi-Fi state call of PLAN 4.1 (no address, no link); it costs one soc request per check, once a second at most. A loss of 5 s or more makes the floor be read again (`McpMem_SocFloorOk`) before the listen returns; below it, the link goes LOW_MEMORY and soc is released |
| `socSocket`, `socBind`, `socListen` | `listen_try`: the step (1 socket, 2 non-blocking, 3 bind, 4 listen) and the call's soc result (low 16 bits) make the page's code, `step << 16 \| result`; the socket is closed |
| `socFcntl` (GETFL, SETFL, read back) | `make_nonblocking`; a socket whose bit did not set is closed and counted in `McpNet_BadSockets` |
| `socSetsockopt` (REUSEADDR) | ignored on purpose (an option only) |
| `socAccept` | `accept_one`: a negative value means nothing taken (poll said readable first) |
| `socPoll` | `plat_net_send`, `plat_net_recv`, `plat_net_writable` (timeout 0; ERR/HUP/NVAL gives 0 and the next recv ends the connection), `serve_step` (timeout 0 everywhere; the loop's wait is on `g_wake`, PLAN 2.5): negative or ERR/HUP/NVAL ends the connection or the listen |
| `socSend`, `socRecv` | `plat_net_send` (negative = PLAT_E_IO), `plat_net_recv` (0 = PLAT_E_CLOSED, negative = PLAT_E_IO) |
| `socClose` | ignored on purpose (nothing more can be done) |
| `miniSocExit` | ignored on purpose in `teardown` |
| P5 order | `handlePreTermNotification`: the stock `miniSocUnlockState(true)` (forced, no IPC, clears `exclusiveStateEntered`) runs first, then `Mcp_OnPreTerm`. Our `miniSocExit` then finds no NDM state to undo and makes no NDMU call while the system ends, so the two unlocks cannot race |
| `svcControlMemoryEx` | `McpMem_Take` (address and result both checked), `McpMem_Give` (refused free keeps the size) |
| `svcFlushDataCacheRange` | no result; the range is checked first (`shot_range_ok`) in `plat_scr_flush` |
| `svcCustomBackdoor` | `plat_scr_copy`: failure is PLAT_E_IO |
| `FSUSER_*`, `FSFILE_*`, `FSDIR_*` | `map_res` in mcp_plat.c: exists, not found, card full, else PLAT_E_IO; no code is hard-coded in the core |
| `FSFILE_Write` short count | `plat_fs_write`: a short write is PLAT_E_IO |
| `FSFILE_Flush` in `plat_fs_close` | its result is returned if the close itself was fine |
| `PS_GenerateRandomBytes` | `ps_random`: failure is PLAT_E_IO. `McpPlat_RandomPrime` (once per boot, from `start_link`) probes it; on failure it builds the PLAN 9.1 seed (clock, three free-memory figures, tick, 64 jitter readings after 15 ms sleeps, button events, the epoch pool) and `plat_random` then draws counter-mode blocks under `plat_lock`; `plat_random_source()` is 1. No seed = PLAT_E_IO |
| `epoch_write`, `plat_key_write` | write to a `.tmp`, flush, close, delete the old name, rename; any failure returns a PLAT_E_* and the old file is kept or absent, never half (the key's RAM copy changes only after the SD copy is durable) |
| `journal_load`, `fsseq_recover` | return values are read for effect only: the core reports what it left undone for the next start (`FsSeqReport`) |
| `svcGetSystemInfo` (0x10000, 0 / 1 / 0x201) | `run_selfcheck`: any failure counts as a mismatch (inert); family 0 = Old 3DS (inert) |
| `isServiceUsable`, `OpenProcessByName("menu")` | `wait_for_system`: polled every 250 ms, at most 1200 times; the stop flag is checked each round; a handle opened is closed at once |
| `plat_fs_stat` (marker) | `marker_exists`: only PLAT_OK counts as present |
| `plat_fs_open` CREATE (marker) | `decide_and_mark`: a failure is START_FAILED with the code and no start (never an unprotected autostart) |
| `plat_fs_delete` (marker) | `marker_delete`: NOENT counts as done; any other failure keeps the marker and retries on the next pass |
| `Mcp_SaveSettingsGate` | P8 in `LumaConfig_SaveSettings`: the result is returned to Luma when it fails |
| `Mcp_OnSleepQuery`, `Mcp_OnSleepDenied`, `Mcp_OnWake` | P4 (M2-2): the query runs the pure `sleep_step` (PLAN 4.5): inert or no worker gives the stock reply; else SE_QUERY, the teardown through `McpNet_Suspend(NCR_SLEEP)` and `McpNet_WaitParked(300)`, SE_STEP4; the reply is `ReplyToSleepQuery(reply != SR_ALLOW)`. The denial is counted and runs SE_DENIED. `Mcp_OnWake` (third hook, plan deviation) runs SE_WAKE; `McpMain_SleepTick` falls back to a wake after 60 s allowed |
| `cmd_worker_step` | the loop ends when it returns 0 |
| `session_open` (2 = full) | `admit`: evicts the oldest pre-AUTH session and asks once more; any other non-zero closes the socket |
| `session_pump` (non-zero) | `pump_all`: `close_conn` |
| `plat_arm`, `plat_disarm` | still PLAT_E_NOSYS (arming is M5) |
| `plat_net_release` | M2-2: minutes range-checked, then `McpNet_Suspend(NCR_RELEASE, min)`; PLAT_E_INVAL out of range |
| `plat_stop_link` | M2-2: `McpNet_Suspend(NCR_STOP)` and a wait of 3 s for the park; on a timeout the reason is resumed and PLAT_E_IO is returned |
| `plat_reboot` | M2-2: `APT_HardwareResetAsync` (void, async), then a 20 s sleep with the link still parked (200 x 100 ms; M2-2 fix S3); if still alive, `reset_not_taken` (elapsed ms) goes to boot.log, then `McpNet_Resume(NCR_STOP)` and PLAT_E_IO. H1b-2: record the reset's real latency at HOME and with force (an app running) |
| `plat_running_title` | M2-2: `PMDBG_GetCurrentAppInfo`; M2-2 fix S4: success = the program id; exactly `MAKERESULT(RL_TEMPORARY, RS_NOTFOUND, RM_PM, 0x100)` = tid 0 (PLAT_OK); any other result is PLAT_E_IO and is logged once (`running_title_failed`). UNVERIFIED on hardware: H1b-2 confirms the code with no app running |
| `nwmExtInit`, `NWMEXT_ControlWirelessEnabled`, `nwmExtExit` | debug only (`McpPlat_Radio`, `SELFTEST wireless_off N`): guarded by `isServiceUsable("nwm::EXT")`; any failure is PLAT_E_IO |
| `fsseq_list_replace` / `fsseq_list_recover` (mcp.ini, grants.txt) | M2-2 `save_ini`, `recover_lists`: a failed write keeps the old file and the page shows the old value; recovery results are logged, a damaged list stays damaged (deny-all) |
| `McpPlat_KeyForget` | M2-2: deletes key.bin and its .tmp, clears the RAM key, bumps `link.key_gen` so every session ends; a delete failure other than NOENT is returned and the key RAM copy is kept |
| `CmdCtx.selftest_glue` | M2-2 (debug): SELFTEST selectors 1..5; 0 = OK, PLAT_E_INVAL = TOO_BIG, PLAT_E_NOSYS = UNSUPPORTED, else IO |
| `McpNet_WaitParked`, `g_ack` | M2-2: ONESHOT event, cleared by `McpNet_Suspend`, signalled by `park()`; the wait is bounded (300 ms for sleep, 3 s for stop) |
| `link_code_new/check/clear` (page) | M2-2: the return of `link_code_new` decides `g_have_code`; no random = no code and the page says so |
| `g_ctl` (NetCtl), `g_sleep`, `g_ini`, `g_grants` | M2-2: every access is under `plat_lock`; no other lock is taken inside it except `plat_now_ms` |
| P2 (title and item arrays), P4 (third hook) | M2-2: `git apply --check` passes on the series |
| ENABLE never starts over a running link (B1) | `page_a_mode` checks link_running before enabled; the ENABLE branch only saves when the link runs. H1c: start from the debug page with `enabled 0`, press A: the link stops, `enabled` stays 0 |
| `start_link` refuses while `McpNet_Running()` (B1) | returns false before touching `g_started`/`g_cmd`, logs `start_refused_running`. H1c: same check; boot.log shows no second start |
| `cmd_work_busy`, `cmd_work_cancel` (S1) | M2-2 fix: `teardown()` keeps `MCP_ARENA_JOB` while `job.active || bulk_running` (m2-1-fix N2: not the wide `cmd_work_busy`, so a REBOOT or NET_RELEASE post step no longer logs a false line; logs `job_arena_kept`) and `mcp_work` gives it when the job ends; after `mcp_net` ends `mcp_work` steps a running job on with no session for at most `STOP_GRACE_MS` (5 s), then `cmd_work_cancel` (every handle closed, `cancel` in the journal) and logs `job_finished_after_stop` (value 1 = cancelled, 0 = ended by itself). Host-tested; no shipping command takes the job arena yet. H1b: a stop or NET_RELEASE during a SELFTEST fake job leaves the SD usable and boot.log shows the line |
| `park()` drain and `park_ms` (S2) | M2-2 fix: the `PARK_DRAIN_ROUNDS` loop runs only when a reason other than `NCR_SLEEP` is set; `park_ms` (ms from the start of the park to the end of `teardown()`) goes to boot.log after the waiter is signalled. `Mcp_OnSleepQuery` passes `hold_now()` to SE_STEP4. H1b-4: `park_ms` under 300 on a sleep park; a job begun between the query and step 4 denies and the link is back within 11 s |
| `SELFTEST 5 <ms>` (step 7, `MCP_SELFTEST_BOOT`) | M2-2 fix: `McpPlat_RunSelftestGlue` stores the delay (1 to 5,000, else PLAT_E_INVAL = TOO_BIG; one shot); the next `park()` sleeps that long before `teardown()` and logs `park_fake_delay_ms`; tag `mcp_tag_selftest_boot` ("B"). H1b-4: the "2 s fake teardown" row: the park log line carries the delay, the sleep is denied, the link returns within 11 s |
| `McpPage_Show` inert path (N1) | M2-2 fix: the inert check comes before `McpPlat_Paired()` and `McpMain_GetIni`; an inert boot takes no `plat_lock` |
| The marker is kept until READY + 10 s (m2-1-fix step 1, S1) | `McpMain_StartEnded(true)` only logs `net_thread_up`; `McpMain_MarkerTick` sets `g_marker_up_ms` the first time `McpMain_State` is `MCP_LINK_READY` (logs `link_ready`), then `auto_marker_act` decides: `marker_deleted` value 0 = 10 s after READY, 1 = the 120 s cap with no READY; `MCP_LINK_LOW_MEMORY` deletes it at once (`marker_deleted_low_memory`); a failed delete logs `marker_delete_failed` once. H1b-6: boot.log shows `link_ready` then `marker_deleted 0` 10 s later; with Wi-Fi off the marker stays 120 s then `marker_deleted 1` |
| `SELFTEST 1` and `SELFTEST 3 <0/1>` (m2-1-fix step 2, `MCP_SELFTEST_BOOT`) | `McpPlat_RunSelftestGlue` sets a request bit under `plat_lock` (arg other than the allowed ones = PLAT_E_INVAL = TOO_BIG); `McpPlat_WorkTick` (mcp_work) creates `/3ds-mcp/link/starting` (`McpMain_MarkerDisown()` first sets g_marker_on false, so this boot never deletes it, even on an autostarted boot inside the window; the next boot is PAUSED; logs `selftest_marker`) or creates/deletes `/3ds-mcp/link/rng-fallback` (logs `selftest_rngfb_on/off`). `start_link` stats the file and calls `McpPlat_ForceFallback`: `McpPlat_RandomPrime` skips ps:ps and the page's source line shows 1 (logs `rng_fallback_forced`). Tag `mcp_tag_selftest_boot` (no new tag). H1b-6 (selector 1), H1b-3 (selector 3, two reboots). A set without the switch answers PLAT_E_NOSYS and never reads the file |
| boot count in each boot.log line, `boot.prev.log` (m2-1-fix step 3, S4/N2) | `McpBoot_SetBoot` after `epoch_write` (logs `boot_count`); lines before it carry `b=0` (the count is not known before `epoch_write`); after a page start in the same boot they carry the previous start's count. `McpMain_Boot`: when the marker exists, `boot.prev.log` is deleted and `boot.log` renamed to it before the fresh log (logs `kept_prev_log`, rename result in hex). H1b-6: after a PAUSED boot, `boot.prev.log` holds the failed start's lines |
| N3 fallback rekey, BASE figure (step 5) | `McpPlat_RandomFeed` with the fallback in use calls `rng_rekey` under `plat_lock` and resets the counter; the prime loop reads `svcGetSystemInfo(0, 1..3)`. core host-tested; the glue call is code-read only; no sitting check |
| `SD_FREE_POLL` timing, `mcp.ini.tmp` before `load_ini` (steps 6, 7) | the n5 timing is `MCP_DEBUG` only; a release build calls `cmd_sd_free_poll` plainly. `McpMain_PrepareStart` runs `recover_lists` before `load_ini`. Step 8 N3: `McpMem_Give(MCP_ARENA_JOB)` resets `g_held` under `MCP_TOOL_HOLD` |
| ARM and DISARM, `mcp_arm.c` (M5-1, `MCP_ARM`: release and full) | UNVERIFIED on hardware (row H2: H2-1, H2-2). `plat_arm` input: the filter is set first, then `InputRedirection_DoOrUndoPatches`, the started event, `inputRedirectionCreateThread`, a 10 s wait, as `menus/miscellaneous.c` does. Debugger: `GDB_InitializeServer`, then `accept_filter`, then the two threads, a 5 s wait. States read from the services' own words each time (`inputRedirectionEnabled`, `gdbServer.super.running`); "by the link" = a non-zero filter. H2: ARM both, STATUS bytes 110/111 read 2; start the same service by hand from the menu, it reads 1 and DISARM answers 2 |
| P6 peer filter on input (`input_redirection.c`) | UNVERIFIED on hardware (row H2-9). `socRecvfrom` with the sender address; `McpArm_IrPacket` drops other senders and clears POWER (0x02) and long POWER (0x04) in specialButtons under a filter; the filter clears on thread exit; a thread that ends on a socket error takes `inputRedirectionEnabled` with one atomic exchange and undoes the patches only then. Unknown: whether a Disable that passed its `!inputRedirectionEnabled` test races the exchange (one extra toggle); H2: a packet from a second PC does nothing, POWER from the armed PC does nothing |
| P7 accept filter on the GDB server (`sock_util.c`) | UNVERIFIED on hardware (row H2-9). `serv->accept_filter` (zero from `server_init`'s memset, set after it) is tested on the address `socAccept` returned, before `accept_cb`; a refused connection is closed at once. H2: a connection to port 4003 from another address is closed, one from the control address works |
| Menu title of the input item while armed (question 8) | UNVERIFIED. `ir_start` sets `miscellaneousMenu.items[2].title` to "Stop InputRedirection", `ir_stop` back. H2: open the menu while armed, the item reads Stop; a hand stop from the menu works and a later DISARM answers 2 |
| ARM refused while the menu is open (question 3) | UNVERIFIED. `menuIsOpen()` (P11) true: state 3 with PLAT_E_BUSY for that service, nothing started. H2: press ARM with the Rosalina menu open |
| Disarm at the stop (PLAN 4.4) | UNVERIFIED on hardware (row H2). `McpArm_DisarmAll` runs from `Mcp_OnPreTerm` before `g_stop` (Rosalina's main thread; waits at most 3 s for an ARM in flight, then goes on) and from the page's DISABLE before `McpNet_StopLink` (mcp_work). Only a service the link started is stopped. Not covered: `mcp_net` ending by itself on low memory (the sockets are already gone; the services stay as they are). The 2 s and 5 s joins together may exceed `PRETERM_WAIT_NS`: H2 times a power-off with both armed |
| Restart of link-armed input on an address change (`McpArm_Tick`, PLAN 2.5, question 6) | UNVERIFIED on hardware; row H2-15 (Guy approved it 2026-11-23) settles it: renew the DHCP lease or change the network, then a press lands. mcp_work, every 2 s: input is bound to the address `McpNet_Ip` had at the start; a different non-zero address stops input and starts it again for the same peer. Stopping and starting wait up to 5 s and 10 s on mcp_work |
| No arming at boot (PLAN 4.3) | the glue calls `plat_arm` only from `cmd_arm`; nothing in `McpMain_Boot` or `start_link` does. Code-read only |
| Stack of `plat_arm` on mcp_work (0x4000) | UNVERIFIED until the stack gate has run on this build: `plat_arm` calls `InputRedirection_DoOrUndoPatches` and `GDB_InitializeServer` from mcp_work; no entry added to `stack-entries.txt` yet |

# Probe log formats (H1a probes, `src/glue/mcp_probe.c`, debug builds only)

For the Mac drivers (`tools/rosalina_probe.py`). The log is plain text, one line per event, appended to
`/3ds-mcp/link/probe.log` on the SD and kept in memory (the last 8 KB, served by command `L` on port 4961 once the
server is up; `truncated=1` is the first line when old lines were dropped). Every line is `<row> <topic> key=value ...`;
values never contain a space. Results are `0x%08lx` (`0x00000000` = OK). Counts are decimal. Lines with the same
prefix and `when=` are snapshots. A probe prints `<row> probe <name> start` first and `<row> probe <name> done` last
(row `H1a-11` or `H1a-12`); a probe that never prints `done` hung on the line printed last. One probe runs at a time.
After every probe the 4961 server is started (again, if its thread had ended). Port 4962 exists only inside `net-levers`.

## H1a-11: `am-retest`, `am-retest-2-3`, `am-after-boot`

Page names: `am-retest` (refusals, parts 1 to 3), `am-retest-2-3` (refusals, parts 2 and 3), `am-after-boot`.
The CIA is `/3ds-mcp/link/probe-am.cia`. Lines (`<tag>` is `p1`, `p2`, `p3a`, `p3b`):

| Line | Meaning |
|---|---|
| `H1a-11 am <probe> amInit res=R` | AM opened (R must be 0) |
| `H1a-11 am cia res=R size=N tid_lo=0x........` | the CIA parsed; `tid_lo` is the low half of its title ID (ticket and TMD agree) |
| `H1a-11 am <probe> cannot run: ...` | amInit or the CIA failed; no AM change made |
| `H1a-11 am reads when=W pending=N pend_res=R title_pending=T tickets=N tk_res=R title_ticket=T tkl_res=R installed=T tl_res=R` | the read set. `T` is 1, 0, or -1 when its read failed. `pending` = pending-title count read (page of 64), `tickets` = `AM_GetTicketCount`, `title_ticket` = the probe's ticket is in the ticket list, `installed` = the probe's title is in the SD title list |
| `H1a-11 am refused why=W: no AM change was made` | `W` = `reads_failed`, `title_installed` or `ticket_present`; the probe ends |
| `H1a-11 am <tag> step=S begin` | printed before a call that can hang (`start`, `cancel`, `finish`) |
| `H1a-11 am <tag> step=S res=R [invalid_state=0/1]` | the call's result; `invalid_state=1` when the result summary is 5 (InvalidState) |
| `H1a-11 am p1 step=write16k res=R bytes=N` | the first 16 KB written to the open install |
| `H1a-11 am p1 step=delete_ticket res=R` | a ticket left by part 1 deleted; printed only after the `p1_after_cancel` reads |
| `H1a-11 am stop part=1 why=start/write/cancel res=R invalid_state=B: ...` | the stop rule: no later AM step in this boot; run `am-retest-2-3` after the reboot |
| `H1a-11 am p2 step=title_db res=R available=B` | `AM_QueryAvailableExternalTitleDatabase` |
| `H1a-11 am p2 step=write res=R bytes=N of=M` / `step=finish res=R` | the full install |
| `H1a-11 am p2 install_failed write=R cancel=R` | a failed write cancelled the install; part 3 still runs |
| `H1a-11 am p2 step=delete_title res=R`, `step=delete_ticket res=R` | the delete of the title and its ticket |
| `H1a-11 am p2 step=finish res=R` (failed) | no cancel follows: `AM_FinishCiaInstall` moves the handle, so none is left to cancel; a pending title may remain, `am-after-boot` removes it |
| `H1a-11 am p2 result install=R` | part 2's install result (0 = installed and finished) |
| `H1a-11 am p3a step=start/cancel ...` | part 3 first start and its cancel with no byte written (the H0-8b case) |
| `H1a-11 am p3 AM refused before the test (first start answered InvalidState): no second start` | the only case with no second start |
| `H1a-11 am p3 second_start res=R` | **the measurement** (OK, or InvalidState = AM locked); `p3b step=cancel` follows when it opened |
| `H1a-11 am boot step=delete_pending res=R`, `step=delete_ticket res=R` | `am-after-boot` removals |

`when=` values in order: `refusal_check`, `p1_start`, `p1_after_cancel`, `p1_after_ticket_delete` (only if a ticket was
left), `p2_start`, `p2_after_install`, `p2_after_delete`, `p3_start`, `p3_end`; `am-after-boot`: `boot_start`, `boot_end`.
Row H1a-11 pass lines: the ticket count before the clean-up is `tickets` in `p1_after_cancel` against `p1_start`; part 2
shows `installed=1` in `p2_after_install` and `installed=0` in `p2_after_delete`; part 3's code is `second_start`;
after the boot, `boot_start` and `boot_end` read `title_pending=0`, and `tickets` as at `p1_start`.

## H1a-12: `net-levers`

The probe listens by itself on **tcp 4962** (a listener is made per connection and closed when it is accepted; the Mac
retries `connect` until it is accepted, up to 120 s). The 4961 server is paused while it runs, so the log cannot be
fetched until it ends: the Mac drives the probe from 4962 and reads the log over 4961 afterwards (or the SD copy).
Per run the console sends one text line `NL1 step=<name> run=<1|2> go\n`; the Mac sends 8 MB (8388608 bytes) after it
and may stop or be cut off at 60 s (the console closes the socket). Before step `d0` there is a **gate**: the Mac
connects, the console sends `NL1 gate=d0\n`, the Mac prints the prompt to Guy (open the menu, start input and the
debugger, close the menu), and when he is done sends one byte (`g`). Up to 900 s are allowed. Then the runs of `d0`
follow as above (a new connection per run). Steps in order: `a0 a b c d0 d`, two runs each (12 runs, plus the gate).
`c` and `d` have no gate (`d` runs on with input and the debugger still on; after `d` the Mac asks Guy to stop both).

| Line | Meaning |
|---|---|
| `H1a-12 net-levers begin port=4962 cut_ms=60000 total=8388608 runs=2 recv_prio=0x21 writer_prio=0x30 core=1` | start |
| `H1a-12 net-levers arena map addr=0x0e000000 size=0x80000 res=R got=A` / `arena kept=0x80000 big=1` | the 512 KB arena (`big=0`, `kept=0x40000` = the fallback; a0 and the rest then use 128 KB blocks) |
| `H1a-12 net-levers step=S begin block=B recv_len=L sockbuf=K arena=A clock=C gate=G sess2=D over_b_as_built=O` | step header; `O=1` for c, d0, d: they carry (b)'s buffers whether or not (b) is kept |
| `H1a-12 net-levers sock step=S rcvbuf_res=R sndbuf_res=R setfl=R nonblock_bit=0/1` | socket options of the accepted socket |
| `H1a-12 net-levers run step=S n=N bytes=B ms=M kibps=K recv=V dropped=D cut=0/1` | **the rate line.** `bytes` = written to the SD by the end of the run (a write in progress at the 60 s mark finishes and counts); `ms` = run milliseconds from the `go` line to the writer's end (about 60000 to 62000 when cut); `kibps` = KiB/s = `bytes` over `ms`; `recv` = bytes received; `dropped` = received and not written; `cut=1` = the 60 s mark came before all 8 MB were written |
| `H1a-12 net-levers run_detail step=S n=N recv_rc=R write_res=R writes=W write_max_ms=X flush=R flush_ms=F sess2_err=E` | `recv_rc`: 0 = all 8 MB or stopped by the cut, -2 = peer closed, -1 = error (`sess2_err` = the second session's code), -4 = no progress for 5 s, -5 = power off; `flush_ms` is not in the rate |
| `H1a-12 net-levers run step=S n=N failed ...` | accept or file open failed; the next run goes on |
| `H1a-12 net-levers clock when=before_c/during_c/after_restore clk=C higher=H l2=L res=R` | the triples `svcGetSystemInfo(0x10001, 0..2)` |
| `H1a-12 net-levers clock boost svcKernelSetState(10,3) res=R`, `clock restore svcKernelSetState(10,M) res=R`, `clock triple_equal=0/1` | step c; the pass is `triple_equal=1` (`before_c` equals `after_restore`) |
| `H1a-12 net-levers step=c skipped: ...` | an app runs or the clock cannot be read |
| `H1a-12 net-levers gate step=d0 waiting: ...` then `gate step=d0 go=G menu_shut=M soc_refs=N soc_enabled=E buffers_set_socket_alive=A` | the gate; `go=1 menu_shut=1` = both were started with this probe's 32 KB-buffer sockets open (`soc_refs` = soc reference count, more than the probe's own means input and the debugger hold it) |
| `H1a-12 net-levers step=S skipped: input and the debugger were not started` | the gate failed; `d0` and `d` are skipped |
| `H1a-12 net-levers sess2 srvGetServiceHandle res=R handle=0/1 (no second SOCU_Initialize)` | step d: the second `soc:U` session; a failure line `step=d: the second session did not open; the lever is dead` follows; a working session shows `kibps` lines with `sess2_err=0`, a dead one `recv_rc=-1` and `sess2_err=<code>` |
| `H1a-12 net-levers all steps done` | end |

The H0-9 comparison numbers are 44 KiB/s (a0) and 29 KiB/s (d0). The 20 % rule: a lever is kept only if both of its runs
beat the mean of the step before it by 20 % or more: (b) against (a), (c) against (b), (d) against (d0).

## Sensor probes (SN-1; the debug set `h1b-sense` only)

Every line is `<row> <name> <kind> key=value ...`; every value is a number (decimal or `0x` hex). The writer takes only
numbers and the Mac parser (`tools/rosalina_probe.py sense-*`) rejects anything else, a repeated key or an unknown key.
No tag field, step count, beacon name or address, picture or sound is ever written; only counts, codes and checksums.
Rows: `sense-hold` H1b-15, `sense-cam` H1b-16, `sense-mic` and `sense-motion` H1b-17, `sense-steps`, `sense-light`
and `sense-ir` H1b-18, `sense-nfc` H1b-19, `sense-scan` and `sense-cecd` H1b-20.

| Kinds | Meaning |
|---|---|
| `begin`, `port`, `fill`, `canary`, `canary-end`, `arena`, `arena-test`, `arena-free`, `end` | `sense-hold`: the steal-detect per port, the fill test, the seven canary candidates (`reliable=1` needed), the arena map/test/free |
| `check`, `init`, `shot`, `frames`, `light-frame` | `sense-cam`: holder check, per camera one shot and 8 frames (bytes, FNV sum, cache, mean green x100, settle frame) |
| `mic`, `result` | `sense-mic`: every IPC code, the power read and put back, samples, rate, RMS, peak |
| `before`, `during`, `count`, `restored`, `after` | `sense-motion`: HID reads per second, enable/disable codes; `after` is one more 300 ms burst (`accel_changes`, `gyro_changes`) once the enables are put back, and the judge compares it with `before` per ring (changes > 2 on both or neither) |
| `ptm-u` | `sense-steps`: codes and whether a value is non-zero (never the value); ptm:u only, command 0xC exists on no other ptm port |
| `recv`, `scan` | `sense-ir`, `sense-nfc`: receive try at idle HOME only; the 5 s scan result without any tag field |
| `result` | `sense-scan` (sends no scan unless the layout is verified; `layout_verified=0 sent=0`), `sense-cecd` (box count only), `sense-light` |

Each probe also prints the usual `<row> probe <name> start` and `done` markers. The arena at 0x0E400000 is zeroed and
freed on every path (`arena-free res=0`); a failed mic unmap keeps it mapped and unused.

Fix notes (SN-1 line review):
- The `arena` line has `flush=`: the code of `svcFlushProcessDataCache` over the arena after the zeroing (the cache is
  cleaned to RAM before any DMA writes into it). `0xffffffff` means the map failed and no flush was made.
- `sense-nfc`'s `scan` line has `open=` (the private nfc:u handle) and `tries=` (Initialize tries, at most 20, 50 ms apart).
- `sense-scan` writes the plain lines `<row> sense-scan scan-start` and `scan-end` around the one request. The Mac measures
  the link's silence only between the last ping reply before `scan-start` and the first reply after `scan-end`; with
  `sent=0` or no result line, check (b) is NOT RUN ("no scan sent"), and so is it when no ping reply came before the scan.
- Departures to read the numbers with: the pair capture does not call `CAMU_SynchronizeVsyncTiming`; the light read inside
  `sense-cam` starts a capture without SetReceiving; the camera status calls IsBusy on port 1 and port 2 (two calls, not
  one, PLAN/SENSORS 25.7 counts one); `sense-motion` counts changes of the HID ring's tick and index word (a ring that
  takes a new entry), read straight from the shared memory, so a rate is the ring's update rate, not a change of value;
  a kept mic arena is zeroed but cannot be unmapped later (the mic session is closed in this debug build).
- `sense-light` and the light read use a private `qtm:s` session, never libctru's shared QTM handle.

## Written values: does it stay? (NOHANDS-PLAN B1; the debug set `h1b-setsense` only)

One line per written value, all values numbers: `<row> <name> <verdict> reg= wrote= changes= first_ms= first= v1s=
v10s= v60s=`. The verdict is the line's kind word: `stays` (0 changes), `changed` (changed once, at `first_ms`
milliseconds after the write, to `first`), `rewritten` (2 changes or more). `reg` is the shared page address, or for the
codec `page * 256 + register`. `wrote` and every value are in hex (the slider's is the float's bits). `first_ms` and
`first` are left out when nothing changed, `v1s`/`v10s`/`v60s` when the look ended before that time. The module cannot
see who wrote: the reader judges from the time and the value.

The verdict lines of a probe also end in `phase=` (0 first). Its other lines:

| Kind | Keys | Meaning |
|---|---|---|
| `orig` | `reg value` | read before any write |
| `call` | `reg wrote res us` | one write call: its result code and time in microseconds (0 for the shared page) |
| `calls` | `reads failed min_us max_us avg_us` | the read calls of the probe |
| `fixed` | `reg fixed orig differs` | `loudness` only: what Luma writes with no menu override, against the original |
| `menu` | `override` | `loudness` only: the menu's saved volume (-1: none). Read, never written |
| `open` | `res` | the probe's own cdc:CHK session; a failure ends the probe |
| `restored` | `reg orig now ok` | after the restore, on every way out |
| `end` | `stopped write_failed rewrites` | `stopped=1`: the module was told to end; that phase has no verdict lines |

The probes and their rows: `slider` and `headset` N5, `loudness` and `route` N6.

## Unchanged (H0)

`H0-6 mem`, `H0-7 threads`, `H0-8 services`, `H0-9 net`, `H0-11 hold` lines are as in H0. New in this build: `H0-9 net
server thread had ended: starting it again` (a restart after a failed listen), and the probe page lists the new
names. `HOLD_FLOOR` is 8 MB: `H0-11 hold ... refused_by_floor` appears when SYSTEM would drop under 8 MB.

# Host back ends versus the console: what they invent

The host tests run the pure core over `plat_posix.c` and `plat_mem.c`. Where those differ from libctru or Luma3DS, the
row below says what the host does, what the console does, and the line the host follows. First rows, slice M1b-2.
A row is only a claim until a real console run confirms it (CLAUDE.md rule 6).

| Area | Host back end does | Console does (source) | Status |
|---|---|---|---|
| Rename onto an existing name | `plat_mem` refuses (never replaces), as FAT through `plat_fs_rename` | PROTOCOL.md: rename never replaces; the code deletes first | follows PROTOCOL.md |
| Power cut | `plat_mem_fail_after(n)`: calls after n fail with IO, no effect; `plat_mem_power_back` drops unflushed bytes | an SD pull or battery cut at any call | model, not measured |
| Time | `px.manual_time` fixes `plat_now_ms`; `plat_sleep_ms` advances it; the test adds to `px.now_ms` | `svcGetSystemTick` based clock | model |
| `plat_running_title` | returns `px.running_title`, or IO when `px.running_title_fail` | PM/FS lookup of the foreground application; called only by the worker (REBOOT checks it after `begin`) | unverified on console |
| `plat_stop_link` | counts the call, order stamp, IO when `px.stop_fail` | closes sockets and the link thread | unverified |
| `plat_reboot` | sets `px.reboot_pending` and `px.reboot_off`, calls `px.reboot_hook`; the fake console then restarts with a new boot count, or with `off` closes every connection and ends | `APT_HardwareResetAsync`; with `off`, `srvPublishToSubscriber(0x203, 0)` | unverified |
| `plat_disarm` | records an order stamp only when armed | writes the Luma/Rosalina flag | follows plat.h comment |
| SELF_REMOVE module file | a file at `/luma/sysmodules/rosalina.cxi`, renamed to `.off` | same path on the SD | follows PROTOCOL.md |
| SELFTEST 0x10 / 0x11 | fake 300 s hash and fake stalled SD call; compiled only with `MCP_SELFTEST` (host Makefile) | none; the console build lacks them (UNSUPPORTED) | host only |
| PROGRESS timing | 5000 ms of fake time between frames | real clock; a late tick sends one frame, not a burst | rule in cmd.c |
| Fault switches (fakeconsole) | `--drop-after-frame N`, `--cut-after N`, `--fail-journal`, `--reboot-fails`, `--running-title`, `--fake-clock`, `--hash-s`, `--stall-s`, `--arm` | real faults | M6/M7 add: half-received drop, failed write, AM error at finish |

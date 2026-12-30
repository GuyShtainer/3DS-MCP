# Tools and limits

Which of these has worked on a real console is in [STATUS.md](../../STATUS.md). The list a server offers depends on its
tool group (`3ds-mcp setup --tools core|default|all`), its calibration switches and your app's manifest.

## What it can do

- **Input:** `n3ds_press`, `n3ds_sequence`, `n3ds_touch`, `n3ds_swipe`, `n3ds_circle`, `n3ds_cstick`, `n3ds_home`,
  `n3ds_neutral`, `n3ds_stop`, `n3ds_ir_health` (test app only). Every call is a bounded script; there is no hold or
  release tool and no POWER button. The menu combo is refused in any input.
- **Screens:** `n3ds_screenshot`, `n3ds_wait_for`, `n3ds_wait_for_change`, `n3ds_template_save`, `n3ds_context`;
  `n3ds_camera_frame` exists only when its flag is on.
- **Debugger (each part off until you turn it on):** `n3ds_processes`, `n3ds_read`, `n3ds_clock_refresh`,
  `n3ds_kill`, `n3ds_launch`, `n3ds_break`, `n3ds_watchpoint`, `n3ds_continue`, `n3ds_step_over_break`, each behind
  its own switch. For your own apps, readable memory is limited to the regions the app's own `boot.txt` and ELF prove.
  A separate switch, off by default, also allows breakpoints by address in a title you listed in a manifest but did
  not build, through Luma's own debugger. The project ships no addresses or patches for any title and downloads none.
  Use it only offline, on your own console, with software you own.
- **Files:** `n3ds_get`, `n3ds_put`, `n3ds_exists`, `n3ds_rm` (only files this server created in this run), `n3ds_ls`
  (only while ftpd is the running app). A put is capped by the calibrated throughput (120 KB with the defaults).
- **Console and app (needs the module):** `n3ds_status`, `n3ds_reboot`, `n3ds_power_off`, `n3ds_title_list`,
  `n3ds_title_install`, `n3ds_title_delete`, `n3ds_app_front`, `n3ds_3dsx_run`, `n3ds_module_update`, `n3ds_clock_set`,
  `n3ds_keep_awake`, `n3ds_wireless_off`, `n3ds_net_release`, `n3ds_crash_list`, `n3ds_crash_get`.
- **Live view, sound, several consoles:** `n3ds_stream_start`, `n3ds_screen`, `n3ds_stream_stop`, `n3ds_watch`,
  `n3ds_record`, `n3ds_record_video`, `n3ds_audio_capture`, `n3ds_together`, `n3ds_group`.
- **Unattended switch:** `n3ds_unattended_switch` switches the keeper of this Mac on or off; it needs no console (see
  [unattended.md](unattended.md)).
- **Runs and evidence:** `n3ds_run_start`, `n3ds_run_end` (PASS, FAIL or UNPROVEN), `n3ds_status`, `n3ds_now`,
  `n3ds_stopwatch`, `n3ds_manifest_accept`, `n3ds_release`. Every console call that passed the fence writes an HMAC-chained line to the
  run's `transcript.jsonl`, a cancelled or timed-out one included (a cancel after input may have been sent is an UNKNOWN line).
- **Recipes in CI:** `3ds-mcp run RECIPE... --emulator` runs recipes headless, `3ds-mcp run --report RUN...` turns past
  runs into JUnit and Markdown; see [docs/user/run.md](run.md). Hardware mode is not built yet.

Every reply starts with OK, REFUSED, FAILED or UNKNOWN. An UNKNOWN console call (the tool cannot tell what the
console did) sets a latch: no more input until you check the console and clear it with `c` in the guard window. It
also counts against PASS until a person runs `python -m threeds_mcp unknowns --clear` at a terminal (it asks y/N;
`unknowns` alone lists them).

## Honest limits

- **Much is not proven on hardware** (see [STATUS.md](../../STATUS.md)). Every behaviour of Luma, ftpd and the test app the tests rely on is modelled by a
  fake; some of that behaviour is assumed, not verified.
- **The fence stops accidental sub-agent use, not a hostile process.** A sub-agent's shell runs as you and can forge an
  allow record. Until the fence acceptance test confirms that Claude Code passes the tool-use id to the server, a
  console call that waits more than 5 s at a permission prompt is refused.
- **Cancellation is best effort.** A cancelled call stops its script and ends on a neutral input (within 0.5 s in the
  loopback tests). If the guard does not acknowledge the abort within 0.5 s (dead or wedged), the server sends one
  neutral straight to the console and latches, on a cancel and at a deadline alike; a call inside a screenshot finishes closing the menu first. The guard's `e` and `n` keys are the
  real stop.
- **Same-user files are not locks.** The calibration acceptance, the UNKNOWN list and the latch files are files you
  own; a process running as you can edit them.
- **The agents' setting of the unattended switch stops accidents, and an agent that follows its instructions.** It does
  not stop a sub-agent that uses the command, a second checkout or older code, a program that hides its variables and
  its parent, another agent program without Claude Code's marks, an edit or removal of the setting file, or a script
  that moves the mouse.
- **A lost link owes a health check.** After the GDB link drops (a reboot, a Wi-Fi cut), input other than
  `n3ds_ir_health` and `n3ds_screenshot` is refused until one of them succeeds.

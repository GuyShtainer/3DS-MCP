# 3DS-MCP features: what works on the real console, what is planned

Short and kept current during the work. One line per feature. Status words:
**HW OK** = worked on a real console (date) · **HW FAIL** = tried on the console, failed (date, why) · **built** = in the code,
no dated console result · **planned** = not built yet. The full table is in [STATUS.md](../STATUS.md).

## Console control
- Reboot the console over the link (`n3ds_reboot`): **HW OK** 2026-12-18 (boot count +1, link back by itself)
- Open an installed app so it comes to the front, by one restart into it (`n3ds_app_front`): **built, not run on hardware**; needs a module build that reports capability `app_front`
- List installed titles (`n3ds_title_list`): **HW OK** 2026-12-18
- Install a .cia over the link (`n3ds_title_install`): a new title **HW OK** 2026-12-26, 12-29 (New and Old 3DS);
  over a title the link owns **HW OK** 2026-12-26 (no app open), 12-30; with the test app open the console crashed on
  2026-12-26 (**HW FAIL**, cure in code, not checked on a console); over a copy FBI had installed **HW FAIL**
  2026-12-18 (NOT_OWNED)
- Remove a title (`n3ds_title_delete`): built
- Update our own module over the link (`3ds-mcp rosalina update`, then A on the MCP page + reboot): **HW OK** 2026-12-18 (5 installs; stage only at HOME, a console restart drops a staged update: fix built)
- Smaller module build (FIT-1, frees memory): **HW OK** 2026-12-18 (10 min idle no drop, link restarts OK, screenshots ~21% faster)
- Open / close an app over the link (launch fix): **HW FAIL** 2026-12-18 (close order left the suspended app open; reopened app froze)
- Reboot from the Rosalina menu (no lease needed): **HW OK** 2026-12-18
- Buttons and the HOME cursor (`n3ds_press`): **HW OK** 2026-12-29, 12-30; two consoles in one call (`n3ds_together`): **HW OK** 2026-12-30
- Touch (`n3ds_touch`): **HW OK** 2026-12-29 (New 3DS XL, New 3DS, Old 3DS)
- Swipe, circle pad, C-stick: built (no dated console result)
- Screenshots of both screens: **HW OK** 2026-12-29, 12-30; a 3D shot: **HW FAIL** 2026-11-19 (one eye only)
- Live view (`n3ds_stream_start` / `n3ds_screen`): **HW OK** 2026-12-26, 12-30; with an app in front **HW FAIL** 2026-12-26 (no frames on build 5003; fix not re-run)
- Debugger on your own app (attach, threads, registers, a variable): **HW OK** 2026-12-02/03; hang check, backtrace names,
  continue past a deliberate break: **HW FAIL** 2026-12-03
- Guard as a Mac app: **HW OK** 2026-12-29
- Unattended rules and keeper: started **HW OK** 2026-12-29 (acceptance session not done)
- Folder tree upload (`n3ds_tree_put`): **HW FAIL** 2026-12-29 (Old 3DS, battery unreadable); hash of a 512 MB file: **HW FAIL** 2026-12-29 (link lost)
- **Open fault:** New 3DS and Old 3DS crashed at the HOME Menu 2026-12-30, cause unknown

## Files on the card
- Write a file (`n3ds_put`): **HW OK** 2026-12-18 (17 B, read back)
- Check a path (`n3ds_exists`): **HW OK** 2026-12-18
- Make, rename, remove, list, copy folders: built

## Testing an app
- Runs with a transcript and a verdict (`n3ds_run_start` / `n3ds_run_end`): **HW OK** 2026-12-18
- Accept an app's manifest (`n3ds_manifest_accept`, a y in the guard): **HW OK** 2026-12-18
- Sound over Wi-Fi from the test app (`n3ds_audio_capture input="link"`): **HW FAIL** 2026-12-18, 12-26 (deadline before any
  sound; longer limit in code, not re-run); by cable **HW FAIL** 2026-12-26 (noise only)
- Waits, stereo depth, recipes, watch and record: built (no dated console result)

## Planned
- Unattended acceptance session (UN-1) and module updates with nobody there: planned
- Take over a title FBI installed: planned (deleted once by hand, then the link owns it)
- Fix: the guard's `g` key can land on another session's server: planned (unattended plan)
- Module updates with no A press, with automatic rollback if the new build fails: planned (`AUTO-UPDATE-PLAN.md`, draft 2, re-check asks 12 edits)
- Touch in the Rosalina menu (tap a line to choose it): planned, being built (`ROSALINA-TOUCH-PLAN.md` rev 1)

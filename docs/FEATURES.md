# 3DS-MCP features: what works on the real console, what is planned

Short and kept current during the work (Guy 2026-12-18). One line per feature. Status words:
**HW OK** = worked on the real New 3DS (date) · **HW FAIL** = tried on the console, failed (date, why) · **built** = in the code,
not yet tried on the console · **planned** = not built yet. Details live in the sitting results files and item notes.

## Console control
- Reboot the console over the link (`n3ds_reboot`): **HW OK** 2026-12-18 (boot count +1, link back by itself)
- Open an installed app so it comes to the front, by one restart into it (`n3ds_app_front`): **built, not run on hardware**; needs a module build that reports capability `app_front`
- List installed titles (`n3ds_title_list`): **HW OK** 2026-12-18
- Install a .cia over the link (`n3ds_title_install`): a new title **HW OK** 2026-12-26 (once);
  over a copy FBI had installed **HW FAIL** 2026-12-18 (NOT_OWNED); over a title the link owns: **HW FAIL** 2026-12-26, the console
  crashed before the replace began (item 359); the replace itself is untested
- Remove a title (`n3ds_title_delete`): built
- Update our own module over the link (`3ds-mcp rosalina update`, then A on the MCP page + reboot): **HW OK** 2026-12-18 (5 installs; stage only at HOME, a console restart drops a staged update: fix built)
- Smaller module build (FIT-1, frees memory): **HW OK** 2026-12-18 (10 min idle no drop, link restarts OK, screenshots ~21% faster)
- Open / close an app over the link (launch fix): **HW FAIL** 2026-12-18 (close order left the suspended app open; reopened app froze)
- Reboot from the Rosalina menu (no lease needed): **HW OK** 2026-12-18
- Buttons, touch, HOME (`n3ds_press`, `n3ds_touch`, ...): built (earlier sittings in the results files)

## Files on the card
- Write a file (`n3ds_put`): **HW OK** 2026-12-18 (17 B, read back)
- Check a path (`n3ds_exists`): **HW OK** 2026-12-18
- Make, rename, remove, list, copy folders: built

## Testing an app
- Runs with a transcript and a verdict (`n3ds_run_start` / `n3ds_run_end`): **HW OK** 2026-12-18
- Accept an app's manifest (`n3ds_manifest_accept`, a y in the guard): **HW OK** 2026-12-18
- Sound over Wi-Fi from the test app (`n3ds_audio_capture input="link"`): **HW FAIL** 2026-12-18 (the request file write into the
  probe folder fails, not_in_place; fix built, retry next sitting)
- Screenshots, waits, stereo depth, debugger reads, recipes: built (see the sitting results files)

## Planned
- Unattended console: left on at HOME, an agent installs, updates, removes and tests its app with nobody there
  (`docs/rosalina-mcp/UNATTENDED-PLAN.md` rev 3 with Guy's answers; first briefs ready)
- No guard window for daily work (background keeper + a policy Guy writes once): planned in the unattended plan
- Take over a title FBI installed: planned (Guy deletes it once, then the link owns it)
- Fix: the guard's `g` key can land on another session's server: planned (unattended plan)
- Screen stream (n3ds_stream_start / watch): **HW FAIL** 2026-12-18 — first hardware try, 0 frames ("no frame for 5 s") with the test app moving; link stayed up; on both builds. Fix built (time-skew check), needs PC build + hardware check.
- Module updates with no A press, with automatic rollback if the new build fails: planned (`AUTO-UPDATE-PLAN.md`, draft 2, re-check asks 12 edits)
- Touch in the Rosalina menu (tap a line to choose it): planned, being built (`ROSALINA-TOUCH-PLAN.md` rev 1)

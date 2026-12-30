# Status (2026-12-30)

Version 0.1.0, released 2026-12-30 as source only. This page says what has been tried on a real console. A test on a computer, against a fake
console or an emulator, does not count here. Consoles: New 3DS XL, New 3DS and Old 3DS, Luma3DS v13.4, **with the
optional module installed** (builds up to 5017).

States: **worked** (on a real console), **failed** (tried on a real console, did not work), **not tried** (built, with no
dated console result). [docs/FEATURES.md](docs/FEATURES.md) is the short running list.

## Known open faults

- **2026-12-30: a New 3DS and an Old 3DS both crashed at the HOME Menu** during a session, a few minutes after an install
  of an app. The cause is not known and nothing is proven about it. No crash text was noted.
- **2026-12-26: a console crashed at a second install**, made while the installed test app was open and asking for free
  memory twice a second (a likely cause, not proven). The cure is in the module (build 5016 and later) and in the test
  app. It has **not** been checked on a console: the consoles still ran older builds on 2026-12-30. Later installs that
  replaced an app went through (2026-12-26 with no app open; 2026-12-30).

## Features

| Feature | State | When and where | Note |
|---|---|---|---|
| Button presses and the HOME Menu cursor over Wi-Fi | worked | 2026-12-29 New 3DS XL; 2026-12-30 New 3DS, Old 3DS | |
| Screenshots of both screens | worked | 2026-12-29 New 3DS XL; 2026-12-30 New 3DS, Old 3DS | a 3D shot gave one eye only (2026-11-19, New 3DS XL); the fix is not re-run |
| Two consoles in one call (`n3ds_together`) | worked | 2026-12-30 New 3DS and Old 3DS | |
| Live view of the screens | worked | 2026-12-26 New 3DS XL; 2026-12-30 New 3DS, Old 3DS | with an app in front both screens gave no frames on build 5003 (2026-12-26); the fix is not re-run |
| Touch (`n3ds_touch`) | worked | 2026-12-29 New 3DS XL, New 3DS, Old 3DS | an icon chosen and opened, HOME Menu pages turned, a map used inside an app |
| Swipe, circle pad, C-stick | not tried | | the Old 3DS has no C-stick |
| Install your own app over the link (new title) | worked | 2026-12-26 New 3DS XL; 2026-12-29 New 3DS, Old 3DS | |
| Install over an app the link installed | worked | 2026-12-26 New 3DS XL; 2026-12-30 New 3DS | see the 2026-12-26 crash above |
| Install over a copy another installer put there | failed | 2026-12-18 New 3DS family | refused: the link does not own it |
| List installed titles | worked | 2026-12-18 New 3DS family | |
| Remove a title | not tried | | |
| Open an app so it comes to the front | not tried | | earlier start values left the app behind the HOME Menu (failed, 2026-12-26); the new way is not run |
| Close an app over the link | failed | 2026-12-18 New 3DS family | the reopened app froze; closing is left to a person |
| Restart the console | worked | 2026-12-18 New 3DS family; 2026-12-26 New 3DS XL | |
| Update the module over the link (a person presses A) | worked | 2026-12-18 New 3DS family; 2026-12-26 New 3DS XL | |
| Module update with nobody at the console | not tried | | |
| Power off, clock setting, dark screens, wireless off | not tried | | |
| Write a file to the SD card, check a path | worked | 2026-12-18 New 3DS family | 17 bytes, read back |
| List a folder | worked | 2026-12-26 New 3DS XL; 2026-12-29 New 3DS XL, New 3DS, Old 3DS | |
| Make a folder, rename a file | worked | 2026-12-29 Old 3DS | |
| Remove a file or folder, copy a folder | not tried | | |
| Upload a folder tree (`n3ds_tree_put`) | failed | 2026-12-29 Old 3DS | refused: the module could not read the battery; download not tried |
| Hash a small file (`n3ds_hash`) | worked | 2026-12-29 New 3DS XL, New 3DS; 2026-12-30 Old 3DS | |
| Hash a 512 MB file (`n3ds_hash`) | failed | 2026-12-29 Old 3DS | the link was lost |
| Pairing a computer with the module | worked | 2026-12-02 New 3DS family | |
| Runs with a verdict, accept an app's manifest | worked | 2026-12-18 New 3DS family | |
| Guard as a Mac app | worked | 2026-12-29 New 3DS XL | quitting it by a signal hung |
| Unattended rules and keeper | worked (start only) | 2026-12-29, three consoles | the acceptance session is not done: experimental |
| Debugger: attach to your own app, threads, registers, read a variable | worked | 2026-12-02 and 12-03 New 3DS family | |
| Debugger: hang check, backtrace names, continue past a deliberate break, memory reads after a break | failed | 2026-12-02 and 12-03 New 3DS family | one stopped app froze the console until a power-off |
| Sound capture over Wi-Fi | failed | 2026-12-18, 12-26 New 3DS family | a longer time limit is in the code, not re-run |
| Sound capture by cable | failed | 2026-12-26 New 3DS XL | noise only |
| Run a `.3dsx`, app-test helpers (hold, restart, wait for a value, sheets) | not tried | | |
| Watch and record the screens (`n3ds_watch`, `n3ds_record`) | worked in part | 2026-12-26, 12-29 New 3DS XL | 9 of 17 calls worked, 8 lost the link |
| Recipes, stress runner, console groups | not tried | | |
| Kit app tools for save data | not tried | | |

## Tests on the computer

The test suite runs against fake console servers on the computer (`tests/`); some tools also run on a headless
emulator.

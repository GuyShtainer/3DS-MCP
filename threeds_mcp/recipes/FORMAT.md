# Recipe format 1

A recipe is a strict TOML file, `<name>.toml`, addressed as `<app>/<name>`. It is read with `tomllib` only. Every
string is printable ASCII, the file is at most 64 KiB, an unknown key is refused (named), and no value is an
expression. The code is `schema.py` (parse), `steps.py` (the step table), `plan.py` (match to a manifest and a server)
and `loader.py` (find the file). The design is `docs/phase4/PLAN.md` section 4.

## Where recipes live

1. the repo: `<repo_dir>/<app>/recipes/<name>.toml`;
2. the state dir: `<state dir>/recipes/<app>/<name>.toml`;
3. each `recipe_dirs` entry of `console.toml`: `<dir>/<app>/<name>.toml` (absolute, owned by you, not group- or
   world-writable). The same `<app>/<name>` in two places is refused as ambiguous.

## Header

| key | meaning |
|---|---|
| `format` | `1` |
| `name` | equals the file name (1 to 32 of `a-z 0-9 _ -`) |
| `revision` | 1 or more |
| `title` | optional, up to 80 characters |
| `app`, `title_id` | the manifest's name and 16-hex title id; the plan checks both |
| `manifest_digest` | optional, pins the manifest's widening digest |
| `max_run_s` | 300 to 10800, default 3600 |
| `catch` | default of every `launch` step's `catch` key, default false |
| `[build]` | `expect` = `input`, `any` or `none`; `input` names a `build_id` input; `require_proven` |
| `[inputs.<name>]` | `kind` = `cia`, `build_id` or `text`; `required`; `note` |

`needs` lists the features the recipe uses; this server has `repeat` and `irreversible`, any other name is `RECIPE_HIDDEN`. A recipe with
`[[repeat]]` must say `needs = ["repeat"]`. A recipe with a step that changes the console for good (`reset`, `threedsx`, and once built
`plugin`, `mod` and a `kit_save` that writes) must say `needs = ["irreversible"]`; the plan lists the guard windows those steps may open. `console` and `diff` as header keys are `RECIPE_INVALID`.
`emu_start = "<set>/<name>"` (optional) names the saved emulator state the emulator half of `n3ds_emu_vs_hw` starts from; the console path ignores it.

## Steps

`[[step]]` 1 to 64, then `[[finally]]` 0 to 16 (clean-up and observation kinds only; at most 300 s worst case).
Common keys: `do`, `id`, `note`, `on_fail` (`continue` only on observation kinds), `timed` (a label, or `true` for a
window of this one step), `console` (checked against the run's pinned console; never passed to a tool),
`skip_if_hidden` (camera only). A step's worst case is at most 1800 s and the run's lease under 120 minutes.

The step kinds and their keys are the table in `docs/phase4/PLAN.md` section 4.6 and the rows of `steps.py`
(`STEP_TYPES`); the two are held equal by `tests/test_r14_kinds.py`. A kind whose tool is not built (`plugin`,
`mod`, `kit_save`, `mem_*`) is `RECIPE_HIDDEN` naming the tool. `picture` (`n3ds_show_picture`: `file` or `qr_text`, `seconds`) and `sound`
(`n3ds_play_sound`: `file` or `tone_hz`, `seconds`) are host steps on LOCAL tools (group `all`; checks 5 to 7 are skipped), exactly one of the two sources each,
`seconds` above 0 and at most 60, `tone_hz` 20 to 20000, `qr_text` 1 to 256 characters; the run needs Guy's `n3ds_sitting_consent(what="stimuli")` yes first. `return_to`, `cheats` and `replay`
are `RECIPE_INVALID` with their own words, and no step name matches the online pattern (`online`, `multiplayer`,
`matchmak`, `trade`, `leaderboard`, `netplay`, `friend`).

A `threedsx` step (`file`: a `text` input naming a `.3dsx` in the app's repo; `args`; `stdio`; the route is always `3dslink`) runs the file
inside the Homebrew loader's host title. After it, `close`, `processes` and `catch_end` cannot prove it ended, so the state stays unknown
and held reads stay refused for the rest of the run. A screen step after `reset` or `threedsx` needs a new `context` or `launch`.

## Catch rules (check time, `RECIPE_INVALID`)

- A catch opens at a `catch` step or at a `launch` whose `catch` resolves true (its key, else the header's; false in a
  timed window). It ends at `catch_end` or `close`. A `close` with the catch live ends the catch first with a plain
  `catch_end` (a stopped app is let run on first with `n3ds_continue`, or `n3ds_step_over_break` at our own breakpoint; a
  fault stop is not continued, and the end text names the power button).
- `close` never closes the app from here: on a console the app is closed by the person from HOME (press HOME, tap Close,
  confirm). `n3ds_kill` is refused `close_from_home` while the app is listed, so the runner asks the person once per run
  (the guard question, 60 s; in the finally only if it fits the time left), then runs the step once more. A yes and an app
  that is gone is OK and the steps after it run. No answer, a no, no guard, or still listed keeps the refusal: the run ends
  UNPROVEN and says the app may still run. The emulator closes the app itself and is unchanged.
- `hang`, `break`, `watchpoint`, `var` and `wait_global` need a live catch. `hang` takes `seconds`, `source` and `expect` (`hung` | `alive`; without it the step passes either way; with it, an answer that differs is FAILED `expect_failed`, and `expect` is never sent to the tool). `install`, `save_copy`, `kit_save`, `reset` and `threedsx` cannot run under one.
- A recipe that can open a catch needs `catch_end` or `close` in `[[finally]]`; one with `override` needs
  `override_clear` there. A finally `catch_end` takes no `kill_if_stopped` key.
- `break`, `watchpoint` with `on = true`, and a main `catch_end` with `kill_if_stopped = true` need the flag
  `gdb_kill`: with it off the plan answers `FLAG_OFF`.
- A `wait_global` step polls a global of the caught app (`n3ds_wait_for_global`). Keys: `name` (a manifest symbol, 1, 2, 4
  or 8 bytes), `op` (`eq` | `ne` | `ge` | `le` | `changed`, default `eq`), `value` (a whole number; needed unless `op` is
  `changed`, where it defaults to 0 and is ignored; `ge` and `le` take 0 or more; it must fit the symbol's size; TOML
  integers are signed 64-bit, so an 8-byte unsigned value above 2^63 - 1 cannot be written: wait on it with `eq`/`ne`
  as its negative two's complement, never with `ge`/`le`),
  `timeout_s` (1 to 120) and `poll_ms` (50 to 60000). The console gate is held for the whole wait, so any input the wait
  needs must come from a K9b script armed before it. The plan prices it `timeout_s` + 42.5 s at the default calibration.
  In a `[[repeat]]` body at `every_s = 90` it wants `every` of 5 or more to keep the lease under 120 minutes.
  A symbol that is not 1, 2, 4 or 8 bytes, a negative `ge`/`le` value and a value that does not fit are refused at check
  time (`RECIPE_MISMATCH`, `RECIPE_INVALID` for the sign).
- A `var` step's `check` (`{op, value}`, no `advances`) is evaluated like `expect_memory`'s, on the integer `value` that
  `n3ds_var` returns for a 1, 2, 4 or 8 byte read. A false check is FAILED `EXPECT_FAILED`; a read with no integer
  `value` (a longer variable) is FAILED too, never a pass.
  The value is the raw unsigned integer (an `i32` holding -1 reads 4294967295, so `< 0` is never true). At check time
  a `var` check whose `value` is not a whole number or is negative, or whose read is not 1, 2, 4 or 8 bytes (the read is
  `length`, or the symbol's size minus `offset` when `length` is 0 or absent), is refused (`RECIPE_MISMATCH`).
- `crash_check` needs no catch: the runner picks the catch log or the error-screen check by the catch's state.

## Evidence key

The test app's `look`, `smoke` and `fail` recipes press **X** and count its `down` rows in `edges.csv`. The key is
chosen so no tooling presses it: the screenshot macro holds the Rosalina combo, which outside an inert app must include
Y (`config.py`), so Y is out; A and B open and close menus and tails; START is the app's exit chord and leaves the peer
screen; ZL and ZR are not on the base pad path. X is pressed only by `n3ds_ir_health`, which no shipped recipe uses, and
the test app acts on it only under the L+R mode chord. A new shipped recipe that counts a key must pick one of the same
kind and keep this paragraph true.

## Held logs

`mark`, `expect_log`, `pull` and `health` read logs the app may still be writing. A held step needs an earlier proof in
its list (`close`, `install`, or `processes` with the app absent), and between the proof and the step only `close` and
`install` may act. `health` needs the flag `log_read_running`; `fsmatrix.csv` is always held.

## The `expect_log` number check

`check = { number = { after, op, value, which, skip_first, skip_last } }` reads the number right after the text `after`
in each complete line of the window that holds it (`-12`, `29.8`). `op` is one of the `lines` operators, `value` a whole
or decimal number, `which` is `all` (default), `any` or `last`; `skip_first` and `skip_last` (0 to 100, default 0) drop
that many of THOSE lines from each end before reading. No such line, no line left, or a left line with no number there is
false, never a pass. So is a figure with more behind it that would make it another number: a letter, digit, `_` or `-`
(`0x2`, `1e5`, `29abc`, `5-30`), a `.` or `,` with a digit after it (`1.2.3`, `30,5`), or one over 40 characters; put a space
before a unit (`3 ms`). Example, the speed holds 29 or more:

```toml
check = { number = { after = "fps ", op = ">=", value = 29, skip_first = 1, skip_last = 1 } }
```

`min_lines` (1 to 1000, default 1) is the fewest lines that must be left after the skips; with fewer the check is
false, so a window that logged almost nothing cannot pass.

In a speed window use `mark`, then the hold, then `expect_log` with the skips: the debugger's reads before and after a
hold disturb the first and last lines.

## `hold`, `wait_value`, `home_back`

```toml
[[step]]
do = "hold"                  # n3ds_hold: hold the script, sample while it is held; HOME is never part of it
steps = [{ buttons = ["R"], ms = 2000 }]
samples = [{ ms = 500, read = ["g_score"] }, { ms = 1500, read = ["g_score"] }]
check = { symbol = "g_score", op = "changed" }
```

A sample that failed or did not fall wholly inside the hold fails the step, with or without a `check`; so does a hold whose
sample times are only estimated. "Inside" is inside one stretch of held input, 200 ms from both of its ends: a neutral step
ends the stretch. A hold that holds nothing, or a sample whose `ms` lies in no held stretch, is not planned. `check` is read
on the host and never sent: `changed` and `same` compare the first and the last sample, the other operators read the
last one. The manifest's `max_hold_ms` bounds the script.

```toml
[[step]]
do = "wait_value"            # n3ds_wait_value: the app runs, the value is polled
name = "g_score"
op = "ge"
value = 10
timeout_s = 20
```

A match that the first read already met is FAILED, unless `op` is `changed` or the step says `already_ok = true`. For
`changed`, start the wait before the action can end, or read the value first: a change that happened before the first
read is not seen.

```toml
[[step]]
do = "home_back"             # n3ds_home_and_back: HOME, then the same app again; the guard asks first
away_s = 5
```

A `home_back` whose reads fail after a HOME press is FAILED with a picture of each screen when the link can take them, so the
recipe stops and the pictures show where the console is; without both pictures it is UNKNOWN and latches (the app may be
suspended). One whose frames stand
still after the second press is FAILED, and the app is left suspended.

## The network fixture: `net`, `net_fixture`, `expect_net`

For an app of our own that talks to its own test server: the recipe has a stub of that server run on this computer for
one run.

The manifest (`app.toml`, not the recipe) opts in with one key:

```toml
net = { address_file = "sdmc:/3ds-mcp/demo/net.txt" }
```

The run writes the stub's address into that file, and the app reads it. `address_file` is the only key; it is a `.txt`
path of at most 96 characters, below one of the manifest's `writable` folders and outside the probe folder tree. The
manifest is refused if it breaks one of these, or if its title id is not one of our own builds
(`net_not_own_build`, the list is `tools/own_title_ids.txt`; a declared `repo` does not count). A set `net` key is part
of the manifest's widening digest.

```toml
[[step]]
do = "net_fixture"           # start the stub with a script, then put the address file: before the first launch
script = "basic"
[[step]]
do = "launch"
[[step]]
do = "press"
buttons = ["A"]
[[step]]
do = "expect_net"            # judge the stub's counters
service = "api"
route = "GET /ping"
count = 1                    # op defaults to "ge"
[[step]]
do = "net_fixture"           # switch the running stub to another phase
phase = "outage"
```

`net_fixture` (`n3ds_net_fixture`, `n3ds_put`) takes exactly one of:

- `script`: a name of 1 to 32 of `A-Z a-z 0-9 _ -`, not starting with `_` or `-`. A recipe has one such step, before
  the first `launch`, `catch`, `reset` or `threedsx`. It needs the manifest's `net` key.
- `phase`: a name of the same form, or `""` to clear the phase.

`expect_net` (`n3ds_net_fixture`) is an observation step:

| key | meaning |
|---|---|
| `service` | required, a name of the same form |
| `route` or `exchange` | one of them at most: a route id (1 to 128 printable characters) or an exchange name |
| `count` | a whole number from 0 to 1000000000 |
| `op` | `eq`, `ge` (default) or `le`; only with `count` |
| `since` | `start` or `last` (since the run's previous check) |
| `unexpected_ok` | `true` or `false` |
| `faults_served` | `{ op = "eq" \| "ge" \| "le", value = n }`, both keys |

Neither kind may be in `[[finally]]`. The plan also refuses (`RECIPE_INVALID`): `phase` or `expect_net` before the
`script` step, a net step in a recipe with `emu_start`, and any step that reads the `address_file`. A `script` step
with a manifest that has no `net` key is `RECIPE_MISMATCH`.

## A whole recipe

For an invented app `demo`. It needs the flag `log_read_running`, because its speed lines are read while the app runs.

```toml
format = 1
name = "speed"
revision = 1
app = "demo"
title_id = "000400000F3DE7E0"

[build]
expect = "any"

[[step]]
do = "launch"
[[step]]
do = "screenshot"
[[step]]
do = "build"

[[step]]
do = "hold"
steps = [{ buttons = ["R"], ms = 2000 }, { buttons = ["R"], ms = 2000 }, { buttons = ["R"], ms = 1000 }]
samples = [{ ms = 500, read = ["g_score"] }, { ms = 2500, shot = "top" }, { ms = 4500, read = ["g_score"] }]
check = { symbol = "g_score", op = "changed" }

[[step]]
do = "mark"
log = "sdmc:/3ds-mcp/demo/speed.txt"
[[step]]
do = "hold"
steps = [{ buttons = ["R"], ms = 2000 }, { buttons = ["R"], ms = 2000 }, { buttons = ["R"], ms = 2000 }, { buttons = ["R"], ms = 2000 }, { buttons = ["R"], ms = 1500 }]
[[step]]
do = "expect_log"
log = "sdmc:/3ds-mcp/demo/speed.txt"
since = "mark"
check = { number = { after = "fps ", op = ">=", value = 29, skip_first = 2, skip_last = 2, min_lines = 4 } }

[[step]]
do = "mark"
log = "sdmc:/3ds-mcp/demo/speed.txt"
[[step]]
do = "hold"
steps = [{ buttons = ["R"], ms = 2000 }, { buttons = ["R"], ms = 2000 }, { buttons = ["R"], ms = 2000 }, { buttons = ["R"], ms = 2000 }, { buttons = ["R"], ms = 1500 }]
[[step]]
do = "expect_log"
log = "sdmc:/3ds-mcp/demo/speed.txt"
since = "mark"
check = { number = { after = "fps ", op = ">=", value = 29, skip_first = 2, skip_last = 2, min_lines = 4 } }
```

A speed window has no reads and no pictures. Put and hash saves outside the recipe with `route="link"`, because the
default may fall back to FTP.

## Timed windows

Consecutive steps with the same `timed` label are one window: only `press`, `sequence`, `touch`, `swipe`, `home`,
`sleep` and `launch` may be in one, and it needs `n3ds_quiet` (group `all`). One `n3ds_recipe_next` runs one step or one
whole window.

## Repeat (the soak run)

```toml
needs = ["repeat"]
max_run_s = 10800          # a soak outlives the 3600 s default

[[repeat]]
times = 40                 # 1 to 120 passes
every_s = 90               # 10 to 600 seconds between pass starts

[[repeat.step]]
do = "preflight"
[[repeat.step]]
do = "expect_probe"
what = "counters"
[[repeat.step]]
do = "screenshot"
every = 5                  # runs on passes 0, 5, 10 ...; at least one step must have every = 1

[[finally]]
do = "soak_summary"
```

- The block runs after the `[[step]]` list and before `[[finally]]`. One block; 1 to 8 body steps from `screenshot`,
  `expect_probe`, `hang`, `health`, `preflight`, `var` and `wait_global`. No input step, no nested block, no `ask_human`; anything else is
  `RECIPE_INVALID`.
- **One pass is one `n3ds_recipe_next`.** The call for pass k sleeps to its mark (start of pass 0 plus k times `every_s`,
  never more than `every_s`), then runs the pass. A pass that starts after its mark is `late` (counted, never moved: the
  marks are absolute). One call (the sleep, the pass, the finally reserve) must fit 600 s, or the recipe is `RECIPE_INVALID`.
- The plan unrolls the block (at most 1,024 steps; the step ids read `<id>-p<pass>`). The lease is the sum over the passes of
  the larger of `every_s` and the pass's worst case, plus the other steps and the finally. `n3ds_recipe_check` notes the
  passes that may be late. Stop rules are unchanged: a refused or failed step ends the run and the finally runs.
- Each pass appends a line to `recipe/soak-passes.jsonl` (probe counters, hang verdict, battery, screenshot names and
  SHA-256) and touches the run's own live catch (`CatchSession.touch()`), so the 30-minute idle release never ends a
  catch that a long soak keeps open. An ended or lost catch is never revived.
- `soak_summary` (a `[[finally]]` step, tool `n3ds_soak_summary`, group `all`) writes `recipe/soak-summary.json`: frame p50 and
  p99 per pass, the heap high-water mark and its slope per 10 minutes, the battery drop, hang verdicts, late and missed
  passes. `results.json` carries one `repeat` entry (its worst class), `summary.json` a `repeat` block of counts and the SHA-256
  of the two files.

## The sheet file

An app's test sheet is `<app>.sheet.toml`, beside the app's recipe folder (the loader ignores it). Each `[[row]]` is one
recipe. `n3ds_sheet` reads the stored runs and says per row `passed`, `failed` or `open`, and which row comes next; it
sends nothing to the console. The newest run of the row on the sheet's build decides. A row with a `person` is never
`passed` by the machine: the verdict is `open` until a person judges. A row has exactly one of `recipe` and `blocked`.
Row keys: `id` (a-z 0-9 -, unique), `title`, `recipe`, `person`, `blocked`, `evidence`. Evidence kinds name what the run
folder must hold: `log` (a file of the app's log saved in the run's `files/`), `shots` (a `shot-*.png` that starts with a
picture's first bytes), `values` (a step in `recipe/steps.jsonl` that read the app and checked a value), `hash`
(recipe/recipe.sha256); an empty file never counts, and a pass with a kind missing is `open`. The 24 hours of the default `since` run on the host's clock (the one the run folder names carry), never the console's. A row with
no run in the window whose newest older run failed or is unknown is `open` and not offered as `next`; its text says to call with an
earlier `since`. A row whose recipe is missing or does not load is `open` ("recipe missing", "recipe invalid") and never offered. A
`build` that no run has is refused. At most 40 rows; an unknown key is an error that names it.

```toml
schema = 1
app = "demo"

[[row]]
id = "cstick-turn"
title = "The C-stick turns the camera"
recipe = "cstick_turn"
person = "The turn looks smooth and goes the right way"
evidence = ["values", "shots"]

[[row]]
id = "second-menu"
title = "The second menu opens"
blocked = "needs the test save"
```

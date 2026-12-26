# Running recipes in CI: `3ds-mcp run`

`3ds-mcp run` runs your recipes without Claude and ends with an exit code and, if you ask, a JUnit XML file and a
Markdown file. A CI job can read both. It has three modes; you name exactly one.

```
3ds-mcp run testapp/look testapp/smoke --emulator --input cia=app.cia --input build_id=0123456789ab+kit --junit out.xml --md out.md
3ds-mcp run 20261215-look 20261215-fail --report --junit out.xml
3ds-mcp run 'testapp/*' --list
```

Put the recipe names first, then the options. A recipe is `<app>/<name>`, or a glob such as `testapp/*`. Only recipes
that load cleanly match; an empty glob, a wrong name or a name found in two places stops with exit 2 before anything runs.

## The three modes

| Mode | What it does | Needs |
|---|---|---|
| `--emulator` | Runs each recipe on the headless emulator, one after another. | The app's manifest, and the emulator build (`MCP_EMU_BUILD`). A manifest nobody accepted in the guard window is enough here, because nothing reaches a console; the result then says "manifest not accepted". No console, no guard, no machine lock. |
| `--report RUN...` | Reads run folders that are already finished (made by the `n3ds_recipe_*` tools) and writes the reports. `--console ID` reads that console's runs folder; without it, `n1`'s. | Nothing: no guard, no socket, no console. Works inside Claude Code too. |
| `--hardware` | Runs each recipe on the console, one after another, in its own binding: it asks the guard for `g` only, for at most 120 min (`--bind-wait S`, at most 900, is how long it waits for you to press it). `--console ID` picks the console when several are set up (with one set up, whatever its id, you can leave it out); `--take-over` lets it bind over another client's lease. A terminal only, never inside Claude Code. Never bind a `3ds-mcp run` you did not start. | The guard window running, a console that is set up with its calibration accepted, and nobody else holding it. |

The emulator mode never proves timing: the reports say "Not judged: timing". A step the emulator cannot do is skipped and
the recipe is UNPROVEN, never PASS. Whether a recipe really passes on the console is a console run's answer, not the emulator's.

`--list` prints the chosen recipes with their public names and each plan's lease need ("planned against: full catalog
(estimate)"). It runs nothing, writes nothing and needs no mode.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Every recipe PASS (UNPROVEN counts as PASS only with `--allow-unproven`). |
| 1 | At least one FAIL, or a difference with `--fail-on-diff`. |
| 2 | Usage, or refused before any recipe ran: a bad name, a glob that matches an ambiguous recipe, a recipe that cannot be planned, a bad `--baseline`, `--hardware` inside Claude Code or without a terminal, `--host` with `--hardware`, `--console` with `--emulator` or `--list`, several consoles set up and no `--console`, a recipe with a picture or sound step under `--hardware`, or `--report` given an emulator run folder ("run <name> is an emulator run; report mode takes console runs only"). |
| 3 | UNKNOWN: a latch was set, or any step of a run ended UNKNOWN (report mode reads each step's row, not only the run's verdict; on the emulator nothing latches but the batch stops all the same). `--allow-unproven` never passes it. A person clears a latch in the guard; nothing here does. |
| 4 | Not run, for infrastructure: no emulator build, the emulator is busy or gone, a report file, the batch index or the runs folder could not be written, SIGINT or SIGTERM. With `--hardware` also: the console is not set up, another process holds it (lock) or has a run open, it is pinned, the guard is not running or too old, another client has the lease, the calibration is not accepted, nobody pressed `g` in time (bind), the lease is too short for the batch (or the batch needs more than one grant covers), or a recipe's start or end was refused. |
| 5 | Only UNPROVEN besides PASS, without `--allow-unproven`. |
| 6 | The runner itself failed (a bug). The cleanup ran; a scrubbed traceback is on stderr. If the batch had started, its index and reports are still written, with the recipes not judged listed as not run (cause `stopped`). |

When several apply the order is 3, 6, 1, 4, 5, 0.

## Options

- `--input KEY=VALUE` (repeatable) goes to every chosen recipe that declares it; one that no chosen recipe declares is refused. The emulator switches `audio`, `plant` and `emu_start` are refused.
- `--stop-on-fail` stops after the first FAIL. The default runs every recipe. An UNKNOWN step always stops the batch: the recipes after it are listed as not run (cause `stopped`).
- `--junit FILE`, `--md FILE`: the reports. A file is written whole or not at all.
- `--baseline BATCH|last` compares each recipe with the same recipe (same name and same file hash) in an earlier batch of the
  same kind, and prints the counts. `last` is the newest earlier batch. An emulator batch is never compared with a console
  batch. The same recipe run twice in one batch is compared occurrence by occurrence; pairs that cannot be compared are counted as "incomparable". `--fail-on-diff` turns a difference into exit 1. A comparison never changes a verdict.

## What is kept and what is printed

Every recipe keeps its normal run folder, and each batch gets one private index under the runs folder (`_batches`), with the
run folder names. The index is never printed. The reports and everything on the screen show only public names: a recipe from
the repo as `<app>/<name>`, any other as `local/<8 hex>`, with its verdict, a reason code (always one fixed code) and a step number, and no free
text from a recipe that is not from the repo. A repo recipe may also carry a scrubbed `detail` text (a JUnit property). Names
are replaced as whole words only, so a local recipe called `look` does not change `testapp/look`. Paths, addresses and ids are replaced before anything is printed.

## Safety notes

- **A latch on any console stops a hardware batch.** With several consoles on one guard, the guard reports one latch for all
  of them, so a latch set by another console stops this batch too (exit 3). That is deliberate: it errs on the safe side. Clear
  it in the guard window, then start again.
- **Picture and sound steps need a person.** Such a step asks for a yes (`n3ds_sitting_consent`) that this runner never gives,
  so `--hardware` refuses a batch that holds one before anything is sent. Run that recipe with `n3ds_recipe_start` in a session.
- **Never bind a `3ds-mcp run` you did not start.** The guard window can show a bind request from a `3ds-mcp run` client.
  If you did not start one, do not grant it: a grant gives that client the console for the whole lease.
- **No `/mcp` during a runner batch.** A server that starts while a batch holds the console can take the link away from it, and
  the batch then ends UNKNOWN. Wait for the batch to finish before you restart or reconnect the MCP server.
- In CI, only `--emulator` and `--report` apply. Neither needs a person at the keyboard.

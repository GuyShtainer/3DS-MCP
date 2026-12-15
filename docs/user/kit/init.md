# `3ds-mcp init`: a first manifest and recipe from your built files

`3ds-mcp init <project>` reads what you built and writes two files into the state folder: a manifest and a starter
recipe called `smoke`. It never builds, never runs `make` or git, never touches your Makefile, RSF or `.gitignore`, and
needs no console. Nothing is written under your project.

```
3ds-mcp init /path/to/my-app --dry-run      # print both files and the check; write nothing
3ds-mcp init /path/to/my-app                # write them
```

Then ask for the manifest to be accepted (`n3ds_manifest_accept <name>`; the guard window on your computer asks you once)
and check the recipe (`n3ds_recipe_check <name>/smoke`).

## What it reads

Values come from the built file first: the title id and process name from the built `.cia`, never from `APP_TITLE`.
It reads the Makefile (`TARGET`, `APP_TITLE`, `RSF`, makerom `-D` defines), the RSF, the build record and the ELF, and it
tells you in a `WARN` line when they disagree with the build. It finds your repo by walking up to the first `.git`.

| Kind | When | Written |
|---|---|---|
| `cia` | a built `.cia` | manifest and the install-launch-look-close recipe |
| `two-core` | the built `.cia` has the core-2 bit | the same; with a probe in the ELF, the probe recipe |
| `3dsx` | only a `.3dsx` (give `--title-id`) | manifest and a send-and-run recipe (it declares `needs = ["irreversible"]`) |
| `plugin-target` | `--kind plugin-target --target-cia <the title's .cia>` | manifest and a launch-look-close recipe; an encrypted `.cia` is refused (most retail ones are): pass `--title-id` and `--process-name` instead |

Pick the kind yourself with `--kind`. Other flags: `--name`, `--cia`, `--3dsx`, `--elf`, `--rsf`, `--makefile`,
`--title-id`, `--process-name`, `--boot-log <sd path>`, `--kill-safe`, `--state-dir`.

## What it never does

- It never overwrites a file. If a target exists, or another manifest has the same name, title id or process name, it stops
  and names the clash; move or delete the old file and run again.
- It never invents a title id: a `.3dsx` needs `--title-id` (or an RSF `UniqueId`).
- `kill_safe` is `false` unless you pass `--kill-safe`: only you know whether a kill loses nothing.
- It refuses a state folder inside your project's git folder or this server's checkout.
- If your Makefile has no `build-record` target, it writes the lines to paste into `<state dir>/init/<name>/build-record.mk`
  ([build-record.md](build-record.md)). Symbol reads need your ELF copied to `<state dir>/elf/<title>.elf` after each build; init
  prints the command and copies nothing.

Printed paths use the labels `<state dir>`, `<project>` and `<repo>`, never a real folder.

## Exit codes

| Exit | Meaning |
|---|---|
| 0 | written (or a dry run) and the check passed |
| 1 | an OS error writing the state folder (an input file that cannot be read is refused, exit 2) |
| 2 | usage, or refused: the first error line starts `init: usage:` or `init: refused <field>:` |
| 4 | the generated files failed the loader or the plan check (a bug in init; nothing written) |

Exit 3 is never used: in this command line it means UNKNOWN.

# debugprobe ABI 1.7

This is the contract between the C probe (this directory) and the Python side (`threeds_mcp/appprobe/`). It is the
plan's section 4 (v3) written out, plus the choices the plan left open (marked **Choice**). The golden files in
`tests/golden/` pin every layout; `tests/` round-trips each of them byte for byte. All integers are little-endian.

## Versioning

- `abi_major` changes only when a field moves or changes meaning. A reader refuses an unknown major.
- `abi_minor` grows when a field is appended into reserved space or a section grows at its end. A reader uses only the
  fields it knows and treats fields an older minor lacks as absent.
- Section offsets and sizes come from the header, never from constants.
- Request and response records carry `version` 1.
- This directory carries a semantic version tag (`v1.0.0`); apps vendor it at a tag.

## Where the state lives

One object in `.bss`, `mcpprobe_mailbox` (8-byte aligned, never packed), laid out as

| Offset | Size | Section |
|---|---|---|
| 0x0000 | 0x100 | header |
| 0x0100 | 0x800 | counters |
| 0x0900 | 0x920 | pub snapshot |
| 0x1220 | 16 + log size | log ring (default 16 KiB: 0x1220 + 16 + 16384 = 0x5230) |
| after the log | 32 + frame capacity, or 0 | frame section (default capacity 288 000) |

`total_bytes` equals the ELF symbol size. Every 64-bit field sits at an offset that is 0 mod 8 (static asserts in
`core/mcpprobe_abi.h`; `mcpprobe_mailbox` itself is `aligned(8)`). 64-bit values are written with `__atomic` stores and read
with `__atomic` loads (`ldrexd`/`strexd` on the ARM11).

## Header (0x100)

| Off | Type | Field | Meaning |
|---|---|---|---|
| 0x000 | char[4] | magic | `MCPB` |
| 0x004 | u16 u16 | abi_major abi_minor | 1, 2 (1.0 apps wrote 1, 0; 1.1 apps 1, 1) |
| 0x008 | u32 | header_bytes | 0x100 |
| 0x00C | u32 | total_bytes | the whole mailbox |
| 0x010 | u32 | boot_nonce | nonzero, per `mcpprobe_init` (tick mixed with the build id) |
| 0x014 | u32 | state | bit 0 ready (`mcpprobe_start` called), 1 hushed, 2 frame_capable, 3 files_ok, 4 init_error, 5 busy (some `mcpprobe_busy(1)` is open), 6 suspended (the OR of two internal words: an `ONSUSPEND` and an `ONSLEEP`, see APT below) |
| 0x018 | u32 | poll_ms | compiled poll period |
| 0x01C | u32 | uptime_ms | probe clock at the last publish |
| 0x020 | u32 | polls | directory listings done |
| 0x024 | u32 | poll_errors | FS results other than success and "not found" (any FS call) |
| 0x028 | u32 | poll_wall_ms_total | sum of the wall time of all listings (the call plus the name scan; **Choice**: not the handling of a request) |
| 0x02C | u32 | poll_us_max | the longest listing, in microseconds |
| 0x030 | u32 | fs_calls | every FS call the probe made (counted when the call starts; a call the busy rule skipped is not counted) |
| 0x034 | u32 u32 | req_session req_seq | last accepted request |
| 0x03C | u32 | req_result | result of the last answer written (set when its rename succeeded) |
| 0x040 | u32 x4 | req_rejected req_expired req_superseded names_overflow | each request counted once, when its name is remembered (**Choice** for `names_overflow`: it counts every time a name found no slot of the 16, so it can grow per poll while the folder holds more than 16 distinct bad names) |
| 0x050 | u32 | hush_until_ms | probe-clock time the last hush ends (`t_check + arg x 1000`, fixed at its check); 0 = none yet; kept after it ends. If a wake ended it early, this is rewritten to the time it really ended |
| 0x054 | u32 x4 | hush_polls_at_start hush_polls_at_end hush_fs_calls_at_start hush_fs_calls_at_end | the proof counters |
| 0x064 | u32 | hush_count | hushes completed (advanced when a hush ends, not when it starts) |
| 0x068 | u32 | clock_epoch | bumped on an APT wake / restore, and on a tick vs `osGetTime` jump over `MCPPROBE_JUMP_MS` |
| 0x06C | u32 | chunk_us_max | the longest single FS write chunk (also the boot-block append) |
| 0x070 | u32 | op_us_max | the longest other FS op (listing batch, read, open, rename, delete, close, mkdir) |
| 0x074 | u32 | frame_copy_us_max | the longest render-thread frame copy (getter included) |
| 0x078 | u32 | hush_started_ms | probe-clock time the last hush was set |
| 0x07C | u32 | foreign_files | names in the folder the probe does not know, in the latest listing (a gauge) |
| 0x080 | char[64] | build_id | NUL-padded copy of `mcpprobe_build_id` |
| 0x0C0 | char[8] | proc8 | the folder name |
| 0x0C8 | u32 x2 | counters_off counters_bytes | |
| 0x0D0 | u32 x2 | pub_off pub_bytes | |
| 0x0D8 | u32 x2 | log_off log_bytes | |
| 0x0E0 | u32 x2 | frame_off frame_bytes | 0, 0 when frames are compiled out |
| 0x0E8 | u32 | pub_ms | compiled pub republish period |
| 0x0EC | u32 | answers_skipped | answers cut short because the busy rule or an APT suspend stopped an FS call mid-answer; each such request is taken back and retried at the next poll (counted once per cut). **Choice**: appended into reserved space before any release, so it is part of ABI 1.0 (no minor bump; the server decodes it, and the golden header is unchanged because the field is 0 there) |
| 0x0F0 | | reserved | zero to 0x100 |

`state` has several writers (the app's `busy`, the APT hook, the probe); every update is an atomic OR / AND.

## Counters (0x800)

| Off | Type | Field |
|---|---|---|
| 0x000 | u32 u32 | n_counters (<= 32), n_spans (<= 8) |
| 0x008 | u64 | frames (calls to `mcpprobe_frame_end`) |
| 0x010 | u32 | frame_us_last (time between the last two frame ends) |
| 0x014 | u32 | frame_us_max, reset **only** by a `reset` request |
| 0x018 | u32 | max_epoch: how many resets; every reset bumps it |
| 0x01C | u32[7] | hist of frame_us: < 15 / < 17.5 / < 20 / < 25 / < 33.5 / < 50 / >= 50 ms |
| 0x038 | | pad to 0x040 |
| 0x040 | {char[16] name; u64 value}[32] | counters; a name is at most 15 characters (longer ones are cut) |
| 0x340 | {char[16] name; u64 busy_ticks; u32 count; u32 max_us}[8] | spans |
| 0x440 | | the **v2 block** (ABI 1.1, below; the 1.2 fields run to 0x510); reserved to 0x800 (a 1.0 reader never looked here) |

**Choice** (units): `busy_ticks` is the sum of the span durations in **system ticks** (268 111 856 Hz on a 3DS; the
tick rate is a constant of the platform clock, not published in the mailbox), `max_us` is in microseconds. A server
computes the busy share as `busy_ticks / 268111856 / elapsed_seconds`. `frame_us_*` are microseconds.
A span has one start slot: two threads inside the same span at once are not supported. `mcpprobe_add` is
`__atomic_fetch_add`, so several threads may add to one counter.

## Pub snapshot (0x920)

| Off | Type | Field |
|---|---|---|
| 0x000 | u32 | pub_done (= n after the n-th copy finished) |
| 0x004 | u32 | pub_uptime_ms |
| 0x008 | | pad to 0x010 |
| 0x010 | 0x100 | copy of the header |
| 0x110 | 0x800 | copy of the counters |
| 0x910 | u32 | pub_begin (= n before the n-th copy starts) |
| 0x914 | | pad to 0x920 |

The writer sets `pub_begin = n + 1`, a full barrier, copies (each 64-bit word with `__atomic_load_n`), a full barrier,
then `pub_done = n + 1`. A reader reads in ascending address order and accepts the copy only if `pub_done == pub_begin`.
The probe republishes every `pub_ms` (memory only, also while hushed). A `hello` or `state` answer carries a copy the
probe makes at that moment (it never tears).

## Log ring

`{u32 head; u32 size; u32 lines; u32 dropped; char data[size]}` at `log_off`. `size` is a power of two (4-64 KiB,
default 16 KiB). `head` counts every byte committed (mod 2^32); a byte at absolute position `a` lives at `data[a & (size-1)]`.
A line is `"<ms> <text>\n"`, at most 160 bytes with the newline, printable ASCII (any other byte, including a newline in
the text, becomes `?`). A writer formats the line on the stack first, then takes the `LightLock` with **one**
`LightLock_TryLock`; if it fails the line is dropped at once and `dropped` is incremented. Under the lock it copies the
line, then advances `head` (release). `lines` counts committed lines.

**The ring rule for every reader**: read `head` (h1), the data, then `head` again (h2); keep only
`[h2 - size + 160, h1)` (a writer holding the lock may be writing up to one line past h2), and drop a partial first line
(up to and including the first `\n`) unless the window starts at 0. The probe applies it itself when it answers `state`.
Every position is mod 2^32, so each difference is a modular subtraction. One limit remains: `head` counts from 0 and
wraps after 4 GiB of log (about 26 million lines), and a reader cannot tell a head just past the wrap from a young ring,
so the first window after a wrap may be shorter than the ring and its first line may be partial. The probe reads the data
before it re-reads `head` behind an acquire fence (a seqlock reader: an acquire load orders only what follows it).

## Frame section (32-byte header + pixels), at `frame_off`

| Off | Type | Field |
|---|---|---|
| 0x00 | u32 | seq: odd while the render thread copies, even when stable |
| 0x04 | u32 u32 | session, seq of the request it answers |
| 0x0C | u8 u8 | screen (0 top, 1 bottom), eye (0 left, 1 right) |
| 0x0E | u16 | format: 0 RGBA8, 1 BGR8, 2 RGB565, 3 RGB5A1, 4 RGBA4 |
| 0x10 | u16 u16 | width, height as shown (400 x 240 top, 800 x 240 top in wide mode, 320 x 240 bottom) |
| 0x14 | u16 | layout: 0 = GSP (240-pixel columns, rotated), 1 = row-major |
| 0x16 | u16 | pad |
| 0x18 | u32 | bytes of pixels |
| 0x1C | u32 | app_frame (the `frames` counter at capture, this call included) |

**The shape is checked** (as H1 checks it): the getter's width x height must be 400 or 800 x 240 on screen 0 and 320 x 240
on screen 1, after the getter swapped libctru's 240 x N (so an unswapped 240 x 400 is refused). Any other shape is
answered NO_FRAME, so a getter bug reads as "no frame", not as a bad answer. `pad` is always 0.

**Why the frame cannot change while its answer is written** (the answer to H1's "re-read `seq` after the last chunk"): the
render thread claims a request with a compare-and-swap `pending (1) -> copying (2)` and hands it back `-> done (3)`; the
probe thread starts the answer only at `done`, and sets the state back to idle only after the answer's rename (or its
abandonment). Nothing else writes the frame section, and the render thread claims only from `pending`, so the section is
stable from `done` until the probe thread frees it. A second read of `seq` would always see the same value, so the probe
does not make it.

**Choice**: `layout` is always 0 (GSP). The getter of the C API returns width, height, format and the right-eye flag; it has
no layout output, so the probe never writes layout 1 (the value is reserved for a later minor). Bytes per pixel by format:
4, 3, 2, 2, 2. Capacity `MCPPROBE_FRAME_BYTES` (default 288 000); 0 compiles frames out (no section; every `frame`
request is answered NO_FRAME at once).

## Files in `sdmc:/3ds-mcp/probe/<proc8>/`

`<proc8>` is the first 8 characters of the process name and must match `[0-9A-Za-z_-]{1,8}`. Every number below is 8
lower-case hex digits.

| Name | Written by | Meaning |
|---|---|---|
| `req-<s>-<q>.bin` | server | the 64-byte request |
| `go-<s>-<q>-<exp>-<crc>` | server | the commit marker (never opened by the app); `<exp>` is the expiry on the app's probe clock (0 only for `hello`), `<crc>` is the request's CRC |
| `rsp-<s>-<q>.tmp` / `.bin` | app | the answer, written as `.tmp` and renamed |
| `scr-<s>-<q>.bin` | server | (1.2) an input script for a cmd 8 request: the script file format below. Written before the `req-` file of the same `<s>-<q>`; the app reads it, then deletes it with the request |
| `mic-<s>-<q>.bin` | server | (1.6) the microphone's file for a cmd 15 request (below). Written before the `req-` file of the same `<s>-<q>`; the app reads it and deletes it after its answer |
| `cam-<s>-<q>.bin` | server | (1.7) the camera's picture for a cmd 15 request of kind 2 (below), written and deleted as `mic-` is |
| `rec-<s>-<q>.bin` | app | (1.2) a finished input recording (cmd 9): the script file format below with magic `MCPT`. Written in place (not renamed): a zero header, the frames, then the real header, so a reader that sees the magic has the whole file; written after the recording's frames are all taken; `<s>-<q>` is the cmd 9 request's own; read it with `get_probe_answer` |
| `snd-<s>-<q>-<n>.tmp` / `.bin` | app | (1.4) one chunk of a sound capture (cmd 13), written as `.tmp` and renamed; `<s>-<q>` is the cmd 13 request's own, `<n>` the chunk number (all three 8 lower-case hex digits, 34 characters with `.bin`). The probe keeps the newest `MCPPROBE_SND_KEEP` (default 16, 4 to 64) of the current capture, and deletes `.tmp` files and chunks of older captures at each chunk. The scan ignores exact `snd-` names (they are not counted foreign) |
| `boot.txt` | app | the probe's own boot block, appended once per launch, when the app has none |

### Request record (64 bytes)

| Off | Type | Field |
|---|---|---|
| 0x00 | char[4] | magic `MCPQ` |
| 0x04 | u8 | version 1 |
| 0x05 | u8 | cmd: 0 hello, 1 state, 2 frame, 3 hush, 4 reset, 5 idle (1.1 or later: an app that reports minor 0 rejects it), 6 override, 7 override_clear, 8 script, 9 record (1.2 or later: an app that reports a lower minor rejects them), 10-12 dumps and screen slots (1.3), 13 sound (1.4), 14 sense (1.5), 15 feed (1.6; kind 2 since 1.7) |
| 0x06 | u8 u8 | screen, eye (frame only; else 0) |
| 0x08 | u32 | boot_nonce expected (**0 for `hello`**: the server does not know it yet; a nonzero match for the others) |
| 0x0C | u32 | session (random per server start, nonzero) |
| 0x10 | u32 | seq (per session, strictly increasing from 1) |
| 0x14 | u32 | arg: hush seconds (1-600); for idle 0 (stop) or 1 (start); for script and record the frame count (script 1-36000, record 1 to the app's buffer); for the dumps, screen slots, sound, sense and feed their own words (below); else 0 |
| 0x18 | 28 bytes | the override fields, **cmd 6 only** (below); zero for every other command |
| 0x34 | | zero to 0x3B |
| 0x3C | u32 | CRC-32 (IEEE, zlib) of bytes 0x00-0x3B |

**Choice** (what the parser rejects, beyond the plan's list): session 0, seq 0, a nonzero screen/eye on a command that
is not `frame`, a nonzero `arg` on a command that is not `hush`, `idle`, `script` or `record`, a `hush` arg outside 1-600, a nonzero byte at 0x18-0x33 on a command other than 6. A `frame` with screen or eye
above 1 parses (the answer is BAD_SCREEN). A `hello` with a nonzero nonce is refused (H1's `validate_request` requires 0).

**The app accepts a request only when** the file is exactly 64 bytes; magic, version, cmd, padding, CRC, the marker's CRC
and the file's own session/seq vs the name all match; for a non-`hello`: `<exp>` is not 0, has not passed, and the nonce
matches; for `hello`: `<exp>` is 0; it is the newest candidate of the current session (or, for a `hello`, a candidate of
another session); and the probe is not hushed, suspended, or past an unanswered wake (then only a `hello` is taken).
Everything else is counted once in `req_rejected` / `req_expired` / `req_superseded` and remembered by name (16 slots).
A request whose answer is cut short by the busy rule or a suspend (`answers_skipped`) is not remembered: it is taken back
and found again at the next poll, under the same expiry checks.

### Response file (32-byte header + payload)

| Off | Type | Field |
|---|---|---|
| 0x00 | char[4] | magic `MCPR` |
| 0x04 | u8 u8 | version 1, cmd (echo) |
| 0x06 | u16 | result: 0 OK, 1 NO_FRAME, 2 NO_EYE, 3 TOO_BIG, 4 BAD_SCREEN, 5 HUSH_SET |
| 0x08 | u32 | boot_nonce |
| 0x0C | u32 u32 | session, seq (echo) |
| 0x14 | u32 | payload_bytes |
| 0x18 | u32 | CRC-32 of the payload |
| 0x1C | u32 | app_ms: the probe clock, sampled after the listing that showed the marker and before the rename |

Payloads:

| cmd | result | payload |
|---|---|---|
| hello | OK | the pub snapshot (0x920) |
| state | OK | pub (0x920) + `{u32 from; u32 to; u32 lines; u32 dropped}` + the log bytes of the window `[from, to)` (absolute byte positions; the ring rule applied by the probe; `lines` and `dropped` are the ring's counters). **`from` is 0 or the start of a line** (the probe already dropped a partial first line): a reader must not cut the first line again. `(to - from) mod 2^32` equals the log length in the payload |
| frame | OK | the frame section header (32) + pixels |
| frame | TOO_BIG | a 32-byte frame header only, built in the probe's own memory (the frame section, the last good frame, is not touched); `bytes of pixels` is the size needed; `seq` is even |
| frame | NO_FRAME, NO_EYE, BAD_SCREEN | empty |
| hush | HUSH_SET | `{u32 hush_until_ms; u32 clock_epoch}` |
| reset | OK | `{u32 max_epoch}` after the reset |
| idle | OK | `{u32 arg; u32 idle_threads}`: the idle counting is started (arg 1, counts zeroed, `idle_since_ticks` set) or stopped (arg 0, the counts stay readable); `idle_threads` is how many idle threads exist (0 when `MCPPROBE_IDLE` is 0 or none could be made) |

| sense | OK | `{u32 status; u32 value}`: status 0 and `value` the override mask in force with this request applied, or status 1 (UNSUPPORTED, nothing was changed; `value` is the mask in force) |
| feed | OK | `{u32 status; u32 value}`: status 0 and `value` the file's size (the feed is armed right after the answer is renamed), or a status of cmds 6 to 9 (nothing is armed; a feed that was armed before stays dropped once the new file started to load); status 2 (RANGE) carries the largest file the buffer takes in `value` |
| override | OK | `{u32 status; u32 value}`: status 0 and `value` the new mask of active overrides, or a status below (nothing was changed) |
| override_clear | OK | `{u32 status; u32 value}`: `value` is the mask that was active; the script is stopped too |
| script | OK | `{u32 status; u32 value}`: status 0 and `value` the frames now armed (playing starts at the next input scan after the answer), or a status below. A script command always stops the script before it, so a refused or failed file leaves none armed (one buffer cannot keep the old script while it checks the new one); status 2 (RANGE) carries the buffer's capacity in `value` |
| record | OK | `{u32 status; u32 value}`: status 0 and `value` the frames that will be recorded (`arg`), or status 2 (RANGE) with the buffer's capacity in `value`, or 1, or 7 |

The status of cmds 6 to 9: 0 OK, 1 UNSUPPORTED (no script or record buffer in this build, or `MCPPROBE_OVERRIDE` is 0), 2 RANGE (an empty or unknown mask, a field out of range, a frame count above the buffer), 3 SIZE (the script file is not 16 + 16 x frames bytes), 4 MAGIC (not `MCPS`, version not 1, or the header's count differs from the request's), 5 CRC (the frames' CRC-32 differs from the header's), 6 READ (the script file could not be read), 7 BUSY (a recording is running, or has finished and is not yet written). A refusal is still an answer with result OK; the server turns the status into a refusal or a failure.

NO_FRAME is also the answer when no `mcpprobe_frame_end` ran within **half of the remaining window** after the request
was taken (**Choice**: the plan fixes no number), when the getter returns no buffer, when the format is unknown, or when
the shape is not one a screen has (see the frame section).
NO_EYE: `eye = 1` and the getter says the right eye does not exist (2D mode, the bottom screen, wide mode).

## Time

The probe clock is milliseconds since `mcpprobe_init`, from `svcGetSystemTick()` at 268 111 856 Hz (a 32-bit value;
comparisons use signed wrap-around). `app_ms` in every answer header is on it. A request expires on it: the marker's
`<exp>` is in app time. Before every step of a request (the request read, the `.tmp` open, the header write, each chunk,
the rename, the frame copy, the hush) the app checks `now < exp` and then acts with **no FS call and no wait in
between**; every state change's extent is an absolute probe-clock time fixed at its check. A late start can therefore
only leave a `.tmp` or an orphan answer, overwrite the frame section, shorten or skip a hush, or run a `reset` (which only
moves `frame_us_max` and `max_epoch`). The server's verdict logic is in plan section 3.4.

## Commands, in the app

- **hello**: no expiry. Answers with a fresh pub. When answered, the request's session becomes the current session and
  an unanswered wake is cleared.
- **state**: pub + the log window.
- **frame**: the probe thread publishes the request to the render thread (one at a time; no listing while it waits);
  `mcpprobe_frame_end` claims it with a compare-and-swap, checks `now < exp`, copies, and hands back; the probe thread
  writes the answer. A request cancelled while the render thread is copying is abandoned (no answer).
- **hush** (`arg` seconds): clean-up first (bounded), then the check at time t; `hush_until = t + arg x 1000`; the
  answer `HUSH_SET {hush_until, clock_epoch}` is written; after the rename succeeded - and with no FS call in between -
  the hush is set only while `now < hush_until` and the probe is not suspended. While hushed: no listing, no request
  read, no FS call at all (pub is still republished). It ends at `hush_until`: `hush_polls_at_end` and
  `hush_fs_calls_at_end` are recorded **before** the first FS call after it, and `hush_count` advances. A wake while hushed
  ends it at once (the tick rate in sleep is not known) and rewrites `hush_until_ms` to the real end.
- **reset**: answers `{max_epoch + 1}`; after the rename succeeded it sets `frame_us_max = 0` and bumps `max_epoch`.

## APT, busy and the FS bound

- **APT.** The hooks set flags and nothing else; **the final state follows the last hook**. `ONSUSPEND` sets a suspend word,
  `ONSLEEP` a separate sleep word; `ONWAKEUP` and `ONRESTORE` count a wake and clear both words themselves (state bit 6 is
  their OR), so a wake followed at once by a suspend leaves the probe suspended. The probe thread never clears a word for a
  wake it merely sees; it bumps `clock_epoch` for it. Because `ONRESTORE` is skipped on a plain wake-up, two polls in a row
  that see `aptIsActive()` end an `ONSUSPEND` (never a sleep: `aptIsActive()` may stay true through one). A sleep also
  ends when the tick clock and `osGetTime` diverge by more than `MCPPROBE_JUMP_MS` (the app slept and is awake again).
  After a wake only a `hello` is accepted until one has been answered.
- **No FS call while suspended.** Every FS call starts through one gate that refuses it while the probe is suspended or
  asleep, has an unseen wake, is stopping, or the app is busy: a suspend flagged in the middle of a tick stops the tick's
  FS work at once (at most the one call already in flight finishes), and an answer cut by it leaves its `.tmp` handle open
  for the tick to close after the resume.
- **`mcpprobe_busy`** is a count (`busy(1)` adds, `busy(0)` subtracts, never below 0): the probe makes no new FS request
  while it is above 0, and two threads that save at once do not clear each other.
- **The exact bound.** After `busy(1)` returns, **at most one fs:USER request that opens, creates, renames or deletes by
  path starts**, plus, on the file or directory handle that request opened, its reads, writes, size, flush and close; a
  directory listing stops at the first name it delivers after `busy(1)` (the callback returns nonzero), so it adds at most
  the one 8-entry batch read that was already under way, and its close. A cut listing counts as skipped: no request is
  chosen and nothing is cleaned up from a partial listing. A folder that already exists costs two requests (create, then an
  open), each its own gate. Measure `chunk_us_max` / `op_us_max` for the time one such request takes.

## Clean-up (what the app deletes, and when)

After it accepts `(s, q)` the app deletes `req-`, `go-` and `rsp-` of `(s, q'')` for `q'' < q - 1` (the newest two stay).
It deletes files of **another session** by a stricter rule, because the live server may still be polling for or reading
them (a delete while it holds a file open is what the no-corruption rule forbids):

- **Nothing at all of another session** until the current session has had a **non-`hello`** request accepted since it
  became current (a `hello` of the session resets that proof). Only a non-hello proves its server wrote after the
  switch, and with one server at a time every other session's server is then dead. After a stale-`hello` switch to a dead
  session D, D never gets a non-hello accepted, so the live server L's files stay until L's own `hello` and next request
  bring it back; D's files go after that.
- **Then only answered or handled names:** an `rsp-`, a `req-`/`go-` whose `rsp-` is listed, or one the probe has
  remembered (answered, rejected, expired, superseded).
- **An unanswered, unremembered `req-` or `go-` of another session is never deleted**, paired or not: it may be a put in
  progress, a `hello` the app still has to answer (a stale hello is answered once), or the handover to a new server whose
  `hello` is being written while the last pending request of the old one is accepted. (A lone half of a dead session's put
  therefore stays; it only costs a scan slot, and a full scan table never lets such names or answers hide a `hello`.)

At most 8 deletions per accepted request; the rest is done at the next one. A `hush` does its clean-up before its check
(nothing may follow the hush); every other command after its answer. `.tmp` files are removed at the first listing after
start and before every answer. It deletes nothing else, and creates nothing outside the folder.

## v2 counters block (ABI 1.1, 0x440 to 0x4F0; the 1.2 fields run to 0x510, the 1.3 fields to 0x548, the 1.4 sound fields to 0x568)

Inside the counters' old reserved space, so the section stays 0x800 bytes and the pub snapshot (which copies it) and the
file route carry it. A 1.0 reader never reads it; a 1.1 reader reads it only when the header's `abi_minor` is 1 or more.
`v2_present` has one bit per group; a group's fields are valid only when its bit is set, otherwise they are zero and a
reader reports them absent.

| Off | Type | Field |
|---|---|---|
| 0x440 | u32 | v2_present: bit 0 idle, 1 memory, 2 sound, 3 GPU, 4 clock, 5 steps, 6 self-tests, 7 overrides (1.2) |
| 0x448 | u64[4] | idle_ticks per core (the idle thread's run time; 0 for a core with none) |
| 0x468 | u64 | idle_since_ticks (system ticks from the probe's start to the moment counting started; a reader's window is `pub_uptime_ms` in ticks minus this; `idle_permille` is the share up to the snapshot: after a stop or across a suspend it reads low) |
| 0x470 | u32[3] | mem_free: application, system, base regions; read at the first memory sample and for each `state` request, so a memory read of the mailbox alone can show an old value |
| 0x47C | u32 | linear_free |
| 0x480 | u32 | heap_high_water (most `mallinfo().uordblks` seen) |
| 0x484 | u32 u32 u32 | ndsp_queued, ndsp_late, ndsp_dry |
| 0x490 | u16 u16 | ndsp_peak_last, ndsp_peak_max (since a reset) |
| 0x494 | u32 u32 | gpu_us_last, gpu_us_max (the GPU's drawing time of a frame, `C3D_GetDrawingTime`; set by `mcpprobe_c3d_frame_end`) |
| 0x49C | u32 | vram_free |
| 0x4A0 | u32 u32 | gpu_hang_count, gpu_hang_frame (a wrapped `C3D_FrameBegin`, or a guarded fence wait, that did not return in `MCPPROBE_GPU_HANG_MS`) |
| 0x4A8 | u8 u8 u8 u8 | clock_mode (0 = 268 MHz, 1 = 804 MHz), l2_on, core2_claimed, pad |
| 0x4AC | u32 | step_seq (odd while the name is being written; a reader retries) |
| 0x4B0 | char[32] | step_name (at most 31 printable characters) |
| 0x4D0 | u8[32] | self-test results: 0 none, 1 pass, 2 fail |
| 0x4F0 | u64 | idle_until_ticks (ABI 1.2; ticks since the probe's start at the moment the idle counting was stopped; 0 while it counts, and 0 when it never ran; a reader uses it as the window end in place of the snapshot time, so a stopped window reads right) |
| 0x4F8 | u32 | ovr_mask (ABI 1.2, group bit 7, present once any of cmds 6 to 9 was handled or cmd 14 set something: the overrides in force, bits as in cmd 6 plus 0x100 lid and 0x200 headset (1.5) 0x400 a fed microphone (1.6) and 0x800 a fed camera (1.7); 0 when none) |
| 0x4FC | u32 | ovr_state (bit 0 script loaded, 1 script playing, 2 script finished, 3 recording on, bits 4-5 the recording's done state: 1 buffer full, 2 written, 3 write failed, 6 (1.5) the app is held asleep by a closed lid with sleep: set only while it is held, not from the moment it was asked) |
| 0x500 | u32 u32 | ovr_script_frames, ovr_script_played |
| 0x508 | u32 u32 | ovr_rec_want, ovr_rec_n |
| 0x510 | | reserved to 0x800 |

The idle threads (lowest priority, cores 0, 1 and 2, created at `mcpprobe_init`; core 2 only where the exheader lets the app use it) add the time they ran (each keeps a local total and stores it about every millisecond; a thread yields every loop and counts nothing while the app is suspended); a gap longer than
`MCPPROBE_IDLE_GAP_TICKS` means the thread was preempted and is not counted. A `reset` request also zeroes `ndsp_peak_max`
(not `gpu_us_max` or `heap_high_water`); it also forgets the ndsp channels' history. `step_seq` is odd while a step name is being written and even when it is whole (a reader retries on an odd value). `ndsp_late` and `ndsp_dry` count only a streaming channel (one that has had a buffer queued while another was pending); one-shot sound effects count 0.

## Boot fields

`mcpprobe_boot_fields()` returns these `key=value` lines (no `build_id`, no blank line) for an app's own boot block:

```
mcpprobe_build_id_addr=0x<8 hex>
mcpprobe_mailbox_addr=0x<8 hex>
mcpprobe_abi=1.1
mcpprobe_nonce=<8 hex>
mcpprobe_poll_ms=<decimal>
```

An app without a boot block gets the probe's own at the first `mcpprobe_start`: `build_id=<id>`, those five lines and a
blank line, appended to `<folder>/boot.txt`. `mcpprobe_build_id` lives in `.rodata` (the app's Makefile defines it in
`build/build_id.c`), because the server reads the id from the ELF's contents.

## Golden files

`tests/golden/` (frozen): `header`, `counters`, `pub`, `request-hello`, `request-hush`, `marker-names`, `response-hush`,
`response-reset`, `request-feed`, `feed-mic`, `request-feed-cam`, `feed-cam-header`, each plain hex. `tests/test_golden.c` checks each: built from field values and compared byte for byte,
parsed back, and (the two answers) produced by the core itself from the golden requests with the plan's clock.

## Input and value overrides (ABI 1.2, cmds 6 to 9)

The app's `-Wl,--wrap` getters (INTEGRATION.md section 5b) answer from here when an override is set, and fall through to the real call when it is not. Every override and record command refused or failed leaves the earlier state unchanged; a script command is the exception: it always stops the script before it (see the `script` answer). `override_clear` does not stop a running recording. The probe's exit clears every override, disarms the script and stops a recording (B1). It sets an `off` flag first: a request the probe thread is still answering then applies, arms and records nothing, and every getter answers "not overridden" (S-R1). The final exit publishes once more, so the mailbox reads no override; the state in force is published in the counters (0x4F8, group bit 7) at every publish, so a later reader sees an override that is still on.

**Override fields (cmd 6, request 0x18 to 0x33).** A bit in `mask` says the field is set; fields of bits that are not set must be zero and are ignored. A mask of 0 or with a bit above 0x40 is RANGE.

| Off | Type | Field | Mask bit | Range |
|---|---|---|---|---|
| 0x18 | u32 | mask | | bits below |
| 0x1C | i16[3] | accel x y z (what `hidAccelRead` returns) | 0x01 | any |
| 0x22 | i16[3] | gyro x y z (`hidGyroRead`) | 0x02 | any |
| 0x28 | u8 | 3D slider percent (see the note) | 0x04 | 0 to 100 |
| 0x29 | u8 | sound volume (`HIDUSER_GetSoundVolume`) | 0x08 | 0 to 63 |
| 0x2A | u8 | system language (`CFGU_GetSystemLanguage`) | 0x10 | 0 to 11 |
| 0x2B | u8 | region (`CFGU_SecureInfoGetRegion`) | 0x20 | 0 to 6 |
| 0x2C | i64 | time offset in ms added to `osGetTime` and `time` | 0x40 | +-315,360,000,000 (10 years) |

The 3D slider getter is `static inline` in libctru and cannot be wrapped: an app that wants the override calls `mcpprobe_get_3d_slider()` (INTEGRATION.md). Shared-memory reads the app makes itself are not overridden.

**cmd 7 (override_clear)** turns every override off, the lid and headset of cmd 14 included, and stops a playing script. **The script and record file** is a 16-byte header `{char[4] magic; u32 version = 1; u32 frames; u32 crc32 of the frame bytes}` and 16 bytes per frame `{u32 held; u16 touch_x; u16 touch_y; i16 circle_x; i16 circle_y; u32 reserved = 0}`, at most 36000 frames (576,016 bytes). The script's magic is `MCPS`, the record's `MCPT`. `held` is the key mask `hidKeysHeld` returns; `hidKeysDown` and `hidKeysUp` are made from the change between two frames. A frame is taken at each `hidScanInput`; a script that has played its last frame stops overriding (the real input shows again) and the app's state keeps the last counts in `played`.

**cmd 8 (script)** reads `scr-<s>-<q>.bin` (the same session and seq as the request), checks size, magic, count and CRC, then arms it. **cmd 9 (record)** starts recording `arg` frames at the next scan; when they are all taken the app writes `rec-<s>-<q>.bin` and the recording buffer is free again. Starting a record while one is running or unwritten is BUSY.

## Lid, sleep and headset (ABI 1.5, cmd 14)

Only the app is told: the console never sleeps. A build without `MCPPROBE_SENSES` answers cmd 14 with status 1 (UNSUPPORTED).

**Cmd 14 (sense)**, `arg`: bits 0-1 lid (0 leave, 1 closed, 2 closed with sleep, 3 open now), bits 2-3 headset (0 leave, 1 out, 2 in), bits 8-15 seconds (1-120 with lid 1 or 2, else 0), every other bit zero. A word that changes nothing, or breaks these rules, is rejected by the parser (E_FIELD). Status 1 also answers a sleep request once the app has registered more APT hooks than the helper's copy holds (16): it is logged once, and no hook is dropped silently.

The lid reopens by itself when the seconds end; `override_clear` and the probe's exit end both at once. While the lid is closed `PTMU_GetShellState` answers closed. With sleep asked and `aptIsSleepAllowed()` true, the next `aptMainLoop` puts the sound to sleep, runs the app's `APTHOOK_ONSLEEP` hooks newest first, holds, wakes the sound, runs the `APTHOOK_ONWAKEUP` hooks and returns. A real sleep during the hold ends it with the sound's wake only (libctru has run the app's hooks). The hold calls `aptHandleSleep()` at each step and ends early when the app must close or go to the HOME menu. The app's other threads keep running (a real sleep stops them), and an app that calls `aptHandleSleep` itself without `aptMainLoop` never sees the fake.

## The microphone's and the camera's file (cmd 15; microphone 1.6, camera 1.7)

The app records a file instead of the room, or receives a picture from a file instead of the camera. Each kind has its own switch, buffer and file. A kind whose switch is 0 (the default: `MCPPROBE_MIC_FEED_BYTES`, `MCPPROBE_CAM_FEED_BYTES`) answers status 1 (UNSUPPORTED); an ABI 1.6 app answers that to every camera kind.

**Cmd 15 (feed)**, `arg`: bits 30-31 the kind (1 microphone, 2 camera; 0 and 3 are rejected, E_FIELD), bits 0-29 the file's size in bytes. The request reads `mic-<s>-<q>.bin` or `cam-<s>-<q>.bin` (by the kind; the same session and seq), checks it, and arms it after the answer file is renamed; an answer that could not be written drops the file. A new cmd 15 drops the armed file of its kind before it reads the new one. Status: 0 OK, 1 UNSUPPORTED, 2 RANGE (more than the buffer holds less one byte), 3 SIZE, 4 MAGIC, 5 CRC, 6 READ, 7 BUSY (the app's own pump did not leave the buffer in 100 ms). `override_clear` and the probe's exit drop both files. In the override mask a fed microphone is 0x400 and a fed camera 0x800.

**The microphone's file**: a 32-byte header `{char[4] "MCPF"; u32 version = 1; u32 kind = 1; u32 rate (8000 to 48000); u32 data bytes; u32 CRC-32 of the data; 8 zero bytes}`, then signed 16-bit little-endian mono samples. The server makes 16,364 Hz, at most 4 s (130,944 bytes).

**What the app sees.** While it samples, the helper writes the file into the app's own buffer at the app's own encoding and rate (nearest sample, no filter), from the start of the file at the moment it takes over, over and over for a looping capture and once (to the region's end) otherwise. The last 4 bytes of the buffer hold the write position, which `micGetLastSampleOffset` answers. The pump runs at every frame end and offset call, so an app that reads the buffer between them sees it move in those steps. The event of `MICU_GetEventHandle` is **not** signalled by the feed.

**The camera's file**: the same header with `kind` 2 and, where the rate stands, `width | height << 16` (400 and 240; another pair answers MAGIC), `data bytes` 192,000 (another size answers SIZE), then one frame of 400x240 RGB565 pixels, little-endian, 192,032 bytes in all.

**What the app sees.** A request matches when exactly one outer camera is active (`SELECT_OUT1` or `SELECT_OUT2` alone), its last set size is 400x240 and format RGB565, the call names one port and the receive is 192,000 bytes. Then `CAMU_SetReceiving` copies the frame into the app's buffer, flushes its data cache and returns a one-shot kernel timer of 1/15 s as the event. Everything else (never set, another size or format, both ports, the inner camera) goes to the real camera, with one line in the app's log. The real capture on that port is stopped at the first fed `CAMU_SetReceiving` or `CAMU_StartCapture`, not when the file arrives; after `override_clear` or the probe's exit it is started again if the app had started it. The feed never opens a camera the app did not open. Size and format are kept per camera, not per context (A and B), and the frame rate the app set is not followed.

## The frame hash ring and the touch log (ABI 1.3, cmds 10 to 12)

Two arrays in the app's own named `.bss`, `mcpprobe_frame_ring` (a power of two from 256 to 4096 entries of 40 bytes, default 4096, `MCPPROBE_RING_FRAMES`) and `mcpprobe_touch_ring` (up to 4096 entries of 12 bytes, default 1024, `MCPPROBE_TOUCH_ENTRIES`), found by an emulator-side reader through their ELF symbols. A build with neither answers the dumps with cap 0 and count 0. The group bit is `v2_present` bit 8; a 1.2 mailbox has it clear and a 1.3 reader treats its fields as absent.

**Counters 0x510 to 0x548.** `ring_head` 0x510 (the next slot, `ring_total` mod cap), `ring_total` 0x514 (entries ever written), `touch_head` 0x518, `touch_total` 0x51C, `ring_cap` 0x520, `touch_cap` 0x524, `hash_flags` 0x528 (bit 0 screen slots on, bit 1 frozen, bit 2 a screen had no linear buffer), `hash_ticks_max` 0x52C (the dearest frame's hashing in ticks), `hash_ticks_sum` 0x530 (u64), `script_first_tick` 0x538 (u64, the system tick of the first script frame served since the arm, 0: none), `hash_frames` 0x540 (the frames that hashed anything), 0x544 reserved. The block still ends at 0x800. **Choice:** `hash_frames` takes 4 of the 8 bytes the 1.2 block left reserved.

**Frame entry (40 bytes).** `u32 frame` (the `hidScanInput` count including this frame's scan, 1-based, written last; 0xFFFFFFFF while the entry is being written), `u32 tick_delta` (system ticks since the previous frame end, 0 for the first, saturating at 0xFFFFFFFF), `u32 script_frame` (the script frame the scan served, 0xFFFFFFFF when none), `u16 slot_mask`, `u16 gpu_mask`, `u32 hash[6]`. Slots 0 to 3 are the app's buffers (`mcpprobe_frame_hash(slot, buf, len)` CRC-32s them; `mcpprobe_frame_hash_gpu(slot)` marks one as GPU-rendered: no hash, its `gpu_mask` bit set), 4 is the top screen (left eye) and 5 the bottom, hashed by the probe at frame end when cmd 12 turned the screen slots on. A screen the probe cannot read linearly (no getter and no linear default) gives `hash_flags` bit 2 and no hash. **Write order** (app thread): `frame` = 0xFFFFFFFF, barrier, `ring_total` + 1, barrier, the fields, barrier, `frame`. Hash time is counted in the counters, not in the entry.

**Touch entry (12 bytes).** `u32 frame` (the scan count, written last), `u16 raw_x, raw_y` (the scan's touch point; 0xFFFF on the up entry), `u16 mapped_x, mapped_y` (what the app called `mcpprobe_touch_mapped(x, y)` with in the same frame; 0xFFFF if it did not). One entry per frame with the touch down, and one for the frame where it goes up. Frames with no touch write nothing.

**Cmds 10 (dump_frames) and 11 (dump_touches)**, `arg` 0 to 4096 = the last N entries (0: all the ring holds). The answer is `rsp-<s>-<q>.bin`: the 32-byte response header (its payload CRC covers the dump header and the entries), then a 64-byte dump header, then `count` entries oldest first (the entry with index `h0 - count` first). Dump header: 0 `MCDF` (frames) or `MCDT` (touches), 4 version = 1, 8 entry_bytes, 0xC count, 0x10 `h0` (the total before the copy), 0x14 `h1` (the total after it), 0x18 cap (0: no ring in this build), 0x1C CRC-32 of the entries, 0x20 hash_flags, 0x24 hash_ticks_max, 0x28 hash_ticks_sum (u64), 0x30 hash_frames, 0x34 tick_hz, 0x38 script_first_tick (u64). **Drop rule (the reader's):** entry number `idx` = `h0 - count + i`. Drop it when its `frame` is 0xFFFFFFFF (it was being written) or when `idx < h1 - cap` (the slot was written again during the copy). The reader reports how many it dropped; it never guesses a dropped entry. A frames dump (cmd 10) that succeeds also ends a freeze.

**Cmd 12 (hash_screens)**, `arg` 0 or 1: the screen slots off or on. Answer OK `{u32 status, u32 hash_flags after}`; status 1 (UNSUPPORTED) in a build with no ring. Frame times taken while the screen slots are on include the hashing and are not timing evidence.

**Script header v2 (32 bytes).** `{char[4] "MCPS"; u32 version = 2; u32 frames; u32 crc32 of the frame bytes; u64 start_tick; u32 flags; u32 reserved = 0}`. No script frame is served before the system tick reaches `start_tick` (0: the next scan). `flags` bit 0 freezes the ring after the last script frame has its entry (`hash_flags` bit 1) until a frames dump; other bits and a nonzero reserved word are E_MAGIC. A v1 file (16-byte header) loads as before; an old v1-only probe given a v2 file answers E_SIZE, or E_MAGIC when the request's count is set to make the size match. The record file stays v1. The one-line check is by version: a bad version gives E_SIZE (the size is read as v1).

## The sound tap (ABI 1.4, cmd 13)

Only in a build with `MCPPROBE_SND` (the ctr layer owns libctru's `ndspSetCapture` ring and the drain thread; the pure core in `core/mcpprobe_snd.c` does the rest). A build without it answers cmd 13 with status 1 and leaves the group bit (`v2_present` bit 9) clear.

**Cmd 13 (sound)**, `arg` = `(mode << 16) | seconds`: seconds 0 stops, 1 to 600 starts; mode 0 mono 16,364 Hz, 1 stereo 16,364 Hz, 2 full 32,728 Hz stereo (modes above 2 and seconds above 600 are rejected, E_FIELD). Answer OK, 28-byte payload `{u32 status, u32 rate, u16 channels, u16 pad, u32 chunk_frames, u32 keep, u64 start_tick}`; status 0 started, 1 unsupported, 2 stopped, 3 replaced (a capture was running; its end chunk is written first). `start_tick` is the probe's system tick when the capture is taken up. The answer is planned first and the request goes to the drain thread only after the answer file is renamed. The wire parser of 1.4 accepted commands 0 to 13; 1.6 and 1.7 accept 0 to 15 (16 and up: E_CMD).

**Counters (v2 group bit 9, 0x548 to 0x567)**: `u32 snd_state` (bit 0 compiled in, bit 1 sound seen in the last 50 ms, bit 2 a capture is running), `u32 snd_chunks_written`, `u32 snd_chunks_dropped` (SD-stall drops and failed card writes), `u32 snd_ring_overruns`, `u32 snd_stops`, `u32 snd_seq_next` (the next chunk number), `u64 snd_frames` (DSP frames taken since the capture started). The block still ends at 0x800; a 1.3 reader reads every older field at its old offset.

**Chunk file** = 64-byte header + payload (at most 65,456 bytes: 2 s mono, 1 s stereo, 0.5 s full). Header (little-endian): `0x00 "MCPA"`, `0x04 u16 version = 1`, `0x06 u16 header_bytes = 64`, `0x08 u32 n`, `0x0C u32 flags`, `0x10 u32 rate`, `0x14 u16 channels`, `0x16 u16 bits = 16`, `0x18 u32 frames`, `0x1C u32 gap_frames_before`, `0x20 u64 first_frame` (absolute DSP frame index), `0x28 u64 first_tick`, `0x30 u32 dry`, `0x34 u32 dropped` (the ctr layer's fault counters at the close), `0x38 u32 CRC32 of the payload`, `0x3C u32 CRC32 of bytes 0 to 0x3B`. Payload: PCM16 LE, interleaved when stereo. Flags: bit 0 last chunk, 1 ring overrun before it, 2 ndsp stopped (offset still 40 ms or more), 3 suspended or asleep, 4 SD-stall drop, 5 app exiting, 6 closed early (no frame for 250 ms). Bits 1 to 4 start a new segment; a chunk with bit 0 and no frames is empty (header only). Chunk numbers are assigned at close, so a chunk dropped for want of a free buffer takes no number (the next one says bit 4 and its gap; so does the chunk after one the card refused at the write: its number is missing too, and bit 4 tells the Mac it was the card, not the link). Mono and 16,364 Hz are made by a 7-tap half-band FIR `{-4512, 0, 12704, 16384, 12704, 0, -4512}` (Q15) and 2:1 decimation (1 kHz within 0.5 dB, 10 kHz down at least 25 dB). **Limit (n3, accepted):** a 7-tap filter is only about -6 dB at 8.18 kHz (the new Nyquist), so game audio between 8 and 16 kHz folds back into the 0 to 8 kHz band in mono and stereo; test tones are unaffected. A longer filter costs drain-thread time the plan does not budget. Use mode full for any spectrum above about 6 kHz; the tool's reply says so on every 16,364 Hz clip.

**Threads.** Two chunk buffers with an atomic state word each (FREE, FILLING, READY, WRITING): the drain thread owns FREE to FILLING to READY, the probe thread owns READY to WRITING to FREE. No lock is taken on either side; with no FREE buffer the drain drops the frames and counts them. The drain never reads `ndspGetFrameCount()`: it works from the ring `offset`, the system tick and the APT-suspended state. `offset` and `nsamples` are reset only in the NULL state, two DSP frames after the capture pointer was cleared.

**Config** (`include/mcpprobe_cfg.h`): `MCPPROBE_SND` (0/1), `MCPPROBE_SND_RING_FRAMES` 16320 (a multiple of 160, 1600 to 65440, checked at compile time), `MCPPROBE_SND_KEEP` 16, `MCPPROBE_SND_DRAIN_MS` 20.

**Golden bytes**: `snd-chunk-v1.hex` (a 64-byte header plus 8 frames: n 3, flags 0x45, 16,364 Hz mono, gap 320, first_frame 0x100000010) and `snd-answer-v1.hex` (28 bytes: started, 16,364 Hz, 1 channel, 32,728 frames, keep 16, start_tick 0x1122334455). `test_snd.c` rebuilds both byte for byte and checks both CRCs.

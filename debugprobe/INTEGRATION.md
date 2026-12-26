# Adding the probe to an app

The probe is for **debug builds of your own homebrew**. A release build compiles every hook out with the preprocessor
and contains no probe header, source, symbol or byte. Read `ABI.md` for what the probe puts on the SD card and in memory.

## What you get

`status`, `counters`, `log`, `frame` (either screen, either eye), `hush` and named-variable peeks, for an app the
Rosalina screenshot cannot be used on. No socket, no listener, no `soc:U`: the server asks with files in
`sdmc:/3ds-mcp/probe/<proc8>/` and the probe answers with files there; the same state is also readable from app memory.

## 1. Vendor it

Copy this directory (or `git subtree`) at a tag (`v1.0.0`). You need `include/`, `core/` and `ctr/`; `tests/` and the
two `.md` files are optional.

## 2. The make switch

Release builds define two empty macros and nothing else. Debug builds (`make MCPPROBE=1`) include the header and add the
two source directories. Keep the single quotes: they pass through make and bash and reach gcc intact.

```make
DEBUGPROBE ?= $(TOPDIR)/../debugprobe        # relative to the build dir's parent; see below
ifneq ($(filter-out 1,$(MCPPROBE)),)
$(error MCPPROBE must be unset or 1)
endif
ifeq ($(MCPPROBE),1)
SOURCES += ../debugprobe/core ../debugprobe/ctr      # relative paths: VPATH is CURDIR-based
CFLAGS  += -DTHREEDS_MCP_PROBE -include $(TOPDIR)/../debugprobe/include/mcpprobe.h
else
CFLAGS  += -D'MCPPROBE(...)=' -D'MCPPROBE_DECL(...)='
endif
```

- Put the `CFLAGS +=` lines **before** any `CXXFLAGS := $(CFLAGS)` copy, and never put an unbalanced `"`, `` ` `` or
  `$(` in CFLAGS (base_rules re-expands CFLAGS inside a quoted line).
- Probe files are all named `mcpprobe_*`; objects are flattened into one `build/`, so an app file must not use that
  prefix. Guard duplicate basenames with `ifneq ($(words $(CFILES)),$(words $(sort $(CFILES))))`.
- **Never** let the release branch add an include path, a source file or a line to any source file: the release
  token stream must be the base's (`__LINE__` does not move).
- `make clean` before every build whose flags changed: make does not track flags.
- Build with ARM state (no `-mthumb`; the template's `-march=armv6k -mtune=mpcore -mfloat-abi=hard -mtp=soft` is right).
  In Thumb-1 every 64-bit atomic becomes a library call; `core/mcpprobe_port.h` refuses to compile that.
- **The build id.** In a `MCPPROBE=1` build, make the generated `build/build_id.c` also hold
  `const char mcpprobe_build_id[] = "<id>+probe";` (the `+probe` suffix is appended to the id of both `g_build_id`, if you
  have one, and this symbol, so a release and a probe build never share an id). The release `build_id.c` is unchanged.
  The server reads the id from the ELF's contents, so it must be `.rodata`, not `.bss`.
- `make BUILD_ID=<12 hex> ...` pins the id for the release compare.

## 3. The hooks

Every hook goes at the **end of an existing line**, with its semicolon **inside** the parentheses. A hook alone on a line,
a hook as the only body of an `if`/`for`/`while`, and an `#include` of a probe header in a source file are forbidden
(the release compare lints for them). Declarations use `MCPPROBE_DECL(...)`.

```c
MCPPROBE_DECL(static int g_edges;)

int main(void) {
    gfxInitDefault();                       /* sdmc / SD init first */
    MCPPROBE(mcpprobe_init(&(mcpprobe_config){"0MCPTEST", -2, 0});)
    ...
    write_boot_block();                     /* your boot.txt block, closed */
    MCPPROBE(mcpprobe_start();)             /* answering begins */
    while (aptMainLoop()) {
        ...draw...
        MCPPROBE(mcpprobe_frame_end();)     /* once per frame, render thread, at the point below */
    }
    MCPPROBE(mcpprobe_exit();)              /* before gfxExit; on -1 let the process end */
    gfxExit();
}
```

| Call | Where | Notes |
|---|---|---|
| `mcpprobe_init(&cfg)` | main thread, after SD/diag init | creates the probe thread and, when `MCPPROBE_IDLE` is 1, the idle threads (their stacks are the only other allocation; nothing is allocated after init) and registers the APT hook; never fatal: on an error the header's `init_error` bit is set and `-1` is returned. `cfg = {process name, core, prio_offset}`: core `-2` (the process's own core; the default only when you write it, or pass `NULL`), `0`, or `1` (only if you set an app CPU time limit; never 2). **A zero-initialised config (`{ .proc_name = "x" }`) has `core = 0`, not `-2`**: write `-2` explicitly. `prio_offset <= 0` means the default (+4); the probe thread runs at main priority + offset, clamped to `0x3F` (a **higher number** is a lower priority) |
| `mcpprobe_boot_fields(buf, cap)` | while you write your own boot block | returns the five `mcpprobe_*` lines for it; if you never call it, the probe appends its own block at `mcpprobe_start` |
| `mcpprobe_start()` | after your boot block is closed | the server reads the boot file only after a `hello` answered, which proves your append is closed |
| `mcpprobe_exit()` | before `gfxExit` | stops all FS work at once (no FS call starts after it; the tick ends at its next check), then joins the thread with a timeout of one chunk plus one poll. `0` joined; `-1` timed out: nothing was touched, let the process end. The probe takes its own `fsInit()` reference and drops it only after a successful join, so your own `fsExit()` is harmless |
| `mcpprobe_log(fmt, ...)` | any thread | never blocks: one `LightLock_TryLock`; a busy lock drops the line and counts it. The text is formatted into a 160-byte stack buffer **before** the lock. **No floating-point conversions** (`%f`, `%e`, `%g`) in the format: newlib's `vsnprintf` allocates for them and takes the malloc lock, which would make the call block on the render thread; format the number yourself (integers and `%s` are safe) |
| `mcpprobe_counter(name)` + `mcpprobe_add/set(idx, v)` | any thread | register once, at init, and keep the index: `MCPPROBE_DECL(static int g_c;)` and `MCPPROBE(g_c = mcpprobe_counter("edges");)`, then `MCPPROBE(mcpprobe_add(g_c, 1);)`. 32 counters, 15-character names, `-1` when full. `add` is `__atomic_fetch_add`: several threads may add to one counter |
| `mcpprobe_span(name)` + `span_begin/end(idx)` | the thread that runs the span | 8 spans; one start slot per span, so not re-entrant across threads. `busy_ticks` is in system ticks |
| `mcpprobe_capture_source(screen, eye, getter, ctx)` | init | replaces the default frame source for that (screen, eye); `NULL` restores the default |
| `mcpprobe_busy(1/0)` | around your SD saves | `busy(1)` raises a count and **returns at once**; it never waits. The probe then starts no new FS call; `busy(0)` lowers the count (never below 0), so two threads that save at once are fine: the probe resumes when every `busy(1)` has its `busy(0)`. The exact bound: after `busy(1)` returns, **at most one fs:USER request that opens, creates, renames or deletes by path starts**, plus, on the handle that request opened, its reads, writes, size, flush and close. A directory listing stops at the first name it delivers after `busy(1)` (at most the one 8-entry batch already being read, then its close), and a listing so cut is thrown away. Your next FS request may therefore queue behind one probe request and its handle's follow-up calls (measure `chunk_us_max` / `op_us_max` on your load). An answer cut short by `busy` is counted in `answers_skipped` and its request is retried at the next poll |

## 4. The frame source: where `mcpprobe_frame_end` goes

The probe never touches the GPU and never calls `gspWaitForVBlank` / `gspWaitForPPF` / `gspWaitForAnyEvent` /
`C3D_FrameSync`. It reads a framebuffer only inside `mcpprobe_frame_end`, on the render thread. A getter returns the
buffer, the size as shown (400 x 240 top, 320 x 240 bottom; libctru reports 240 x 400, so swap), the GSP format and whether
the right eye exists; pixels stay in the GSP layout (240-pixel columns). The default getter does this with
`gfxGetFramebuffer`, `gfxGetScreenFormat` and `gfxIs3D`.

| App type | Hook goes | Getter returns | Cache |
|---|---|---|---|
| CPU-drawn, single-buffered (`consoleInit` sets that screen to RGB565, single-buffered) | end of the frame, after the last console write (before or after `gfxFlushBuffers`) | the default getter: `gfxGetFramebuffer` is the displayed buffer | none |
| CPU-drawn, double-buffered | **before** `gfxSwapBuffers` | `gfxGetFramebuffer` is the back buffer, i.e. what the next swap shows | none |
| GPU (citro3d / citro2d) | right after the next `C3D_FrameBegin(...)` returns true | a buffer you saved just before `C3D_FrameEnd`: `cap[screen][side] = gfxGetFramebuffer(screen, side, NULL, NULL)`, only for the targets drawn that frame; register a getter that returns `cap` | `GSPGPU_InvalidateDataCache(cap, size)` on that range only, after `C3D_FrameBegin` returned and before the copy. The frame is the previous one, so its `app_frame` is one lower |

- The tiled render target lives in VRAM: **never read it**. With VRAM framebuffers (`gfxInit(..., true)`) the default getter
  returns `NULL` (the answer is NO_FRAME); a getter of yours must do the same.
- Right eye: only when the app is in 3D mode (`gfxIs3D()`; for citro3d also the right target was drawn). In 2D (and wide
  mode) `gfxGetFramebuffer(.., GFX_RIGHT)` returns the left buffer, so the getter reports `is3d = 0` and the answer is NO_EYE.
- A frame is `32 + w x h x bytes-per-pixel` bytes; a larger one than `MCPPROBE_FRAME_BYTES` is answered TOO_BIG with
  the size needed. Set `-DMCPPROBE_FRAME_BYTES=0` to compile frames out.

## 5. Memory and settings

Header 0x100 + counters 0x800 + pub 0x920 + log (16 KiB) + frame (288 000 B) + a 16 KiB stack + about 19 KiB of staging
and about 2 KB of state: about 340 KB with the default frame, about 60 KB with `-DMCPPROBE_FRAME_BYTES=0` (the exact sizes are in the map file: `mcpprobe_mailbox`, plus `.bss` of the `mcpprobe_*` objects). The settings are
compile-time macros, see `include/mcpprobe_cfg.h` (poll 250 ms, chunk 16 KiB, priority +4, pub 2 s, jump 1 s...). The
values you built with are in the mailbox header, so the server never assumes them.

## 5a. The v2 counters (ABI 1.1)

All of this is MCPPROBE-only (the macros and wrappers vanish from a release build) and each group stays absent until
something fills it.

- **Idle**: `mcpprobe_init` creates one lowest-priority (0x3F) idle thread per core (0, 1 and 2; never 3), on by default
  (`MCPPROBE_IDLE 0` creates none and the cmd 5 answer reports 0 threads). A core the app may not use (core 1 without a CPU time
  limit, core 2 without `CanAccessCore2`) simply gets none; none is made on the core of a probe thread that itself runs at 0x3F.
  The counting starts at `mcpprobe_start()`. Each thread yields on every loop, counts nothing while the app is suspended, and
  stores its total about once a millisecond. `mcpprobe_idle_start()` / `mcpprobe_idle_stop()` or the server's `idle` request
  zero and run the counting. The threads cost a little CPU on cores that have none to spare, so a timed step stops them.
- **Clock, steps, self-tests**: `mcpprobe_set_clock(mode, l2_on, core2_claimed)` after the app sets its speed (libctru has no
  getter, so this is the app's own record), `mcpprobe_step("name")` at a stage change, `mcpprobe_selftest(i, ok)`.
- **Memory**: read automatically by the probe thread (never the render thread: `mallinfo` takes the malloc lock) once at the
  start and then every `MCPPROBE_MEM_EVERY` (30) frame ends counted by `mcpprobe_frame_end` (linear, VRAM, heap high water).
  The three regions' free bytes are read once at the start and then only for a `state` request: the kernel walks its free
  lists for them without a lock, and reading them on a period crashed a console.
- **Sound** (opt in): call `mcpprobe_ndsp_queue(chn, &wavebuf)` in place of `ndspChnWaveBufAdd`; `mcpprobe_ndsp_peak(samples,
  n)` with a block of PCM16 gives the peak level. A buffer is "late" when it is queued onto a channel that had run dry,
  and "dry" is counted once per gap, from the buffers' status at each frame end. Only a **streaming** channel counts (one that
  has had a buffer queued while another was still pending); a channel used for one-shot effects reads 0 late and 0 dry. The
  wrapper tracks at most 32 buffers at once; with more pending the extra ones are not tracked, which can add false late and
  dry counts, so keep the pending buffers of a counted app under 32.
- **GPU** (opt in): call `mcpprobe_c3d_frame_begin(flags)` in place of `C3D_FrameBegin(flags)` and `mcpprobe_c3d_frame_end(flags)`
  in place of `C3D_FrameEnd(flags)`. Begin returns citro3d's result and carries the hang watch: citro3d waits for the previous
  frame inside `C3D_FrameBegin` (never in `C3D_FrameEnd`), so a call that did not return in `MCPPROBE_GPU_HANG_MS` (500)
  counts as a hang. End only reads `C3D_GetDrawingTime` (returns milliseconds as a float; the counter holds microseconds: the GPU's time of the last frame; not
  `C3D_GetProcessingTime`, which is the CPU's). citro3d is referenced weakly, so an app without it still links (and the GPU
  group stays absent). For other waits wrap them in `mcpprobe_gpu_guard_begin()` / `mcpprobe_gpu_guard_end()`; never nest.

## 5b. Input and value overrides, scripted input, recording (ABI 1.2)

Lets the server hold the app's accelerometer, gyro, 3D slider, volume, language, region and clock at chosen values, play a
file of per-frame buttons, touch and circle pad, and record what the app saw. It works by the linker's `--wrap`: the app's
call to a libctru function goes to the probe's `__wrap_<name>`, which answers from the override or calls `__real_<name>`.

- **Link flags, all 13, only in the `MCPPROBE=1` build** (a release build adds none, so it is byte for byte unchanged; a build
  with `MCPPROBE_OVERRIDE 1` and a missing flag fails to link with an undefined `__real_*`, a build with a flag and
  `MCPPROBE_OVERRIDE 0` fails with an undefined `__wrap_*`):
  `hidScanInput hidKeysHeld hidKeysDown hidKeysUp hidTouchRead hidCircleRead hidAccelRead hidGyroRead
  HIDUSER_GetSoundVolume CFGU_GetSystemLanguage CFGU_SecureInfoGetRegion osGetTime time`, each as `-Wl,--wrap=<name>` in
  `LDFLAGS` (the test app's Makefile shows it). `hidScanInput` is wrapped too: the script and the recording advance by one
  frame at each call.
- **Lid, sleep and headset** (ABI 1.5, cmd 14; off by default): build with `-DMCPPROBE_SENSES=1` and add four more flags in the
  same `LDFLAGS` line: `-Wl,--wrap=PTMU_GetShellState -Wl,--wrap=aptHook -Wl,--wrap=aptUnhook -Wl,--wrap=aptMainLoop`. An app
  that already wraps `aptMainLoop` itself has to chain the two. An app that wants the headset overridable calls
  `mcpprobe_get_headset()` instead of the inline `osIsHeadsetConnected()`. With the switch 0 nothing changes in the link line and
  cmd 14 answers "unsupported". The console itself never sleeps: only the app is told (limits: `ABI.md`).
- **3D slider** (`osGet3DSliderState`) is `static inline` in libctru and cannot be wrapped. An app that wants it overridden
  calls `mcpprobe_get_3d_slider()` instead (it returns the real value when none is set).
- **Not overridden**: values the app reads straight from the HID shared memory or from a service the list above does not
  name; a script cannot press the HOME or POWER button.
- **Settings** (`mcpprobe_cfg.h`): `MCPPROBE_OVERRIDE` (1 compiles all this; 0 leaves no wrap and cmds 8 and 9 answer
  "unsupported"), `MCPPROBE_SCRIPT_FRAMES` (default 36000, 576 000 bytes of `.bss`; 0 = no script), `MCPPROBE_REC_FRAMES`
  (default 3600, 57 600 bytes; 0 = no recording). Lower them to save `.bss`.
- **Timing.** A script frame is taken at each `hidScanInput`, whatever the app's frame rate; an app that scans twice a frame
  plays the script at twice the speed.

## 5c. The frame hash ring and the touch log (ABI 1.3)

Lets the server read, per frame, CRC-32s of the app's own frame buffers and (optionally) the two screens, the frame times, and
every touch the app saw. The probe wraps nothing new; `hidScanInput`'s wrap logs the touch. Two calls are the app's:

- `mcpprobe_frame_hash(slot, buf, len)` once per frame per buffer (slot 0 to 3): the probe CRC-32s it. `mcpprobe_frame_hash_gpu(slot)`
  for a buffer the GPU renders (no CPU copy to hash): it is marked, not hashed. Neither call exists in a release build (the functions are not compiled in), so the app wraps each call in `#ifdef`.
- `mcpprobe_touch_mapped(x, y)` after the app maps this frame's raw touch to its own coordinates: the probe stores the pair beside
  the raw point. `mcpprobe_hash_screens(on)` is the same switch as cmd 12.
- `mcpprobe_script_from_file(path)` loads, checks and arms a script from a path (the app's own file, no request needed).
- **Settings** (`mcpprobe_cfg.h`): `MCPPROBE_RING_FRAMES` (default 4096, a power of two 256 to 4096, 163 840 bytes of `.bss`;
  0 = no ring), `MCPPROBE_TOUCH_ENTRIES` (default 1024, a power of two up to 4096, 12 288 bytes; 0 = no log).
- The hash costs time on the app thread (the counters show the dearest frame and the mean): measure frame times with the screen
  slots off.

## 5d. The sound tap (ABI 1.4)

Lets the server hear what an app plays, with no module bytes: while a `sound` request (cmd 13) runs, the helper registers libctru's
`ndspSetCapture` ring, a drain thread cuts the rate, and the probe thread writes `snd-<s>-<q>-<n>.bin` chunks into the app's probe
folder (format and drops: `docs/rosalina-mcp/SOUND-WIFI-PLAN.md` 3.2 to 3.5; bytes: `ABI.md`). Nothing to call: it is on in any
MCPPROBE build that links the helper's `ctr/` files and uses ndsp.

- **What it costs.** Outside a capture the pointer is NULL: no copy, no cost. During one, the only work on the app's audio side is
  libctru's own 640-byte copy per DSP frame. Memory is static `.bss` in MCPPROBE builds only: the ring 65,280 B, two chunk buffers
  2 x 65,520 B, plus a 4 KB drain-thread stack (about 196 KB plus the stack). A release build has none of it.
- **`MCPPROBE_SND 0`** compiles the tap out (cmd 13 then answers "unsupported"). An app that calls `ndspSetCapture` itself must build
  with it: there is one capture pointer, and the tap would overwrite the app's.
- **The ring is static and never freed.** libctru's ndsp thread may still hold the pointer after the helper clears it, so the ring is
  never heap. `offset` is zeroed only while the pointer is NULL and after two DSP frames (10 ms); `mcpprobe_exit` ends a running
  capture (the end chunk with bits 0 and 5), clears the pointer, waits 10 ms, and gives the probe thread up to 1 s to write a chunk
  still waiting.
- **The first 20 ms after a fresh `ndspInit`.** `ndspExit`/`ndspInit` clear the pointer. The drain thread stores it again at every
  wake (20 ms), so at most 20 ms of sound is lost after each `ndspInit`, unless the app queues through `mcpprobe_ndsp_queue` (which stores
  the pointer first) or calls `mcpprobe_snd_attach()` right after `ndspInit`. A release build must wrap the call in `MCPPROBE(...)`.
- **Settings** (`mcpprobe_cfg.h`): `MCPPROBE_SND`, `MCPPROBE_SND_RING_FRAMES` (a multiple of 160), `MCPPROBE_SND_KEEP`, `MCPPROBE_SND_DRAIN_MS`.
- **Threads.** The drain thread runs at the probe thread's priority and core; it never takes a lock and makes no FS call.

## 5e. The microphone's file (ABI 1.6)

`n3ds_probe_override` with `mic_file` gives the app a sound of the Mac as its microphone (ABI.md, "The microphone's file").

- **Turn it on** (MCPPROBE builds only): `-DMCPPROBE_MIC_FEED_BYTES=131072` in `CFLAGS`, and on the `LDFLAGS` line all seven of
  `-Wl,--wrap=micInit -Wl,--wrap=micExit -Wl,--wrap=MICU_StartSampling -Wl,--wrap=MICU_StopSampling -Wl,--wrap=MICU_IsSampling
  -Wl,--wrap=MICU_AdjustSampling -Wl,--wrap=micGetLastSampleOffset`. With the switch at 0 (the default) the helper defines none of
  them and needs no `__real_` symbol.
- **What it costs.** `MCPPROBE_MIC_FEED_BYTES` of static memory (131072 holds 4 s), nothing on the heap. An unarmed app's
  microphone calls go straight to libctru. While armed, one copy per frame end of the samples that are due.
- **System call.** The feed flushes the app's buffer with `svcFlushProcessDataCache`: an installed `.cia` must list `FlushProcessDataCache: 84`
  in its RSF's `SystemCallAccess`, or the kernel stops the app at the first fed sample.
- **What it needs.** `micInit` through the wrap (that is where the app's buffer is learned) and frame ends
  (`mcpprobe_frame_end`) or calls of `micGetLastSampleOffset`: the pump runs there, on the app's threads.
- **The microphone event is not signalled by the feed.** An app that waits on `MICU_GetEventHandle` hears nothing.
- **The room.** While armed the real capture is stopped; `override_clear` or the probe's exit starts it again if the app was
  sampling. No recording of the room is made or kept.
- **Time.** The probe thread reads the whole file in one call; for that time it answers nothing (`op_us_max` in the header shows
  the longest). `mcpprobe_exit` waits 1.25 s for that thread.

## 5f. The camera's picture (ABI 1.7)

`n3ds_probe_override` with `camera_file` gives the app a picture of the Mac as its outer camera (ABI.md, "The microphone's and the camera's file").

- **Turn it on** (MCPPROBE builds only): `-DMCPPROBE_CAM_FEED_BYTES=192064` in `CFLAGS`, and on the `LDFLAGS` line all twelve of
  `-Wl,--wrap=camInit -Wl,--wrap=camExit -Wl,--wrap=CAMU_StartCapture -Wl,--wrap=CAMU_StopCapture -Wl,--wrap=CAMU_IsBusy -Wl,--wrap=CAMU_ClearBuffer
  -Wl,--wrap=CAMU_SetReceiving -Wl,--wrap=CAMU_IsFinishedReceiving -Wl,--wrap=CAMU_SetOutputFormat -Wl,--wrap=CAMU_SetSize
  -Wl,--wrap=CAMU_SetDetailSize -Wl,--wrap=CAMU_Activate`. With the switch at 0 (the default) the helper defines none of them
  and needs no `__real_` symbol.
- **What it costs.** `MCPPROBE_CAM_FEED_BYTES` of static memory, nothing on the heap, no thread. An unarmed app's camera calls
  go straight to libctru. While armed, one 192,000-byte copy per `CAMU_SetReceiving`, on the app's thread.
- **System calls.** An installed `.cia` must list these in its RSF's `SystemCallAccess`, or the kernel stops the app at the first
  fed frame: `CreateTimer: 26`, `SetTimer: 27`, `FlushProcessDataCache: 84`. (`CloseHandle`, which the app already needs for a real
  frame, closes the timer.)
- **What the app must do.** Set 400x240 and RGB565 through `CAMU_SetSize` (or `CAMU_SetDetailSize`) and `CAMU_SetOutputFormat`,
  activate one outer camera, and receive one port at a time. Anything else stays the real camera's.
- **Room for the upload.** The picture needs about 188 KiB in one upload: the link route takes it, the stock file route does not
  under the default limit, and the server refuses there before it sends anything.
- **Time.** The probe thread reads the whole file in one call; for that time it answers nothing (`op_us_max` in the header shows
  the longest). `mcpprobe_exit` waits 1.25 s for that thread.

## 6. Things to know

- **The probe writes only inside** `sdmc:/3ds-mcp/probe/<proc8>/` (creating `/3ds-mcp`, `/3ds-mcp/probe` and the folder
  if they are missing). `<proc8>` is the first 8 characters of your process name; it must match `[0-9A-Za-z_-]{1,8}`.
- **Do not rely on the FS enforcing file sharing.** The design opens no file from two sides at once; the `fsmatrix`
  rows of the test app measure what the FS permits, and an "allowed" result means exactly this.
- **`boot.txt` grows.** If you let the probe write the block, it appends one block per launch and never truncates,
  renames or deletes. The server refuses a boot file over its read cap (about 245 760 bytes, roughly 800 launches); delete
  the file by hand while the app is not running and the probe starts a new one.
- **APT.** The probe starts no FS call while the app is suspended or asleep - a suspend that arrives in the middle of a
  tick stops that tick's FS work at once, not at the next tick - and bumps `clock_epoch` on wake (and on a jump between the
  tick and `osGetTime` of more than `MCPPROBE_JUMP_MS`); after a wake it answers only a `hello` until one has been answered.
  The last hook wins: a wake followed at once by a suspend leaves it suspended. A hush ends at once on a wake.
- **Hush** silences the probe's SD traffic (no listing, no FS call at all) for up to 600 s; the server proves it
  afterwards by the frozen counters in the header.
- **New 3DS.** Two worker threads may already use core 2: the probe never asks for it. In `-2` mode it runs on the process's
  own core at main priority +4; it runs only in the slack of a busier thread there. If your app has a free core-1
  slot (`APT_SetAppCpuTimeLimit`), `core = 1` is better; if the slot is taken the probe falls back to `-2`.

## 7. Proving the release build is unchanged

`debugprobe/tools/release_compare.py` (lane T) builds the base and the head in one fixed directory and compares every `SHF_ALLOC`
section, the `PT_LOAD` headers and the entry point; the `MCPPROBE=1` build is the positive control (it must differ and
must hold `mcpprobe_mailbox` as an OBJECT in an allocated section at an address that is 0 mod 8). Paste the output into
your reply to the request that sent you here.

## 8. Testing the probe itself

- Host tests of the portable core (no console, no devkitARM): `cd debugprobe/tests && make` (also `make asan`).
- `[Mac]` gates (devkitARM `-Werror`, disassembly checks): `sh debugprobe/tests/mac_gates.sh`.
- A functional check in Azahar: `tools/azahar_probe.py` (the repository of the server, not part of this vendored folder) is
  the server's side of it. With the `MCPPROBE=1` build running in Azahar:
  `.venv/bin/python -m tools.azahar_probe --sd <Azahar's sdmc folder> --proc8 <your 8-character process name>`. It uses the
  server's own request builders to place the request and its marker in `<sd>/3ds-mcp/probe/<proc8>/`, decodes the answers and
  prints PASS or FAIL for: hello, state, a bottom frame, a top frame, the right eye, a 5 s hush and its proof (counted once,
  polls and FS calls frozen), a reset. It is tested against the host build of this very core
  (`tests/test_azahar_probe.py`), so a FAIL on Azahar is the app's or the port's. (The goldens in `tests/golden/` can also be
  placed by hand with `xxd -r -p`: the `hello` pair works on any boot and is answered in `rsp-a1b2c3d4-00000001.bin`.)
- **Stale names after a crash (review m11).** A request name that the server's crash (or a failure before its marker) left alone in
  the probe folder keeps one of the probe's 48 scan slots for good: neither the server nor the generic file tools can delete in
  that folder. After enough of them across server restarts the live request can be crowded out of the scan and every call ends
  FAILED `PROBE_NO_ANSWER`, which is safe but stuck. Fix by hand: close the app, delete the `req-*`, `go-*`, `rsp-*` files of
  `sdmc:/3ds-mcp/probe/<proc8>/` on the card (keep `boot.txt`: the boot blocks are evidence), and start the app again.

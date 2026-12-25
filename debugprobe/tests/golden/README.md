# Golden ABI files (Phase 3 plan v3 §4)

These are written by the main loop and frozen before the lanes start (the three frame files were added in the Phase 3 fix round, review m8). Lane D (C) and lane H1 (Python) must both
round-trip every file byte for byte. Each file is plain hex text in the `xxd -p` layout (30 bytes per line); `xxd -r -p` restores the bytes. Regenerate with
`python3 make_golden.py .`, which checks its own round trip. Never hand-edit a `.hex` file.

| File | What it is |
|---|---|
| `header.hex` | §4.2 mailbox header (0x100). Example values: ready, frame_capable and files_ok set; sections at counters 0x100, pub 0x900, log 0x1220 (16 KiB ring), frame after the log (288 000-byte capacity); build id `0123456789ab+probe` |
| `counters.hex` | §4.3 counters (0x800): two named counters, one span, max_epoch 0 |
| `pub.hex` | §4.4 pub snapshot (0x920) of the two files above, with pub_begin = pub_done = 42 (a stable copy) |
| `request-hello.hex` | §4.7 `hello` (cmd 0): nonce 0, session `a1b2c3d4`, seq 1 |
| `request-hush.hex` | §4.7 `hush` (cmd 3): nonce `5eed1234`, seq 2, 30 s |
| `request-sense.hex` | (1.5) `sense` (cmd 14): nonce `5eed1234`, seq 4, lid closed with sleep for 10 s and headset in (arg `0x00000a0a`) |
| `request-feed.hex` | (1.6) `feed` (cmd 15): nonce `5eed1234`, seq 5, kind 1 (microphone), a 40-byte file (arg `0x40000028`) |
| `feed-mic.hex` | (1.6) that file: `MCPF`, version 1, kind 1, 16,364 Hz, 8 data bytes, their CRC-32, then the samples 0, 1000, -1000, 32767 |
| `marker-names.hex` | §4.7 marker names, one per line: the `hello`'s (`<exp>` = 0) and the `hush`'s, each ending in its request's CRC |
| `response-hush.hex` | §4.8 answer to the `hush`: result 5 HUSH_SET, payload `{hush_until_ms, clock_epoch}` |
| `response-reset.hex` | §4.8 answer to a `reset` (cmd 4, seq 3): result 0 OK, payload `{max_epoch = 1}` |
| `frame-gsp-rgb565.hex` | §4.6 frame answer payload (32-byte header + 153 600 pixel bytes): a bottom 320 x 240 RGB565 frame in the GSP layout, `copy_seq` 2, request session `a1b2c3d4` seq 2, `app_frame` 2; the pixels are the C test rig's pattern, byte i = (7 i + 3) mod 256. The core produces it byte for byte (`test_golden.c`) |
| `frame-row-rgba8.hex` | §4.6 frame payload (32 + 307 200 bytes): a bottom 320 x 240 RGBA8 frame in the ROW-MAJOR layout (layout 1), `copy_seq` 4, seq 5, `app_frame` 9000; byte i = (11 i + 1) mod 256. The core never writes layout 1, so C parses it, rebuilds its header from field values and checks the pixels; H1 decodes it row by row (memory order A,B,G,R) |
| `response-too-big.hex` | §4.8 whole answer file (32 + 32 bytes) to a top-screen `frame` request that does not fit the 153 600-byte section: result 3 TOO_BIG, payload = the frame header built outside the section (even `copy_seq`, here 0), `pixel_bytes` 192 000 = the size needed. The core produces it byte for byte |
| `snd-chunk-v1.hex` | (1.4) a sound chunk file (64-byte header + 16 payload bytes): n 3, flags 0x45, 16,364 Hz mono, 8 frames, gap 320, first_frame 0x100000010, first_tick 0x0123456789ABCDEF, dry 0xFFFFFFFF, dropped 7; payload CRC 0x4152652B, header CRC 0xC5B9EABD. `test_snd.c` packs it and checks both CRCs |
| `snd-answer-v1.hex` | (1.4) the 28-byte cmd 13 answer payload: started, 16,364 Hz, 1 channel, chunk_frames 32,728, keep 16, start_tick 0x1122334455 |

`frame-row-rgba8.hex` is over the public gate's 512 KB limit (a 320 x 240 RGBA8 frame is 307 232 bytes, 625 KB as hex), so it has a line
in `tools/public_allow.txt` with its blob sha: after regenerating, run `git hash-object` on it and update that line.

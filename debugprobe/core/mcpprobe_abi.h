/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe core: the ABI of plan v3 section 4, as C structs and constants. See ../ABI.md.
   All integers little-endian. The mailbox is declared aligned(8) and never packed: the 64-bit counters are read and
   written with ldrexd/strexd on the ARM11, which fault on an address that is not doubleword aligned. */
#ifndef MCPPROBE_ABI_H
#define MCPPROBE_ABI_H

#include <stddef.h>
#include <stdint.h>

#define MCPPROBE_ABI_MAJOR 1
#define MCPPROBE_ABI_MINOR 7 /* 1.1: the v2 counters block (KIT-PLAN 2.K9a); 1.2: cmds 6 to 9 and idle_until_ticks (2.K9b); 1.3: cmds 10 to 12, the frame ring and the touch log (2.K9c); 1.4: cmd 13 and the sound tap counters (SOUND-WIFI-PLAN 3.4); 1.5: cmd 14, lid, sleep and headset as the app sees them (NOHANDS-PLAN A1); 1.6: cmd 15, a file as the app's microphone (NOHANDS-PLAN A2); 1.7: cmd 15 kind 2, a picture as the app's camera (NOHANDS-PLAN A2) */

/* 4.2 header state bits */
#define MCPPROBE_ST_READY         (1u << 0)
#define MCPPROBE_ST_HUSHED        (1u << 1)
#define MCPPROBE_ST_FRAME_CAPABLE (1u << 2)
#define MCPPROBE_ST_FILES_OK      (1u << 3)
#define MCPPROBE_ST_INIT_ERROR    (1u << 4)
#define MCPPROBE_ST_BUSY          (1u << 5)
#define MCPPROBE_ST_SUSPENDED     (1u << 6)

/* 4.7 commands */
enum { MCPPROBE_CMD_HELLO = 0, MCPPROBE_CMD_STATE = 1, MCPPROBE_CMD_FRAME = 2, MCPPROBE_CMD_HUSH = 3, MCPPROBE_CMD_RESET = 4,
       MCPPROBE_CMD_IDLE = 5, /* ABI 1.1: arg 0 stop, 1 start the idle threads' counting */
       MCPPROBE_CMD_OVERRIDE = 6,       /* ABI 1.2: the request's fields (0x18..0x33) set the overrides in the set mask */
       MCPPROBE_CMD_OVERRIDE_CLEAR = 7, /* ABI 1.2: every override off, the script stopped */
       MCPPROBE_CMD_SCRIPT = 8,         /* ABI 1.2: arg = frame count; scr-<s>-<q>.bin holds the script */
       MCPPROBE_CMD_RECORD = 9,         /* ABI 1.2: arg = frames to record into rec-<s>-<q>.bin */
       MCPPROBE_CMD_DUMP_FRAMES = 10,   /* ABI 1.3: arg = the last n frame-ring entries (0: the whole ring); the dump is the answer's payload */
       MCPPROBE_CMD_DUMP_TOUCHES = 11,  /* ABI 1.3: arg = the last n touch-log entries (0: the whole log) */
       MCPPROBE_CMD_HASH_SCREENS = 12,  /* ABI 1.3: arg 1 the screen slots (4, 5) on, 0 off */
       MCPPROBE_CMD_SOUND = 13,         /* ABI 1.4: arg bits 0-15 seconds (0 stops), bits 16-17 mode (0 mono, 1 stereo, 2 full); chunks snd-<s>-<q>-<n>.bin follow */
       MCPPROBE_CMD_SENSE = 14,         /* ABI 1.5: arg = lid, headset and seconds (mcpprobe_sense.h); answered like cmds 6 to 9; cmd 7 ends both */
	       MCPPROBE_CMD_FEED = 15 };        /* ABI 1.6: arg bits 30-31 the kind (1 microphone, 2 camera), bits 0-29 the file's size (mcpprobe_feed.h); cmd 7 ends it */
/* 4.8 results */
enum {
	MCPPROBE_RES_OK = 0,
	MCPPROBE_RES_NO_FRAME = 1,
	MCPPROBE_RES_NO_EYE = 2,
	MCPPROBE_RES_TOO_BIG = 3,
	MCPPROBE_RES_BAD_SCREEN = 4,
	MCPPROBE_RES_HUSH_SET = 5
};
/* 4.6 frame formats (the GSP framebuffer formats) */
enum { MCPPROBE_FMT_RGBA8 = 0, MCPPROBE_FMT_BGR8 = 1, MCPPROBE_FMT_RGB565 = 2, MCPPROBE_FMT_RGB5A1 = 3, MCPPROBE_FMT_RGBA4 = 4 };
#define MCPPROBE_LAYOUT_GSP 0u
#define MCPPROBE_LAYOUT_ROW 1u

#define MCPPROBE_HUSH_MAX_S 600u
#define MCPPROBE_SND_SECONDS_MAX 600u /* cmd 13: the longest capture, in seconds */
#define MCPPROBE_MAX_LINE   160u /* log line incl. the newline */
#define MCPPROBE_NAME_LEN   15u  /* counter and span names: 15 characters + NUL */
#define MCPPROBE_MAX_COUNTERS 32u
#define MCPPROBE_MAX_SPANS    8u

/* 4.2 the mailbox header, 0x100 bytes */
typedef struct {
	char magic[4];                 /* 0x000 "MCPB" */
	uint16_t abi_major, abi_minor; /* 0x004 */
	uint32_t header_bytes;         /* 0x008 */
	uint32_t total_bytes;          /* 0x00C */
	uint32_t boot_nonce;           /* 0x010 */
	uint32_t state;                /* 0x014 */
	uint32_t poll_ms;              /* 0x018 */
	uint32_t uptime_ms;            /* 0x01C */
	uint32_t polls;                /* 0x020 */
	uint32_t poll_errors;          /* 0x024 */
	uint32_t poll_wall_ms_total;   /* 0x028 */
	uint32_t poll_us_max;          /* 0x02C */
	uint32_t fs_calls;             /* 0x030 */
	uint32_t req_session, req_seq; /* 0x034 */
	uint32_t req_result;           /* 0x03C */
	uint32_t req_rejected, req_expired, req_superseded, names_overflow; /* 0x040 */
	uint32_t hush_until_ms;        /* 0x050 */
	uint32_t hush_polls_at_start, hush_polls_at_end, hush_fs_calls_at_start, hush_fs_calls_at_end; /* 0x054 */
	uint32_t hush_count;           /* 0x064 */
	uint32_t clock_epoch;          /* 0x068 */
	uint32_t chunk_us_max;         /* 0x06C */
	uint32_t op_us_max;            /* 0x070 */
	uint32_t frame_copy_us_max;    /* 0x074 */
	uint32_t hush_started_ms;      /* 0x078 */
	uint32_t foreign_files;        /* 0x07C */
	char build_id[64];             /* 0x080 */
	char proc8[8];                 /* 0x0C0 */
	uint32_t counters_off, counters_bytes; /* 0x0C8 */
	uint32_t pub_off, pub_bytes;   /* 0x0D0 */
	uint32_t log_off, log_bytes;   /* 0x0D8 */
	uint32_t frame_off, frame_bytes; /* 0x0E0 */
	uint32_t pub_ms;               /* 0x0E8 */
	uint32_t answers_skipped;      /* 0x0EC answers cut short by the busy / suspend rule (the request is retried) */
	uint8_t reserved[0x100 - 0xF0]; /* 0x0F0 */
} mcpprobe_header;

/* 4.3 counters, 0x800 bytes */
typedef struct {
	char name[16];
	uint64_t value;
} mcpprobe_counter_slot;
typedef struct {
	char name[16];
	uint64_t busy_ticks; /* sum of span durations, in system ticks of the platform clock (268 111 856 Hz on a 3DS) */
	uint32_t count;
	uint32_t max_us;
} mcpprobe_span_slot;
/* ABI 1.1 (minor 1): the v2 block, at 0x440 of the counters, inside what 1.0 reserved (zero there). A group's fields are
   meaningful only when its bit of v2_present is set. */
#define MCPPROBE_V2_G_IDLE     (1u << 0)
#define MCPPROBE_V2_G_MEM      (1u << 1)
#define MCPPROBE_V2_G_SOUND    (1u << 2)
#define MCPPROBE_V2_G_GPU      (1u << 3)
#define MCPPROBE_V2_G_CLOCK    (1u << 4)
#define MCPPROBE_V2_G_STEPS    (1u << 5)
#define MCPPROBE_V2_G_SELFTEST (1u << 6)
#define MCPPROBE_V2_G_OVR      (1u << 7) /* ABI 1.2: the override / script / recording state (0x4F8..) */
#define MCPPROBE_V2_G_RING     (1u << 8) /* ABI 1.3: the frame ring and the touch log (0x510..) */
#define MCPPROBE_V2_G_SNDTAP   (1u << 9) /* ABI 1.4: the sound tap's counters (0x548..); bit 2 stays K9a's ndsp counters */
#define MCPPROBE_V2_STEP_NAME  32u
#define MCPPROBE_V2_SELFTESTS  32u
typedef struct {
	uint32_t v2_present;            /* 0x440 one bit per group above */
	uint32_t pad0;                  /* 0x444 */
	uint64_t idle_ticks[4];         /* 0x448 per core: the idle thread's run time in system ticks; 0 when that core has none */
	uint64_t idle_since_ticks;      /* 0x468 system tick when the idle counting started (a start resets idle_ticks) */
	uint32_t mem_free[3];           /* 0x470 application, system, base regions (osGetMemRegionFree) */
	uint32_t linear_free;           /* 0x47C linearSpaceFree */
	uint32_t heap_high_water;       /* 0x480 the most mallinfo().uordblks seen at a frame end */
	uint32_t ndsp_queued, ndsp_late, ndsp_dry; /* 0x484 */
	uint16_t ndsp_peak_last, ndsp_peak_max;    /* 0x490 */
	uint32_t gpu_us_last, gpu_us_max;          /* 0x494 */
	uint32_t vram_free;             /* 0x49C vramSpaceFree (group memory) */
	uint32_t gpu_hang_count, gpu_hang_frame;   /* 0x4A0 */
	uint8_t clock_mode, l2_on, core2_claimed, pad1; /* 0x4A8 clock_mode 0 = 268 MHz, 1 = 804 MHz */
	uint32_t step_seq;              /* 0x4AC odd while the name is being written */
	char step_name[MCPPROBE_V2_STEP_NAME];       /* 0x4B0 */
	uint8_t selftest[MCPPROBE_V2_SELFTESTS];     /* 0x4D0 0 none, 1 pass, 2 fail */
	uint64_t idle_until_ticks;      /* 0x4F0 ABI 1.2: 0 while counting; the stop writes the tick (since probe start) it happened at */
	/* ABI 1.2, group G_OVR: the state of cmds 6 to 9, written at every publish, so a reader sees an override that is still on */
	uint32_t ovr_mask;              /* 0x4F8 the overrides in force (MCPPROBE_OVR_M_*), 0 when none */
	uint32_t ovr_state;             /* 0x4FC bit 0 script loaded, 1 script playing, 2 script finished, 3 recording on, 4..5 rec_done (1 buffer full, 2 written, 3 failed) */
	uint32_t ovr_script_frames;     /* 0x500 frames of the loaded script */
	uint32_t ovr_script_played;     /* 0x504 frames played since the last arm */
	uint32_t ovr_rec_want;          /* 0x508 frames the recording asked for */
	uint32_t ovr_rec_n;             /* 0x50C frames recorded so far */
	/* ABI 1.3, group G_RING: the frame hash ring and the touch log (KIT-PLAN 2.K9c). head is the slot of the next entry, total the
	   entries ever written (a reader's index is a total). */
	uint32_t ring_head;             /* 0x510 */
	uint32_t ring_total;            /* 0x514 */
	uint32_t touch_head;            /* 0x518 */
	uint32_t touch_total;           /* 0x51C */
	uint32_t ring_cap;              /* 0x520 entries of the frame ring (0: this build has none) */
	uint32_t touch_cap;             /* 0x524 entries of the touch log */
	uint32_t hash_flags;            /* 0x528 bit 0 the screen slots on, 1 the ring frozen at a script's end, 2 a screen slot saw a non-linear framebuffer */
	uint32_t hash_ticks_max;        /* 0x52C the most system ticks the hashing of one frame took */
	uint64_t hash_ticks_sum;        /* 0x530 all frames' hashing time, in system ticks */
	uint64_t script_first_tick;     /* 0x538 the system tick of the first script frame served (0: none yet) */
	uint32_t hash_frames;           /* 0x540 the frames that hashed anything (the mean's divisor) */
	uint32_t reserved1;             /* 0x544 */
	/* ABI 1.4, group G_SNDTAP (SOUND-WIFI-PLAN 3.4) */
	uint32_t snd_state;             /* 0x548 bit 0 compiled, 1 sound seen (offset moved in the last 50 ms of a capture), 2 capture running */
	uint32_t snd_chunks_written;    /* 0x54C */
	uint32_t snd_chunks_dropped;    /* 0x550 drop 2: no FREE chunk buffer */
	uint32_t snd_ring_overruns;     /* 0x554 drop 1 */
	uint32_t snd_stops;             /* 0x558 segments that began after "ndsp stopped" (flag bit 2) */
	uint32_t snd_seq_next;          /* 0x55C the next chunk number n */
	uint64_t snd_frames;            /* 0x560 DSP frames captured at 32,728 Hz */
	uint8_t reserved[0x800 - 0x568]; /* 0x568 */
} mcpprobe_counters_v2;
#define MCPPROBE_DUMP_MAX_ARG 4096u /* the largest n of cmd 10 or 11 */
#define MCPPROBE_HF_SCREENS 1u
#define MCPPROBE_HF_FROZEN 2u
#define MCPPROBE_HF_NONLINEAR 4u

typedef struct {
	uint32_t n_counters, n_spans;   /* 0x000 */
	uint64_t frames;                /* 0x008 */
	uint32_t frame_us_last;         /* 0x010 */
	uint32_t frame_us_max;          /* 0x014 */
	uint32_t max_epoch;             /* 0x018 */
	uint32_t hist[7];               /* 0x01C */
	uint8_t pad0[0x40 - 0x38];
	mcpprobe_counter_slot counters[MCPPROBE_MAX_COUNTERS]; /* 0x040 */
	mcpprobe_span_slot spans[MCPPROBE_MAX_SPANS];          /* 0x340 */
	mcpprobe_counters_v2 v2;                               /* 0x440 (ABI 1.1; reserved, zero, in 1.0) */
} mcpprobe_counters;

/* 4.4 the pub snapshot, 0x920 bytes */
typedef struct {
	uint32_t pub_done;      /* 0x000 */
	uint32_t pub_uptime_ms; /* 0x004 */
	uint8_t pad0[8];
	uint64_t header_copy[0x100 / 8];   /* 0x010 */
	uint64_t counters_copy[0x800 / 8]; /* 0x110 */
	uint32_t pub_begin;     /* 0x910 */
	uint8_t pad1[12];
} mcpprobe_pub;

/* 4.5 the log ring header; char data[size] follows */
typedef struct {
	uint32_t head, size, lines, dropped;
} mcpprobe_ring_hdr;

/* 4.6 the frame section header, 32 bytes; the pixels follow */
typedef struct {
	uint32_t seq;                /* odd while the render thread copies */
	uint32_t req_session, req_seq;
	uint8_t screen, eye;
	uint16_t format;
	uint16_t width, height;
	uint16_t layout;
	uint16_t pad;
	uint32_t pixel_bytes;
	uint32_t app_frame;
} mcpprobe_frame_hdr;

#define MCPPROBE_HEADER_BYTES   0x100u
#define MCPPROBE_COUNTERS_BYTES 0x800u
#define MCPPROBE_PUB_BYTES      0x920u
#define MCPPROBE_RING_HDR_BYTES 16u
#define MCPPROBE_FRAME_HDR_BYTES 32u
#define MCPPROBE_REQ_BYTES      64u
#define MCPPROBE_RESP_HDR_BYTES 32u
#define MCPPROBE_STATE_EXTRA_BYTES 16u /* {from, to, lines, dropped} in a state answer */

_Static_assert(sizeof(mcpprobe_header) == 0x100, "header size");
_Static_assert(offsetof(mcpprobe_header, abi_major) == 0x004, "header off");
_Static_assert(offsetof(mcpprobe_header, total_bytes) == 0x00C, "header off");
_Static_assert(offsetof(mcpprobe_header, boot_nonce) == 0x010, "header off");
_Static_assert(offsetof(mcpprobe_header, state) == 0x014, "header off");
_Static_assert(offsetof(mcpprobe_header, uptime_ms) == 0x01C, "header off");
_Static_assert(offsetof(mcpprobe_header, fs_calls) == 0x030, "header off");
_Static_assert(offsetof(mcpprobe_header, req_session) == 0x034, "header off");
_Static_assert(offsetof(mcpprobe_header, req_result) == 0x03C, "header off");
_Static_assert(offsetof(mcpprobe_header, req_rejected) == 0x040, "header off");
_Static_assert(offsetof(mcpprobe_header, hush_until_ms) == 0x050, "header off");
_Static_assert(offsetof(mcpprobe_header, hush_polls_at_start) == 0x054, "header off");
_Static_assert(offsetof(mcpprobe_header, hush_count) == 0x064, "header off");
_Static_assert(offsetof(mcpprobe_header, clock_epoch) == 0x068, "header off");
_Static_assert(offsetof(mcpprobe_header, chunk_us_max) == 0x06C, "header off");
_Static_assert(offsetof(mcpprobe_header, frame_copy_us_max) == 0x074, "header off");
_Static_assert(offsetof(mcpprobe_header, hush_started_ms) == 0x078, "header off");
_Static_assert(offsetof(mcpprobe_header, foreign_files) == 0x07C, "header off");
_Static_assert(offsetof(mcpprobe_header, build_id) == 0x080, "header off");
_Static_assert(offsetof(mcpprobe_header, proc8) == 0x0C0, "header off");
_Static_assert(offsetof(mcpprobe_header, counters_off) == 0x0C8, "header off");
_Static_assert(offsetof(mcpprobe_header, frame_off) == 0x0E0, "header off");
_Static_assert(offsetof(mcpprobe_header, pub_ms) == 0x0E8, "header off");
_Static_assert(offsetof(mcpprobe_header, answers_skipped) == 0x0EC, "header off");
_Static_assert(offsetof(mcpprobe_header, reserved) == 0x0F0, "header off");

_Static_assert(sizeof(mcpprobe_counter_slot) == 24, "counter slot");
_Static_assert(sizeof(mcpprobe_span_slot) == 32, "span slot");
_Static_assert(sizeof(mcpprobe_counters) == 0x800, "counters size");
_Static_assert(offsetof(mcpprobe_counters, frames) == 0x008, "u64 offset");
_Static_assert(offsetof(mcpprobe_counters, frame_us_last) == 0x010, "counters off");
_Static_assert(offsetof(mcpprobe_counters, frame_us_max) == 0x014, "counters off");
_Static_assert(offsetof(mcpprobe_counters, max_epoch) == 0x018, "counters off");
_Static_assert(offsetof(mcpprobe_counters, hist) == 0x01C, "counters off");
_Static_assert(offsetof(mcpprobe_counters, counters) == 0x040, "counters off");
_Static_assert(offsetof(mcpprobe_counters, spans) == 0x340, "counters off");
_Static_assert(offsetof(mcpprobe_counters, v2) == 0x440, "counters off");
_Static_assert(sizeof(mcpprobe_counters_v2) == 0x800 - 0x440, "v2 block fills the reserved space");
_Static_assert(offsetof(mcpprobe_counters_v2, ovr_rec_n) == 0x50C - 0x440, "ovr_rec_n stays at 0x50C");
_Static_assert(offsetof(mcpprobe_counters_v2, ring_head) == 0x510 - 0x440, "ring group starts at 0x510");
_Static_assert(offsetof(mcpprobe_counters_v2, hash_flags) == 0x528 - 0x440, "ring group off");
_Static_assert(offsetof(mcpprobe_counters_v2, hash_ticks_sum) == 0x530 - 0x440, "ring group off");
_Static_assert(offsetof(mcpprobe_counters_v2, script_first_tick) == 0x538 - 0x440, "ring group off");
_Static_assert(offsetof(mcpprobe_counters_v2, snd_state) == 0x548 - 0x440, "the ring group ends at 0x548");
_Static_assert(offsetof(mcpprobe_counters_v2, snd_chunks_written) == 0x54C - 0x440, "sound group off");
_Static_assert(offsetof(mcpprobe_counters_v2, snd_chunks_dropped) == 0x550 - 0x440, "sound group off");
_Static_assert(offsetof(mcpprobe_counters_v2, snd_ring_overruns) == 0x554 - 0x440, "sound group off");
_Static_assert(offsetof(mcpprobe_counters_v2, snd_stops) == 0x558 - 0x440, "sound group off");
_Static_assert(offsetof(mcpprobe_counters_v2, snd_seq_next) == 0x55C - 0x440, "sound group off");
_Static_assert(offsetof(mcpprobe_counters_v2, snd_frames) == 0x560 - 0x440, "sound group off");
_Static_assert(offsetof(mcpprobe_counters_v2, reserved) == 0x568 - 0x440, "the sound group ends at 0x568");
/* every u64 offset is 0 mod 8 (review 2 m8) */
_Static_assert(offsetof(mcpprobe_counters, frames) % 8 == 0, "u64 alignment");
_Static_assert((offsetof(mcpprobe_counters, counters) + offsetof(mcpprobe_counter_slot, value)) % 8 == 0, "u64 alignment");
_Static_assert(sizeof(mcpprobe_counter_slot) % 8 == 0, "u64 alignment across slots");
_Static_assert((offsetof(mcpprobe_counters, spans) + offsetof(mcpprobe_span_slot, busy_ticks)) % 8 == 0, "u64 alignment");
_Static_assert(sizeof(mcpprobe_span_slot) % 8 == 0, "u64 alignment across slots");
_Static_assert(offsetof(mcpprobe_span_slot, busy_ticks) == 16, "span off");
_Static_assert(offsetof(mcpprobe_span_slot, count) == 24, "span off");
_Static_assert(offsetof(mcpprobe_span_slot, max_us) == 28, "span off");

_Static_assert(sizeof(mcpprobe_pub) == 0x920, "pub size");
_Static_assert(offsetof(mcpprobe_pub, header_copy) == 0x010, "pub off");
_Static_assert(offsetof(mcpprobe_pub, counters_copy) == 0x110, "pub off");
_Static_assert(offsetof(mcpprobe_pub, pub_begin) == 0x910, "pub off");
_Static_assert(offsetof(mcpprobe_pub, pub_begin) - offsetof(mcpprobe_pub, pub_done) >= 512, "bracket words >= 512 B apart");
_Static_assert(sizeof(mcpprobe_ring_hdr) == 16, "ring header");
_Static_assert(sizeof(mcpprobe_frame_hdr) == 32, "frame header");
_Static_assert(offsetof(mcpprobe_frame_hdr, screen) == 0x0C, "frame off");
_Static_assert(offsetof(mcpprobe_frame_hdr, format) == 0x0E, "frame off");
_Static_assert(offsetof(mcpprobe_frame_hdr, width) == 0x10, "frame off");
_Static_assert(offsetof(mcpprobe_frame_hdr, layout) == 0x14, "frame off");
_Static_assert(offsetof(mcpprobe_frame_hdr, pixel_bytes) == 0x18, "frame off");
_Static_assert(offsetof(mcpprobe_frame_hdr, app_frame) == 0x1C, "frame off");

/* Section layout of the mailbox for a given log size and frame capacity (plan 4.2). */
typedef struct {
	uint32_t counters_off, pub_off, log_off, log_bytes, frame_off, frame_bytes, total_bytes;
	uint32_t log_size, frame_cap;
} mcpprobe_layout;

/* 0 ok; -1 if log_size is not a power of two in 4096..65536, or frame_cap is not 0 or a multiple of 8 */
int mcpprobe_layout_make(mcpprobe_layout *l, uint32_t log_size, uint32_t frame_cap);

#endif

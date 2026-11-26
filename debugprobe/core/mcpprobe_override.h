/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe core: the ABI 1.2 input and value overrides and the input script / recording (KIT-PLAN 2.K9b), the pure part.
   Pure C11 + <stdint.h>/<string.h>: no libctru header. The libctru side (../ctr/mcpprobe_override_ctr.c) holds the
   -Wl,--wrap functions; they call the getters here and fall through to __real_<symbol> when a getter says "not overridden".

   Threads: the probe thread sets values, loads and arms a script and starts a recording (cmd 6 to 9); the app thread calls
   mcpprobe_ovr_scan (once per hidScanInput) and the getters. Values are guarded by a seqlock, the script buffer by a second
   one (a load makes the generation odd and the script unarmed, so a reader never sees a half-written script). */
#ifndef MCPPROBE_OVERRIDE_H
#define MCPPROBE_OVERRIDE_H

#include <stddef.h>
#include <stdint.h>

/* the set mask of a cmd 6 request (and of the state): one bit per override */
#define MCPPROBE_OVR_M_ACCEL 0x01u
#define MCPPROBE_OVR_M_GYRO 0x02u
#define MCPPROBE_OVR_M_SLIDER 0x04u
#define MCPPROBE_OVR_M_VOLUME 0x08u
#define MCPPROBE_OVR_M_LANGUAGE 0x10u
#define MCPPROBE_OVR_M_REGION 0x20u
#define MCPPROBE_OVR_M_TIME 0x40u
#define MCPPROBE_OVR_M_ALL 0x7Fu

/* the request's field bytes: 0x18 mask u32, 0x1C accel 3 x i16, 0x22 gyro 3 x i16, 0x28 slider u8, 0x29 volume u8, 0x2A
   language u8, 0x2B region u8, 0x2C time offset i64 ms; ends at 0x34. Offsets below are inside the 28-byte field block. */
#define MCPPROBE_OVR_FIELD_BYTES 28u
#define MCPPROBE_OVR_SLIDER_MAX 100u
#define MCPPROBE_OVR_VOLUME_MAX 63u
#define MCPPROBE_OVR_LANGUAGE_MAX 11u /* CFG_LANGUAGE_JP .. CFG_LANGUAGE_TW */
#define MCPPROBE_OVR_REGION_MAX 6u    /* CFG_REGION_JPN .. CFG_REGION_TWN */
#define MCPPROBE_OVR_TIME_MAX_MS 315360000000LL /* +- 10 years */

typedef struct {
	uint32_t mask;
	int16_t accel[3], gyro[3];
	uint8_t slider, volume, language, region;
	int64_t time_ms;
} mcpprobe_ovr_vals;

/* the status word of an answer to cmds 6 to 9 (answer payload: u32 status, u32 value) */
enum {
	MCPPROBE_OVR_OK = 0,
	MCPPROBE_OVR_E_UNSUPPORTED = 1, /* no script or record buffer in this build */
	MCPPROBE_OVR_E_RANGE = 2,       /* a field out of range, an empty or unknown mask, or a frame count above the buffer */
	MCPPROBE_OVR_E_SIZE = 3,        /* the script file is not 16 + 16 x frames bytes (v1) or 32 + 16 x frames bytes (v2) */
	MCPPROBE_OVR_E_MAGIC = 4,       /* not "MCPS", or version not 1 or 2, or the header's count differs from the request's, or a v2 flag above bit 0 / a nonzero reserved word */
	MCPPROBE_OVR_E_CRC = 5,         /* the frames' CRC-32 differs from the header's */
	MCPPROBE_OVR_E_READ = 6,        /* the script file could not be read */
	MCPPROBE_OVR_E_BUSY = 7         /* a recording is running, or finished and not yet written to its file */
};

/* the script (and record) file: a 16-byte header {magic, u32 version = 1, u32 frames, u32 crc32 of the frame bytes} and 16
   bytes per frame {u32 held, u16 touch x, u16 touch y, i16 circle x, i16 circle y, u32 reserved} */
#define MCPPROBE_SCR_HDR_BYTES 16u
#define MCPPROBE_SCR_HDR_V2_BYTES 32u /* ABI 1.3, header v2: {magic, u32 version = 2, u32 frames, u32 crc32, u64 start_tick, u32 flags, u32 reserved} */
#define MCPPROBE_SCR_F_FREEZE 1u      /* v2 flags bit 0: the frame ring freezes after the script's last frame (until the next dump, cmd 10) */
#define MCPPROBE_SCR_FRAME_BYTES 16u
#define MCPPROBE_SCR_MAX_FRAMES 36000u

typedef struct {
	uint32_t held;
	uint16_t tx, ty;
	int16_t cx, cy;
} mcpprobe_ovr_frame;

typedef struct mcpprobe_ovr {
	uint32_t off; /* S-R1: set first by mcpprobe_ovr_exit; apply, arm and rec_start then do nothing and every getter answers "not overridden" */
	/* values (probe thread writes, app thread reads) behind a seqlock */
	uint32_t vgen;
	mcpprobe_ovr_vals v;
	/* the script: buffer from the platform, validated in place */
	uint8_t *script;
	uint32_t script_cap; /* frames the buffer holds */
	uint32_t sgen;       /* odd while a load is in progress */
	uint32_t armed;      /* 1: the next scan plays frame idx */
	uint32_t nframes, idx;
	uint32_t played;     /* frames played since the last arm */
	uint32_t hdr_bytes;  /* 16 (v1) or 32 (v2): where the frames start in the loaded script */
	uint64_t start_tick; /* v2: no frame is served before the system tick reaches it (0: the next scan) */
	uint32_t freeze_arm; /* v2 flags bit 0 of the loaded script: the ring freezes after its last frame (the core clears it when it does) */
	uint64_t first_tick; /* the system tick of the first frame served since the last arm (0: none yet) */
	uint32_t cur_script_idx; /* the script frame the last scan served, or 0xFFFFFFFF when it served none (app thread) */
	uint32_t finished;   /* 1 after the last frame was played, until the next arm or clear */
	/* the frame the app saw at its last scan (app thread only) */
	uint32_t cur_valid, cur_held, cur_down, cur_up, last_held;
	uint16_t cur_tx, cur_ty;
	int16_t cur_cx, cur_cy;
	/* the recording */
	uint8_t *rec;
	uint32_t rec_cap; /* frames the buffer holds */
	uint32_t rec_want, rec_n;
	uint32_t rec_on;      /* 1: the scan appends */
	uint32_t rec_done;    /* 1: the buffer is full and not yet written; 2: written; 3: the write failed */
	uint32_t rec_session, rec_seq;
} mcpprobe_ovr;

void mcpprobe_ovr_init(mcpprobe_ovr *o, uint8_t *script_buf, uint32_t script_frames, uint8_t *rec_buf, uint32_t rec_frames);

/* ---- the request's fields ---- */
/* 0, or MCPPROBE_OVR_E_RANGE: an empty mask, a bit above MCPPROBE_OVR_M_ALL, or a field of a set bit out of range. Fields of
   bits that are not set are ignored (and are expected to be zero). */
int mcpprobe_ovr_fields_parse(const uint8_t f[MCPPROBE_OVR_FIELD_BYTES], mcpprobe_ovr_vals *out);
void mcpprobe_ovr_fields_put(uint8_t f[MCPPROBE_OVR_FIELD_BYTES], const mcpprobe_ovr_vals *v);

/* ---- values (probe thread) ---- */
void mcpprobe_ovr_apply(mcpprobe_ovr *o, const mcpprobe_ovr_vals *v); /* the fields of the set bits replace theirs */
/* every override off and the script stopped; returns the mask that was active */
uint32_t mcpprobe_ovr_clear(mcpprobe_ovr *o);
/* the probe is going: `off` is set first (a late apply from the probe thread is then ignored), then every override off, the script
   disarmed, a running recording stopped (B1, S-R1). Final: only mcpprobe_ovr_init undoes it. */
void mcpprobe_ovr_exit(mcpprobe_ovr *o);
uint32_t mcpprobe_ovr_mask(const mcpprobe_ovr *o);

/* ---- values (app thread): 1 and the value when overridden, else 0 and out untouched ---- */
int mcpprobe_ovr_get_accel(const mcpprobe_ovr *o, int16_t out[3]);
int mcpprobe_ovr_get_gyro(const mcpprobe_ovr *o, int16_t out[3]);
int mcpprobe_ovr_get_slider(const mcpprobe_ovr *o, uint8_t *percent);
int mcpprobe_ovr_get_volume(const mcpprobe_ovr *o, uint8_t *v);
int mcpprobe_ovr_get_language(const mcpprobe_ovr *o, uint8_t *v);
int mcpprobe_ovr_get_region(const mcpprobe_ovr *o, uint8_t *v);
/* the offset in ms to add to the app's clock; 0 when not overridden */
int64_t mcpprobe_ovr_time_offset(const mcpprobe_ovr *o);

/* ---- the script ---- */
/* Check a whole script file of `len` bytes against the request's frame count: MCPPROBE_OVR_OK or the E_* code. Takes header v1
   and v2, each with its own size rule (the version word, when the file has 8 bytes, picks the header size). */
int mcpprobe_ovr_script_check(const uint8_t *file, uint32_t len, uint32_t frames);
/* A load begins: the script is unarmed and readers keep out until script_load_end (probe thread). */
void mcpprobe_ovr_script_load_begin(mcpprobe_ovr *o);
void mcpprobe_ovr_script_load_end(mcpprobe_ovr *o, uint32_t frames_or_0);
/* Start playing from frame 0 at the next scan (after the answer's rename). 0 when no script is loaded. */
int mcpprobe_ovr_script_arm(mcpprobe_ovr *o);
int mcpprobe_ovr_script_playing(const mcpprobe_ovr *o);

/* ---- the app's input frame (app thread) ---- */
/* Called once per hidScanInput, after the real scan, with the real held mask, touch and circle. A playing script replaces
   them with its next frame (and a recording appends the frame the app will see). */
void mcpprobe_ovr_scan(mcpprobe_ovr *o, uint32_t real_held, uint16_t real_tx, uint16_t real_ty, int16_t real_cx, int16_t real_cy);
/* The same with the system tick of the scan: a v2 script with a start_tick serves nothing before it, and the first frame served
   records its tick in first_tick. */
void mcpprobe_ovr_scan_at(mcpprobe_ovr *o, uint64_t tick, uint32_t real_held, uint16_t real_tx, uint16_t real_ty, int16_t real_cx,
                          int16_t real_cy);
/* 1 and the value when the current frame is scripted. down/up are derived from the held mask of the previous frame. */
int mcpprobe_ovr_get_held(const mcpprobe_ovr *o, uint32_t *v);
int mcpprobe_ovr_get_down(const mcpprobe_ovr *o, uint32_t *v);
int mcpprobe_ovr_get_up(const mcpprobe_ovr *o, uint32_t *v);
int mcpprobe_ovr_get_touch(const mcpprobe_ovr *o, uint16_t *x, uint16_t *y);
int mcpprobe_ovr_get_circle(const mcpprobe_ovr *o, int16_t *x, int16_t *y);

/* ---- the recording ---- */
/* Probe thread: record `frames` frames from the next scan into rec-<session>-<seq>.bin. E_UNSUPPORTED without a buffer,
   E_RANGE for 0 or more than the buffer holds, E_BUSY while an earlier recording is unfinished or unwritten. */
int mcpprobe_ovr_rec_start(mcpprobe_ovr *o, uint32_t session, uint32_t seq, uint32_t frames);
/* Fill the 16-byte header of the finished recording ("MCPT"); returns the body length (16 x frames). */
uint32_t mcpprobe_ovr_rec_header(const mcpprobe_ovr *o, uint8_t hdr[MCPPROBE_SCR_HDR_BYTES]);

#endif

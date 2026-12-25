/* SPDX-License-Identifier: GPL-3.0-or-later
 * The pure parts of the sensor probe (slice SN-1, SENSORS.md 25.9a; debug sets only, but compiled on the host).
 * Only <stdint.h> and <string.h>: no libctru, no heap. Three things live here:
 *   1. the result-line writer and parser. A probe line is `<row> <name> <kind> key=value ...` and every value is a
 *      number (decimal, or 0x hex); the writer takes only numbers and the parser refuses anything else, so a name,
 *      an address or a picture byte cannot reach a log line (SENSORS.md 25.7, 25.16);
 *   2. the holder-check decision (SENSORS.md 25.5, 25.6): steal-detect code, status call and the port's kind in,
 *      free / SENSOR_BUSY detail / SENSOR_FAIL detail out;
 *   3. the numbers the probes keep of a picture or a sound: an FNV-1a checksum, the mean green, the settle frame,
 *      RMS and peak, and a rate. No sample is stored.
 */
#ifndef MCP_SENSE_PROBE_H
#define MCP_SENSE_PROBE_H

#include <stdint.h>

/* ---- ports: the number in bits 8-11 of the SENSOR_BUSY detail (SENSORS.md 25.6) ---- */
#define SENSE_PORT_CAM_U 0u
#define SENSE_PORT_CAM_C 1u
#define SENSE_PORT_CAM_S 2u
#define SENSE_PORT_CAM_Q 3u
#define SENSE_PORT_MIC_U 4u
#define SENSE_PORT_NFC 5u
#define SENSE_PORT_IR_U 6u
#define SENSE_PORT_IR_USER 7u
#define SENSE_PORT_IR_RST 8u
#define SENSE_PORT_QTM_S 9u
#define SENSE_PORT_CECD_U 0xAu
#define SENSE_PORT_NWM_INF 0xBu
#define SENSE_PORT_OPEN 0xFu /* found only by the non-blocking open */

/* ---- result codes the decision knows ---- */
#define SENSE_RES_STEAL_NONE 0x09401BFEu  /* svcControlService steal: no process holds a session of that name */
#define SENSE_RES_PORT_FULL 0xD0401834u   /* srvGetServiceHandle: the port's session limit is reached (non-blocking) */
#define SENSE_RES_NOT_REGISTERED 0xD0406401u /* sm: no such service on this console */
#define SENSE_RES_REFUSED 0xD8E06406u     /* sm's lock: refused */

/* The class of an open (srvGetServiceHandle) result. */
#define SENSE_OPEN_OK 0
#define SENSE_OPEN_FULL 1
#define SENSE_OPEN_NOT_REGISTERED 2
#define SENSE_OPEN_REFUSED 3
#define SENSE_OPEN_OTHER 4
int sense_open_class(uint32_t code);

/* ---- the holder-check decision ---- */
#define SENSE_VERDICT_FREE 0
#define SENSE_VERDICT_BUSY 1 /* FAILED SENSOR_BUSY; detail below */
#define SENSE_VERDICT_FAIL 2 /* FAILED SENSOR_FAIL; detail = the result code of the steal */

typedef struct {
    uint32_t steal_code;   /* svcControlService result for the port's service name (0 = a session was found) */
    int status_made;       /* a status call was made on the stolen handle */
    uint32_t status_code;  /* its result */
    int status_busy;       /* its answer: capturing or sampling now */
    int system_holder;     /* the port is a system-holder port (G-SN): judged by its status, not by presence */
    int presence_only;     /* the six nfc: ports: no status call, presence is the answer (rev2, N7) */
} SenseHolderIn;

typedef struct {
    int verdict;
    uint32_t detail; /* BUSY: bits 0-7 sensor bit, 8-11 port, 12 a status was read, 13 capturing or sampling now */
} SenseHolderOut;

SenseHolderOut sense_holder_decide(uint8_t sensor_bit, uint8_t port, const SenseHolderIn *in);

/* An open that came back SENSE_RES_PORT_FULL is a holder the table did not show: BUSY, port 0xF. */
SenseHolderOut sense_open_decide(uint8_t sensor_bit, uint32_t open_code);

/* The canary of SENSORS.md 25.1: fs:USER must be found (steal code 0) and our fresh session must be found. 0 = reliable,
 * else the SENSOR_FAIL detail (2: the holder check is unreliable). */
uint32_t sense_canary_detail(uint32_t fs_steal_code, uint32_t fresh_open_code, uint32_t fresh_steal_code);

/* ---- result lines ---- */
#define SENSE_LINE_MAX 236u /* plog drops a line over 254 characters; the writer stops at this */
#define SENSE_PARSE_FIELDS 40u

typedef struct {
    char *buf;
    uint32_t cap, len;
    int bad; /* a key or a word was not in the allowed set, or the line did not fit */
} SenseLine;

/* `<row> <name> <kind>`; row like H1b-15, name like sense-hold, kind like result. */
void sense_line_begin(SenseLine *l, char *buf, uint32_t cap, const char *row, const char *name, const char *kind);
void sense_line_dec(SenseLine *l, const char *key, uint32_t v);
void sense_line_sdec(SenseLine *l, const char *key, int32_t v);
void sense_line_hex(SenseLine *l, const char *key, uint32_t v); /* 0x%08x */
/* The finished line (NUL ended, no newline), or NULL when anything was refused or did not fit. */
const char *sense_line_end(SenseLine *l);

typedef struct {
    char row[12];
    char name[20];
    char kind[12];
    char key[SENSE_PARSE_FIELDS][24];
    int64_t val[SENSE_PARSE_FIELDS];
    uint32_t n;
} SenseParsed;

/* 0 = parsed. A word outside the character set, a value that is not a number, a repeated key, more than
 * SENSE_PARSE_FIELDS fields or a line over 254 characters: negative, and *p is cleared. */
int sense_line_parse(const char *line, SenseParsed *p);
/* 0 and *out set when the key is there, else -1. */
int sense_line_get(const SenseParsed *p, const char *key, int64_t *out);

/* ---- numbers of a picture or a sound ---- */
uint32_t sense_fnv1a(const uint8_t *data, uint32_t len);
/* RGB565 little-endian pixels: the mean of the 6-bit green, times 100 (0 to 6300). Odd trailing byte ignored. */
uint32_t sense_mean_green_x100(const uint8_t *rgb565, uint32_t len);
/* The first frame whose mean (x100) is within 2 % of the next frame's, or n when none is. */
uint32_t sense_settle_frame(const uint32_t *means, uint32_t n);
/* PCM16 signed little-endian samples (len in bytes): RMS and peak (|sample|, 32768 for -32768). */
void sense_pcm16_stats(const uint8_t *pcm, uint32_t len, uint32_t *rms, uint32_t *peak);
uint32_t sense_isqrt64(uint64_t v);
/* count events in ms milliseconds, per second (rounded down); 0 for ms == 0 */
uint32_t sense_rate_per_s(uint32_t count, uint32_t ms);
/* n 16-bit values to a flag: 1 when any is non-zero (the step probe keeps only this, never a count) */
int sense_any_nonzero16(const uint16_t *v, uint32_t n);
/* the box list of cecd (MBoxList____): the number of non-empty 16-byte names from offset 0xC, at most 24 */
uint32_t sense_cec_box_count(const uint8_t *list, uint32_t len);

/* ---- does a written value stay? (NOHANDS-PLAN B1; the debug set h1b-setsense) ----
 * The judge of one written value (a float's bits, a byte, a codec register): the probe writes it, looks every 20 ms and
 * gives each sample here. A change is a sample unlike what the probe last wrote or saw. The module cannot see who wrote. */
#define SENSE_HELD_STAYS 0
#define SENSE_HELD_CHANGED 1   /* changed once: the log gives first_ms */
#define SENSE_HELD_REWRITTEN 2 /* changed twice or more */

typedef struct {
    uint32_t last;     /* what the probe wrote or last saw */
    uint32_t changes;
    uint32_t first_ms, first_val; /* of the first change */
    uint32_t at[3];    /* the value at 1, 10 and 60 s */
    uint32_t at_set;   /* bit i: at[i] is set */
} SenseHeld;

/* The probe wrote v (the first write, on a zeroed struct, or its own write again): not a change. */
void sense_held_wrote(SenseHeld *h, uint32_t v);
/* One look, ms after the first write. 1 = this look found a change. */
int sense_held_look(SenseHeld *h, uint32_t ms, uint32_t v);
int sense_held_verdict(const SenseHeld *h);
/* `<row> <name> stays|changed|rewritten reg= wrote= changes= [first_ms= first=] [v1s=] [v10s=] [v60s=]` */
void sense_held_line(SenseLine *l, char *buf, uint32_t cap, const char *row, const char *name, const SenseHeld *h,
                     uint32_t reg, uint32_t wrote);

/* ---- one hold probe: write, look, restore (the order is here so the host test runs it) ---- */
#define SENSE_HOLD_REGS 5u
#define SENSE_HOLD_PHASES 4u

typedef struct {
    uint32_t val[SENSE_HOLD_REGS]; /* written in index order */
    uint32_t look_ms;
} SenseHoldPhase;

typedef struct {
    const char *row, *name;
    uint32_t regs, phases;
    uint32_t reg_id[SENSE_HOLD_REGS]; /* for the log: an address, or page * 256 + register */
    SenseHoldPhase phase[SENSE_HOLD_PHASES];
    int rewrite_once; /* write once more after the first change (the slider only) */
} SenseHoldPlan;

/* The console's side of a hold probe, fixed at link time (mcp_probe.c; the host test has its own), so the stack check
 * follows every call. Built only with MCP_PROBE_SETSENSE. */
#ifdef MCP_PROBE_SETSENSE
int sense_io_read(void *ctx, uint32_t i, uint32_t *v); /* 0 = read */
int sense_io_write(void *ctx, uint32_t i, uint32_t v); /* 0 = written */
uint32_t sense_io_ms(void *ctx);                       /* a millisecond clock */
void sense_io_wait(void *ctx);                         /* one look period (20 ms) */
int sense_io_stop(void *ctx);                          /* 1 = end now; the restore still runs */
void sense_io_line(void *ctx, const char *line);
#endif

/* Reads and logs the originals (`orig reg= value=`). 0 = all read; else nothing may be written. */
int sense_hold_orig(void *ctx, const SenseHoldPlan *p, uint32_t orig[SENSE_HOLD_REGS]);
/* Each phase: write, look, one verdict line per register (with phase=). Then ALWAYS the restore and `restored reg= orig=
 * now= ok=`, then `end stopped= write_failed= rewrites=`. Returns the registers that did not read back as before. */
uint32_t sense_hold_run(void *ctx, const SenseHoldPlan *p, const uint32_t orig[SENSE_HOLD_REGS]);

/* The five codec values in the write order 0/65, 0/66, 100/123, 0/116, 100/49. */
/* percent 0 to 100, as Luma v13.4 SysConfigMenu_ApplyVolumeOverride computes it for a menu override */
void sense_loud_values(uint32_t percent, uint32_t mux116, uint32_t mux49, uint32_t out[SENSE_HOLD_REGS]);
/* what the same function writes with no menu override (fixed volumes, the two mux bits) */
void sense_loud_fixed(uint32_t mux116, uint32_t mux49, uint32_t out[SENSE_HOLD_REGS]);

#endif

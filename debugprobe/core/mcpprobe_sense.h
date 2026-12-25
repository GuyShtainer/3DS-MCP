/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe core: the ABI 1.5 senses, the pure part (lid, sleep and headset as the app sees them; cmd 14). Pure C11 +
   <stdint.h>: no libctru header. The libctru side (../ctr/mcpprobe_sense_ctr.c) holds the -Wl,--wrap functions and fills
   the port below. The console itself never sleeps: only the app is told.

   Threads: the probe thread applies and clears (cmd 14, cmd 7, stop); the app thread reads the getters, records its own
   aptHook calls and runs the hold from inside aptMainLoop. The lid is one word (generation and mode) that both sides
   change with compare-exchange; the hook table belongs to the app thread. */
#ifndef MCPPROBE_SENSE_H
#define MCPPROBE_SENSE_H

#include <stdint.h>

/* the request's argument word (cmd 14) */
#define MCPPROBE_SENSE_A_LID 0x3u        /* bits 0-1: 0 leave, 1 closed, 2 closed with sleep, 3 open now */
#define MCPPROBE_SENSE_A_HEADSET_SHIFT 2 /* bits 2-3: 0 leave, 1 out, 2 in */
#define MCPPROBE_SENSE_A_SECONDS_SHIFT 8 /* bits 8-15: 1..120 with lid 1 or 2, else 0 */
#define MCPPROBE_SENSE_MAX_S 120u
enum { MCPPROBE_SENSE_LID_NONE = 0, MCPPROBE_SENSE_LID_CLOSED = 1, MCPPROBE_SENSE_LID_SLEEP = 2, MCPPROBE_SENSE_LID_OPEN = 3 };

/* the bits the senses add to ovr_mask (cmd 6 keeps refusing them: they are not in MCPPROBE_OVR_M_ALL) */
#define MCPPROBE_SENSE_M_LID 0x100u
#define MCPPROBE_SENSE_M_HEADSET 0x200u
/* and the bit they add to ovr_state: the app is held asleep now, so a still frame counter is not a hang. Asked but not held
   (sleep not allowed, or the app hangs before its next aptMainLoop) does not set it. */
#define MCPPROBE_OVR_ST_LID_SLEEP 0x40u

/* the hook events the hold runs: APT_HookType's APTHOOK_ONSLEEP and APTHOOK_ONWAKEUP */
#define MCPPROBE_SENSE_EV_SLEEP 2
#define MCPPROBE_SENSE_EV_WAKE 3

#define MCPPROBE_SENSE_HOOKS 16u

typedef void (*mcpprobe_sense_fn)(void); /* an app's hook function, opaque here: port->hook calls it as what it is */

/* what the hold calls; every member is required */
typedef struct {
	void *ctx;
	uint32_t (*now_ms)(void *ctx);
	int (*sleep_allowed)(void *ctx);
	int (*dsp_sleep)(void *ctx); /* nonzero: the sound was put to sleep and must be woken */
	void (*dsp_wake)(void *ctx);
	void (*hook)(void *ctx, mcpprobe_sense_fn fn, void *param, int ev);
	int (*step)(void *ctx); /* about 20 ms, and a real sleep may happen inside; nonzero: the app must close or go Home */
} mcpprobe_sense_port;

typedef struct mcpprobe_sense {
	uint32_t off;        /* set by mcpprobe_sense_exit: nothing is applied or answered as faked any more */
	uint32_t lid;        /* generation << 2 | MCPPROBE_SENSE_LID_NONE, _CLOSED or _SLEEP */
	uint32_t until_ms;   /* when the lid reopens by itself */
	uint32_t headset;    /* 0 not overridden, 1 out, 2 in */
	uint32_t holding;    /* the app thread is inside the hold */
	uint32_t real_sleep; /* the console really slept since the hold began */
	uint32_t full;       /* more app hooks than the table holds: sleep is refused from then on */
	uint32_t full_logged;
	uint32_t nhooks;
	struct {
		const void *cookie;
		mcpprobe_sense_fn fn;
		void *param;
	} hooks[MCPPROBE_SENSE_HOOKS]; /* in the order they were registered: run newest first, as libctru does */
} mcpprobe_sense;

/* Clears lid and headset. The hook table stays: an app may register hooks before the probe starts. */
void mcpprobe_sense_reset(mcpprobe_sense *s);
void mcpprobe_sense_exit(mcpprobe_sense *s);

/* 1: the argument is one cmd 14 accepts (something to change, seconds only with a closed lid, no unknown bit) */
int mcpprobe_sense_arg_ok(uint32_t arg);
/* 1: the hold could not run every hook (arg asks for sleep and the table is full) */
int mcpprobe_sense_refused(const mcpprobe_sense *s, uint32_t arg);
void mcpprobe_sense_apply(mcpprobe_sense *s, uint32_t arg, uint32_t now_ms);
void mcpprobe_sense_clear(mcpprobe_sense *s);
/* the MCPPROBE_SENSE_M_* bits in force now */
uint32_t mcpprobe_sense_mask(mcpprobe_sense *s, uint32_t now_ms);
/* the bits that will be in force once arg is applied */
uint32_t mcpprobe_sense_mask_after(mcpprobe_sense *s, uint32_t arg, uint32_t now_ms);
int mcpprobe_sense_sleep_asked(mcpprobe_sense *s, uint32_t now_ms);
/* 1: the app is inside the hold and its time is not up (a hook that hangs on the way out is a hang) */
int mcpprobe_sense_sleep_held(mcpprobe_sense *s, uint32_t now_ms);

/* app side */
int mcpprobe_sense_lid_closed(mcpprobe_sense *s, uint32_t now_ms);
int mcpprobe_sense_headset(const mcpprobe_sense *s); /* -1 not overridden, 0 out, 1 in */
void mcpprobe_sense_hook_add(mcpprobe_sense *s, const void *cookie, mcpprobe_sense_fn fn, void *param);
void mcpprobe_sense_hook_remove(mcpprobe_sense *s, const void *cookie);
/* the probe's own hook saw a real sleep: a running hold ends without telling the app a second time */
void mcpprobe_sense_real_sleep(mcpprobe_sense *s);
/* Call before every aptMainLoop. When sleep was asked and the app allows it, takes the app through sleep and wake-up and
   returns when the lid reopens; else returns at once. */
void mcpprobe_sense_hold(mcpprobe_sense *s, const mcpprobe_sense_port *port);

#endif

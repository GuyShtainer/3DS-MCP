/*
*   This file is part of Rosalina-MCP, a modified version of Luma3DS v13.4.
*   Copyright (C) 2026 Guy Shtainer
*
*   SPDX-License-Identifier: GPL-3.0-or-later
*
*   Additional Terms 7.b and 7.c of GPLv3 apply to the Luma3DS files this file is built with: this is a
*   modified version, marked as different from the original in the menu title.
*/

/* What the console glue files share (PLAN section 2.2): one header, no state of its own. The pure-C core never
 * includes it; it reaches the console only through plat.h. Thread map (PLAN 2.3): mcp_work (prio 0x30, core 1) owns
 * the SD, the journal and the worker; mcp_net (prio 0x21, core 1) owns every socket; the page runs on Luma's menu
 * thread and only reads the status words below and asks for a start. */
#ifndef MCP_GLUE_H
#define MCP_GLUE_H

#include <3ds.h>
#include "cmd.h"
#include "autostart.h"
#include "ini.h"
#include "lists.h"
#ifdef MCP_AUTO_UPDATE
#include "page.h"
#endif

#define MCP_CORE_SYS 1
#define MCP_PRIO_NET 0x21
#define MCP_PRIO_WORK 0x30
#define MCP_PRIO_ENC 0x3F

/* Link status words (PLAN 8.1). The page prints them; the code is the last error where the word has one. */
typedef enum {
    MCP_LINK_OFF = 0,
    MCP_LINK_STARTING,
    MCP_LINK_SETTLING,       /* finishing an interrupted write (PLAN 4.1 step 5) */
    MCP_LINK_WAIT_WIFI,      /* mcp_net: Wi-Fi is not connected */
    MCP_LINK_LISTEN_FAILED,  /* mcp_net: Wi-Fi is up and the listen failed; code = the last error */
    MCP_LINK_READY,
    MCP_LINK_LOW_MEMORY,     /* below the floor plus the socket block: link off */
    MCP_LINK_START_FAILED,   /* a start step failed; code = the call's result */
    MCP_LINK_INI_DAMAGED,    /* mcp.ini is there and does not parse: the link stays off (PLAN 8.2) */
    MCP_LINK_INERT,          /* the self-check failed (another Luma, or an Old 3DS): no MCP services at all (PLAN 3.4) */
    MCP_LINK_SKIPPED,        /* L+Y was held in the start delay: skipped this boot (PLAN 3.3 E3); A starts it */
    MCP_LINK_PAUSED,         /* the boot marker was there: "paused after a failed start", A = try again (PLAN 3.3 E2) */
    MCP_LINK_RELEASED,       /* NET_RELEASE: mcp_net is parked until the time is up (PLAN 4.7); McpNet_ReleaseLeftMin has the minutes */
    MCP_LINK_RADIO_OFF      /* WO-2: the radio is off on request (NCR_RADIO); the page says when it is back */
} McpLinkState;

/* ---- mcp_main.c ---- */
void Mcp_Init(void);       /* patch P3: creates mcp_work and returns; reads no file */
void Mcp_OnPreTerm(void);  /* patch P5: stops the link, bounded wait */
bool McpMain_Startable(void);      /* the state allows a start (the page's A) */
void McpMain_RequestStart(void); /* the page's A: start the link for this boot; ignored while it runs */
bool Mcp_IsInert(void);            /* PLAN 3.4: the self-check failed; no MCP service runs, "Save settings" is refused (P8) */
const char *McpMain_InertWord(void); /* what the page says in inert mode ("" when not inert) */
Result Mcp_SaveSettingsGate(void); /* patch P8: 0, or an error result in inert mode */
void Mcp_OnSleepQuery(void);       /* patch P4: the sleep handshake of PLAN 4.5, steps 1 to 4 (runs on Rosalina's main thread, waits at most 300 ms) */
void Mcp_OnSleepDenied(void);      /* patch P4: PTMNOTIFID_SLEEP_DENIED: step 4a */
void Mcp_OnWake(void);             /* patch P4: PTMNOTIFID_FULLY_AWAKE: step 5 */
void McpMain_SleepTick(void);      /* mcp_work, every pass: the 10 s timer of step 4a, and the wake fallback */
u32 McpMain_SleepDeniedCount(void); /* how many SLEEP_DENIED notifications came (row H1b-4 records whether the notification fired) */
bool McpMain_Boot(void);           /* mcp_work, at its start: PLAN 4.1 steps 1 to 4. true = start the link now */
void McpMain_StartEnded(bool ok);  /* mcp_work: a start finished (ok or failed): the boot marker's clock, or its removal */
void McpMain_MarkerTick(void);     /* mcp_work, every pass: deletes the boot marker 10 s after the link is up (PLAN 3.3 E2) */
void McpMain_PrepareStart(void);   /* mcp_work: before any start: reads mcp.ini; clears a stale marker when the page asked */
const AutoCfg *McpMain_Cfg(void); /* the link's settings from mcp.ini (the deny-all values while it is damaged) */
void McpMain_SetState(McpLinkState s, u32 code);
McpLinkState McpMain_State(u32 *code);
u32 McpMain_ClientCount(void);
void McpMain_SetClientCount(u32 n);
bool McpMain_StopRequested(void);
bool McpMain_StartRequested(void); /* the worker: a start was asked for */
void McpMain_EndStart(void);       /* the worker: the start ended (ok or failed); a new request is allowed */
Handle McpMain_WorkEvent(void);
#ifdef MCP_TOOL_HOLD
void McpMain_RequestHoldToggle(void); /* the debug page: hold or free the arenas after the menu closes */
bool McpMain_TakeHoldRequest(void);
#endif

/* The page's settings requests (PLAN 8.1, 8.2). The page only sets a bit; mcp_work does the file writes and the start or stop. */
#define MCP_REQ_ENABLE 1u   /* A with the mode off: enabled = 1, saved, the link starts */
#define MCP_REQ_DISABLE 2u  /* A with the link running: enabled = 0, saved, the link stops (PLAN 4.4) */
#define MCP_REQ_PRESET 4u   /* SELECT: the next preset, saved, applied to the running link */
#define MCP_REQ_RESET 8u    /* A on a damaged mcp.ini: the shipped defaults and an empty grants.txt */
#define MCP_REQ_FORGET 16u  /* Y: key.bin deleted, the RAM key cleared, every session closed */
#define MCP_REQ_UPDATE_USE 32u     /* M6d, A with an update ready: the module swap of PLAN 6.2a (cmd_update_use) */
#define MCP_REQ_UPDATE_DISCARD 64u /* M6d, X with an update ready: the staged file deleted (cmd_update_discard) */
#ifdef MCP_AUTO_UPDATE
#define MCP_REQ_TRIAL_KEEP 128u /* AU3c, A in trial mode: this module stays */
#define MCP_REQ_TRIAL_BACK 256u /* X in trial mode: the old module comes back at the restart this asks for */
#define MCP_REQ_AUTO 512u       /* A in the auto view: auto_update the other way, saved */
#define MCP_REQ_NARROW 1024u    /* with PRESET or AUTO: not a press on the console itself, so mcp_work lets it only take rights away */
void McpWork_TrialSnap(PageTrial *o);     /* the page: a copy, never waits for the trial lock */
void McpWork_TrialRequest(bool keep);     /* mcp_work: MCP_REQ_TRIAL_KEEP or _BACK */
bool McpMain_MarkerOn(void);              /* mcp_work only: this boot's marker file is there */
#endif
void McpMain_Request(u32 req);
void McpMain_RequestUpdate(u32 req, const u8 sha4[4]); /* S2: MCP_REQ_UPDATE_USE or _DISCARD for the file whose first 4 SHA bytes the page showed */
bool McpMain_SwapBegin(void);       /* UPD-SWAP: before a module file swap; false = the stop flag is set, skip it (the next start recovers) */
void McpMain_SwapEnd(void);         /* UPD-SWAP: after it, whatever the result */
void McpMain_ServeRequests(void);  /* mcp_work, every pass */
#ifdef MCP_AUTO_UPDATE
bool McpMain_AutoOn(void);          /* mcp_work only: auto_update of the settings as last read or saved */
#endif
void McpMain_GetIni(McpIni *out);  /* a copy of the settings as last read or saved (the page's lines) */
const GrantList *McpMain_Grants(void); /* the granted folders; read-only, may change between two reads (a shown line can be stale) */
bool McpMain_LinkRunning(void);    /* up or on its way (ready, waiting for Wi-Fi, listen failed, starting, settling, released) */

/* ---- mcp_probe.c: the tags of the probe tools (PLAN 3.5; each is read once by one entry function) ---- */
#ifdef MCP_TOOL_PROBE
extern const char mcp_tag_tool_probe[]; /* T1: McpProbe_Start */
#endif
#ifdef MCP_PROBE_NETCMDS
extern const char mcp_tag_probe_netcmds[]; /* T2: cmd_send */
#endif
#ifdef MCP_PROBE_NETLEVERS
extern const char mcp_tag_probe_netlevers[]; /* T3: McpProbe_NetLevers */
#endif
#ifdef MCP_PROBE_SENSE
extern const char mcp_tag_probe_sense[]; /* T1 sense set: the SN-1 probes */
#endif

/* ---- mcp_arm.c (M5-1; stubs without MCP_ARM) ---- */
void McpArm_DisarmAll(bool final); /* PLAN 4.4: stop what the link armed; may wait (mcp_work, or Rosalina's main thread in PreTerm). final: no ARM after it */
void McpArm_Init(void);            /* first thing in Mcp_Init: P6's patch lock */
void McpArm_Tick(void);            /* mcp_work, every pass: restart link-armed input when the console's address changed */
int McpArm_IrPacket(u32 from_net, u8 *buf, int len); /* patch P6: 1 to use the packet; the sender address is in network order */
int McpArm_IrEnded(bool failed, bool was_on); /* patch P6: the input thread ends; the filter is cleared; 1 = undo the patches (stub: 0, stock) */
int McpArm_AcceptPeer(u32 filter, u32 peer_net); /* patch P7: 1 to keep the connection (filter in host order, peer in network order) */

/* ---- mcp_page.c ---- */
void McpPage_SetInert(const char *word); /* Mcp_Init, inert: the menu title becomes the word (PLAN 3.4) */
void McpPage_SetSkipped(bool skipped);   /* the root item says "MCP... (skipped this boot)" while autostart was skipped (PLAN 3.3) */

/* ---- mcp_boot.c (mcp_work only: they touch the SD) ---- */
void McpBoot_MakeFolders(void);  /* /luma/mcp and /3ds-mcp/link, when missing */
void McpBoot_SetBoot(u32 boot); /* the boot count every later boot.log line carries */
int McpBoot_KeepPrev(void);     /* boot.log -> boot.prev.log (a failed start's log); the rename result */
void McpBoot_Reset(void);        /* delete boot.log: the start of a boot sequence */
void McpBoot_Log(const char *name, u32 value, bool hex); /* append "b=<boot> t=<ms> <name> <value>" (PLAN 8.2) */

#define MARKER_PATH "/3ds-mcp/link/starting" /* the boot marker (PLAN 3.3 E2): mcp_main.c and the SELFTEST 1 selector */

/* ---- mcp_work.c ---- */
void McpWork_ThreadMain(void);
CmdCtx *McpWork_Cmd(void);

/* ---- mcp_net.c ---- */
void McpEnc_ThreadMain(void);
void McpStream_StartThread(void);      /* mcp_enc: core 3 first, core 1 when that is refused */
int McpStream_WaitIdle(void);          /* start_link, before it wipes the command layer: wait (2 s) for mcp_enc to leave its pass; 1 = idle */
int McpStream_Attach(struct CmdCtx *c); /* start_link: after cmd_init; 0, or -1 when mcp_enc is still busy (nothing was touched) */
int McpStream_Detach(struct CmdCtx *c); /* mcp_net teardown: stop, wait (2 s) for mcp_enc and the arenas; 1 = the encoder is still busy */
int McpStream_Core(void);              /* the core mcp_enc runs on (-1 = not running); STATUS byte 119 via CmdCtx.enc_core */
Result McpStream_Join(s64 timeout_ns); /* pre-term: wait for mcp_enc to end */
void McpStream_Resume(void);           /* mcp_net, when the network is back after a park or a Wi-Fi loss: the encoder may run again */
void McpNet_ThreadMain(void);
Result McpNet_Start(u32 port, u32 first_reasons); /* first_reasons: netctl reasons set from the start (the radio, WO-2) */
void McpNet_Wake(void);
Result McpNet_Join(s64 timeout_ns);
/* Why the network is down on purpose (netctl.h): the reason is added under plat_lock and mcp_net is woken; it closes
 * everything, calls miniSocExit, and stays parked until the reason is cleared (or the release time is up). */
void McpNet_Suspend(u32 reason, u32 minutes);
void McpNet_Resume(u32 reason);
bool McpNet_WaitParked(u32 ms);   /* true once mcp_net has torn down (or is not running); false on the timeout */
u32 McpNet_ReleaseLeftMin(void);  /* PLAN 4.7: minutes left of a release, rounded up; 0 = none */
void McpNet_StopLink(void);       /* the page's A (turn off): mcp_net ends and the state becomes OFF */
bool McpNet_Running(void);        /* the thread has not ended */
bool McpNet_JobArenaKept(void);   /* M2-2 S1: teardown left the job arena to mcp_work because a job was running; false once given */
void McpNet_JobArenaGiven(void);  /* mcp_work: the job ended and it gave the arena */
u32 McpNet_Ip(void);              /* socGethostid(): the live address in network order, 0 when none (the page; never stored) */
u32 McpNet_BadSockets(void); /* sockets closed because O_NONBLOCK did not set (named on the page) */

/* ---- mcp_mem.c ---- */
#define MCP_FLOOR_DEFAULT 0x800000u /* PLAN 2.4: 8 MB, a build constant; mcp.ini may only raise it */
#define MCP_SOC_BLOCK 0x60000u      /* the socket block miniSocInit takes */
/* PLAN 2.4 (G1 rev4): the total-held cap is a value the core reads (CmdCtx.held_cap; 0 = none, the default); the applet room
 * is the most the long holds (job, stream output, stream snapshot) may add up to, a measured margin under what H1a-8 left
 * with the browser open (1,372,160 B less 60 KB). Only a shot goes above it, and only for its own send. */
#define MCP_APPLET_ROOM 0x140000u /* 1,310,720 B */
#define MCP_BURST_FALLBACK 1075200u /* a burst arena that cannot be mapped at its own address uses the shot arena up to this */
enum { MCP_ARENA_JOB = 0, MCP_ARENA_STREAM_OUT, MCP_ARENA_STREAM_SNAP, MCP_ARENA_SHOT, MCP_ARENA_BURST, MCP_ARENA_COUNT };
void McpMem_Init(void);
void McpMem_SetFloor(u32 bytes);
u32 McpMem_Floor(void);
bool McpMem_SocFloorOk(void); /* free SYSTEM >= floor + socket block (or the block is already held) */
void *McpMem_Take(unsigned which, u32 bytes); /* NULL when refused */
void McpMem_Give(unsigned which);
void McpMem_GiveAll(void);
void McpMem_GiveAllBut(unsigned a, unsigned b, unsigned c); /* teardown: leave arenas a, b (mcp_enc still busy) and c (a job running) alone; MCP_ARENA_COUNT = none */
void McpMem_SetHeldCap(u32 bytes); /* 0 = no cap beyond the floor; counts every arena, the debug hold and the shot included */
u32 McpMem_HeldTotal(void);        /* bytes held in all arenas, whole 4096-byte pages: CmdCtx.held_total */
/* CmdCtx.burst_take / burst_give: the burst arena at its own address (VA 0x0E800000), or the shot arena up to
 * MCP_BURST_FALLBACK bytes when that cannot be mapped. Taken only when nothing else is held, outside the cap and the room;
 * while it is held no other arena is taken. NULL when refused. */
uint8_t *McpMem_BurstTake(size_t bytes);
void McpMem_BurstGive(uint8_t *p);
#ifdef MCP_TOOL_HOLD
extern const char mcp_tag_tool_hold[]; /* T4's tag (PLAN 3.5): read by McpMem_DebugHoldToggle */
bool McpMem_DebugHoldToggle(void); /* debug switch: hold the job, stream and snapshot arenas (960 KB); true = held now */
#endif

/* ---- mcp_plat.c ---- */
void McpPlat_Init(void);
int McpPlat_LoadKey(void);
int McpPlat_RandomPrime(const uint8_t pool[32], int *jitter_ok); /* mcp_work, once per boot before the link starts: the PLAN 9.1 fallback seed when PS fails; 0 = PS works, 1 = fallback ready, <0 = no random at all */
void McpPlat_RandomFeed(uint32_t keys); /* the page: a button event, mixed into the fallback seed */
bool McpPlat_Paired(void);    /* a key is stored (key.bin was read or written); the key itself never leaves mcp_plat.c */
int McpPlat_AwaitReset(bool asked); /* after a reset call: waits 20 s when it was asked for, then starts the link again; always PLAT_E_IO */
int McpPlat_KeyForget(void);  /* mcp_work: key.bin and its .tmp deleted, the RAM key cleared, the key generation bumped; 0 or a PLAT_E_* */
#ifdef MCP_RADIO
uint32_t McpPlat_RadioBoot(uint32_t boot); /* start_link: the radio note of an earlier boot; returns the netctl reasons for McpNet_Start */
#endif
void McpPlat_Radio(int on);   /* the SELFTEST wireless_off: nwm::EXT wireless on or off (real under MCP_SELFTEST_RADIO, else a no-op stub) */
#ifdef MCP_SELFTEST_BOOT
extern const char mcp_tag_selftest_boot[]; /* the boot selectors' tag (PLAN 3.5): read by McpPlat_RunSelftestGlue, selectors 1, 3 and 5 */
#define MCP_RNG_FB_PATH "/3ds-mcp/link/rng-fallback" /* SELFTEST 3: this file present = start_link skips ps:ps */
void McpMain_MarkerDisown(void);          /* SELFTEST 1: this boot no longer watches or deletes the marker (g_marker_on = false); mcp_work only */
void McpPlat_ForceFallback(int on);       /* SELFTEST 3: McpPlat_RandomPrime takes the fallback without probing ps:ps */
u32 McpPlat_TakeParkDelay(void);          /* SELFTEST 5: the fake teardown delay in ms, 0 = none; reading it clears it (one shot) */
#endif
int McpPlat_RunSelftestGlue(unsigned selector, uint32_t arg); /* CmdCtx.selftest_glue: real under MCP_SELFTEST_RADIO or MCP_SELFTEST_BOOT, else a stub */
void McpPlat_WorkTick(void);  /* mcp_work, every pass: the radio timer (MCP_SELFTEST_RADIO) and the boot selectors (MCP_SELFTEST_BOOT) */
#ifdef MCP_SELFTEST_RADIO
extern const char mcp_tag_selftest_radio[]; /* T5c's tag (PLAN 3.5) */
#endif

#endif

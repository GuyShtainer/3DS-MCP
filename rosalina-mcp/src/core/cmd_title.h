/* SPDX-License-Identifier: GPL-3.0-or-later
 * The title commands (M7-1; PROTOCOL.md 4, 5, 6.3, 10; PLAN 7.1 to 7.3, 9.3): TITLE_LIST, INSTALL_BEGIN, INSTALL_END,
 * TITLE_DELETE, the owned list (/luma/mcp/owned.txt), the install's journal lines, the in-RAM `am_refused` flag, the
 * ticket rule and the start-up clean-up. Pure C over plat.h (the AM calls are plat_am_*). The AM and the SD are touched
 * only by the worker (mcp_work); mcp_net accepts the commands, copies DATA bytes and sends replies.
 *
 * Payloads (little-endian; every S command starts with the 16 byte op id):
 *   TITLE_LIST     (control, no op id)  u32 start -> up to TITLE_PAGE_MAX entries of 35 bytes (u64 id, u16 version, u64 size,
 *                  16 byte product code, u8 flags: bit 0 installed by this link) then u8 more.
 *   INSTALL_BEGIN  (bulk, S)  op_id, u64 size, sha(32), u64 title id, u8 replace (0 or 1)
 *                  -> OK u8 1, u32 header_len (phase 1); the Mac sends header_len bytes as DATA; -> OK u8 2 (phase 2) or ERR.
 *   INSTALL_END    (bulk)     none -> OK, or ERR (HASH_MISMATCH, AM, IO, JOURNAL, NOT_FOUND when no install is open).
 *   TITLE_DELETE   (bulk, S)  op_id, u64 title id, u8 also-ticket -> OK.
 *
 * Journal: INSTALL_BEGIN and TITLE_DELETE are `defer` entries (CmdPend.defer): cmd.c writes no line for them, this file
 * writes them all (target = the 16 hex digits of the title id). A refusal of INSTALL_BEGIN step 2, a BAD_CIA and a TITLE_DELETE
 * refusal leave the journal, the title table and the owned list exactly as they were.
 *
 * Threads: cmd_title_dispatch, cmd_title_data, cmd_title_delivered, cmd_title_owns_write, cmd_title_net_fail,
 * cmd_title_session_gone run on mcp_net; cmd_exec_title, cmd_post_title, cmd_title_pump, cmd_title_boot,
 * cmd_title_abandon on mcp_work. Everything the two share is read and written under plat_lock.
 */
#ifndef MCP_CMD_TITLE_H
#define MCP_CMD_TITLE_H

#include <stddef.h>
#include <stdint.h>

#include "cmd_fs.h"
#include "journal.h"
#include "lists.h"
#include "plat.h"
#include "session.h"
#include "sha256.h"

struct CmdCtx;
struct CmdPend;

#define CMD_T_TITLE_LIST 0x40u
#define CMD_T_INSTALL_BEGIN 0x41u
#define CMD_T_INSTALL_END 0x42u
#define CMD_T_TITLE_DELETE 0x43u

#define TITLE_OWNED_FILE "/luma/mcp/owned.txt"
#define TITLE_ENTRY_LEN 35u
#define TITLE_PAGE_MAX 28u
#define TITLE_RES_CAP 1024u
#define TITLE_HDR_MAX 16384u
#define TITLE_PROTECT_MAX 16u
#define TITLE_SD_APP_HIGH 0x00040000u
#define TITLE_SPACE_MARGIN (16ull * 1024ull * 1024ull)
#define TITLE_TICKET_PAGE 64u
#define TITLE_BOOT_OPS 8u
#define TITLE_CAPS ((1u << 6) | (1u << 7) | (1u << 8)) /* capability bits 6 title list, 7 install, 8 delete (PROTOCOL 7) */

#ifdef MCP_TITLES

enum { TX_IDLE = 0, TX_STAGED, TX_OPENING, TX_HDR, TX_HDR_FULL, TX_OPENING2, TX_DATA, TX_DEAD };

/* The homebrew file manager FBI: always protected, in addition to the ini's list. Source: the Steveice10/FBI Makefile line 28
 * (UNIQUE_ID := 0xF8001), category Application (0), variation 0; makerom programId = 0x0004<<48 | category<<32 | uniqueId<<8. */
#define TITLE_BUILTIN_PROTECT_FBI 0x000400000F800100ull

typedef struct {
    uint32_t owner;
    uint32_t order;
    uint64_t size;
    uint8_t sha[32];
    uint64_t tid;
    uint8_t replace;
    uint8_t also_ticket;
} TitleReq;

typedef struct {
    int state; /* TX_* */
    uint32_t owner;
    uint32_t order;
    uint8_t op_id[16];
    uint64_t tid;
    uint64_t size;
    uint8_t sha[32];
    int installed;      /* the title was installed at step 2 */
    int owned_was;      /* ... and the link owned it */
    int ticket_before;  /* a ticket for it was there at step 2 */
    int delete_old;     /* the old copy was deleted by this op (its ticket with it) */
    int begun;          /* the `begin` line is on the card */
    int am_open;        /* plat_am_open done */
    int started;        /* plat_am_start done and not yet finished or cancelled */
    uint8_t *arena;
    size_t arena_cap;
    uint32_t hdr_len;
    uint32_t hdr_got;
    uint64_t recv;      /* header bytes and data bytes taken from the network */
    uint64_t done;      /* bytes AM reported written (the hash has seen them) */
    Sha256Ctx hash;
    FsBlocks blk;
    int drop;           /* the connection ended, or the OK never arrived */
    int acked;          /* DEAD: mcp_net has seen the failure (cmd_title_net_fail), it no longer touches the arena */
    int end_req;        /* INSTALL_END accepted */
    unsigned fail;      /* ERR code, 0 = none */
    uint32_t fail_detail;
} TitleXfer;

typedef struct {
    uint8_t op_id[16];
    uint64_t tid;
    int used;
    int ticket_before;
    int delete_old;
    int open;       /* begin and no end line */
    int cancel_nz;  /* the last end line is a `cancel` with a non-zero result */
    int at_boot;    /* a cancel-at-boot line follows */
} TitleBootOp;

/* Static or global ONLY (about 40 KB). */
typedef struct CmdTitle {
    /* set by the glue before the link starts (cmd_title_set_protect) */
    uint64_t protect[TITLE_PROTECT_MAX];
    unsigned protect_count;
    /* owned by the core */
    int am_refused; /* in RAM only: cleared by a reboot (PLAN 7.2 step 2) */
    TitleReq req;
    int req_state; /* 0 free, 1 staged */
    TitleXfer x;
    OwnedList owned;
    int owned_ok;
    uint8_t hdr[TITLE_HDR_MAX];
    uint8_t res[TITLE_RES_CAP];
    uint16_t res_len;
    int res_busy;
    uint32_t res_owner;
    uint64_t tk[TITLE_TICKET_PAGE];
    uint64_t pend_ids[16];
    PlatTitle page[TITLE_PAGE_MAX];
    char fbuf[LISTS_OWNED_FILE_MAX];
    JournalReader jr;
    JournalLine jl;
    TitleBootOp boot[TITLE_BOOT_OPS];
    unsigned boot_lost; /* ops the boot scan had no slot for (N3) */
    uint32_t res_order; /* order of the TITLE_LIST entry that holds res (N7) */
} CmdTitle;

/* Zero the state and attach it to c (c->title = t). */
void cmd_title_init(struct CmdCtx *c, CmdTitle *t);
/* The protect list of mcp.ini (at most TITLE_PROTECT_MAX ids). */
void cmd_title_set_protect(struct CmdCtx *c, const uint64_t *ids, unsigned n);
/* Start-up, worker, after journal_load: recover and read owned.txt, then the clean-up of an install that was cut or cancelled
 * with a non-zero result (PLAN 7.2 "After a power cut"). Returns the number of ops it closed with `cancel-at-boot`. */
int cmd_title_boot(struct CmdCtx *c);

int cmd_title_is_type(uint8_t type);
int cmd_title_defer_type(uint8_t type); /* the S commands whose journal lines this file writes */
const char *cmd_title_name(uint8_t type);
int cmd_title_dispatch(Session *s, const ProtoHeader *h, const uint8_t *payload);
/* LF-1 (cmd_app.c): the protect list and the owned list by id alone, no AM call and no version or size (the launch is no install). */
int cmd_title_is_protected(const struct CmdCtx *c, uint64_t tid);
int cmd_title_owned_id(const struct CmdCtx *c, uint64_t tid);
#ifdef MCP_LAUNCH
/* APP_LAUNCH mode 2: 0 when the SD title is installed (AM), else NOT_FOUND or AM_BUSY, detail in *detail. Worker thread. */
unsigned cmd_title_installed(struct CmdCtx *c, uint64_t tid, uint32_t *detail);
#endif
int cmd_title_busy(const struct CmdCtx *c); /* a title transfer is in flight (cmd_fs refuses its own begin then) */

/* mcp_net: DATA. Same contract as cmd_fs_data; CMD_FS_E_* codes. */
long cmd_title_data(struct CmdCtx *c, uint32_t serial, const uint8_t *p, size_t n);
int cmd_title_owns_write(const struct CmdCtx *c, uint32_t serial);
void cmd_title_net_fail(struct CmdCtx *c, uint32_t serial, unsigned *code, uint32_t *detail);
void cmd_title_session_gone(struct CmdCtx *c, uint32_t serial);
const uint8_t *cmd_title_res(struct CmdCtx *c);
void cmd_title_res_free(struct CmdCtx *c);
/* The result buffer of an entry whose connection ended: freed only while it still belongs to that entry (N7). */
void cmd_title_res_free_order(struct CmdCtx *c, uint32_t order);
void cmd_title_req_free(struct CmdCtx *c, const struct CmdPend *p);
void cmd_title_delivered(struct CmdCtx *c, const struct CmdPend *p);

int cmd_exec_title(struct CmdCtx *c, struct CmdPend *p);
/* run_post: 1 = keep the entry (state PEND_HOLD), 0 = release it. */
int cmd_post_title(struct CmdCtx *c, struct CmdPend *p);
void cmd_title_undelivered(struct CmdCtx *c, struct CmdPend *p);
/* One step of the transfer (header handling, a data block, a drop). 1 = did something. */
int cmd_title_pump(struct CmdCtx *c);
/* cmd_work_cancel: the link ended with an install open. NOT the blanket 5 s `cancel` (PLAN 4.4, N1): the install's own drop
 * path runs (AM cancel, the ticket rule, a `cancel` line that tells what AM answered). */
void cmd_title_abandon(struct CmdCtx *c);

#else /* no MCP_TITLES: the four frames are unknown types (UNSUPPORTED), nothing else of this file exists (ruling 2026-11-20) */

static inline void cmd_title_init(struct CmdCtx *c, void *t) { (void)c; (void)t; }
static inline int cmd_title_is_type(uint8_t type) { (void)type; return 0; }
static inline int cmd_title_defer_type(uint8_t type) { (void)type; return 0; }
static inline const char *cmd_title_name(uint8_t type) { (void)type; return ""; }
static inline int cmd_title_dispatch(Session *s, const ProtoHeader *h, const uint8_t *payload) { (void)s; (void)h; (void)payload; return 1; }
static inline int cmd_title_busy(const struct CmdCtx *c) { (void)c; return 0; }
static inline int cmd_title_owns_write(const struct CmdCtx *c, uint32_t serial) { (void)c; (void)serial; return 0; }
static inline long cmd_title_data(struct CmdCtx *c, uint32_t serial, const uint8_t *p, size_t n) { (void)c; (void)serial; (void)p; (void)n; return 0; }
static inline void cmd_title_net_fail(struct CmdCtx *c, uint32_t serial, unsigned *code, uint32_t *detail) { (void)c; (void)serial; (void)code; (void)detail; }
static inline void cmd_title_session_gone(struct CmdCtx *c, uint32_t serial) { (void)c; (void)serial; }
static inline void cmd_title_req_free(struct CmdCtx *c, const struct CmdPend *p) { (void)c; (void)p; }
static inline void cmd_title_delivered(struct CmdCtx *c, const struct CmdPend *p) { (void)c; (void)p; }
static inline int cmd_exec_title(struct CmdCtx *c, struct CmdPend *p) { (void)c; (void)p; return 0; }
static inline int cmd_post_title(struct CmdCtx *c, struct CmdPend *p) { (void)c; (void)p; return 0; }
static inline void cmd_title_undelivered(struct CmdCtx *c, struct CmdPend *p) { (void)c; (void)p; }
static inline int cmd_title_pump(struct CmdCtx *c) { (void)c; return 0; }
static inline void cmd_title_abandon(struct CmdCtx *c) { (void)c; }

#endif /* MCP_TITLES */

#endif

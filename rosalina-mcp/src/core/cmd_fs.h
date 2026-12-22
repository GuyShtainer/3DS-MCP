/* SPDX-License-Identifier: GPL-3.0-or-later
 * The file commands and the folder grants (M6a; PROTOCOL.md 4, 6.1, 6.2; PLAN 6.2 to 6.3a, 6.5): FS_LIST, FS_STAT, FS_READ,
 * FS_WRITE_BEGIN, FS_WRITE_END, FS_DELETE, FS_MKDIR, FS_RENAME, FS_HASH, FS_FREE, ABORT, GRANT_ADD, GRANT_REVOKE,
 * GRANT_LIST. Pure C over plat.h, policy.c, fsseq.c, journal.c, lists.c and sha256.c. The SD is touched only by the worker
 * (mcp_work); the network thread (mcp_net) accepts a command, copies DATA bytes into a half buffer and sends DATA frames out
 * of one, and never waits on the card.
 *
 * Payloads (little-endian, a string is u16 length + printable ASCII, PROTOCOL.md 1; the frame flags are `h->flags`):
 *   FS_LIST    path, u32 start        -> entries, then u8 more. An entry: name (string), u64 size, u8 is-folder, u64 mtime.
 *                                        `start` counts the entries the console lists: a part file is never listed and is
 *                                        not counted. Role bulk or control.
 *   FS_STAT    path                   -> one entry (name = the last component, empty for "/"). Role bulk or control.
 *   FS_READ    path, u64 off, u32 len -> OK u32 actual, then (cmd_fs_pull) DATA frames and an END (u64 total, flag bit 0, sha).
 *   FS_WRITE_BEGIN  op_id, path, u64 size, sha(32); flag bit 0 = resume -> OK u64 N, sha(32) of the first N bytes.
 *   FS_WRITE_END    none              -> OK or ERR (HASH_MISMATCH, IO, JOURNAL).
 *   FS_DELETE  op_id, path            FS_MKDIR op_id, path        FS_RENAME op_id, from, to
 *   FS_HASH    path                   -> sha(32), u64 size           FS_FREE none -> u64 free, u64 total (control)
 *   ABORT (0x72, no payload)          -> OK. Stops the transfer of this connection and deletes a write's part file.
 *   GRANT_ADD  op_id, path            GRANT_REVOKE op_id, path (or flag bit 0 = all and no path)   (control)
 *   GRANT_LIST none                   -> u8 count, then that many strings. Answered by the network thread from memory.
 * Roles: FS_LIST and FS_STAT bulk or control; FS_FREE and GRANT_* control; the rest bulk. Any other role: ERR UNSUPPORTED.
 *
 * The bulk transfer. DATA frames are not commands: the session (glue) hands their bytes to cmd_fs_data, a download is
 * drawn out with cmd_fs_pull. The job buffer (CmdFs.arena) is two halves; the block-write rule (PLAN 6.2 Buffers): the
 * worker writes a half to the SD only whole (arena_cap / 2 bytes, 256 KB for the 512 KB arena), only a file's last block
 * shorter, never one write per received piece. FsBlocks is that bookkeeping as a pure state machine.
 */
#ifndef MCP_CMD_FS_H
#define MCP_CMD_FS_H

#include <stddef.h>
#include <stdint.h>

#include "fsseq.h"
#include "journal.h"
#include "lists.h"
#include "policy.h"
#include "proto.h"
#include "session.h"
#include "sha256.h"
#ifdef MCP_AUTO_UPDATE
#include "trial.h"
#endif

struct CmdCtx;
struct CmdPend;

#define CMD_T_GRANT_ADD 0x1Au
#define CMD_T_GRANT_REVOKE 0x1Bu
#define CMD_T_GRANT_LIST 0x1Cu
#define CMD_T_FS_LIST 0x30u
#define CMD_T_FS_STAT 0x31u
#define CMD_T_FS_READ 0x32u
#define CMD_T_FS_WRITE_BEGIN 0x33u
#define CMD_T_FS_WRITE_END 0x34u
#define CMD_T_FS_DELETE 0x35u
#define CMD_T_FS_MKDIR 0x36u
#define CMD_T_FS_RENAME 0x37u
#define CMD_T_FS_HASH 0x38u
#define CMD_T_FS_FREE 0x39u
#define CMD_T_ABORT 0x72u /* PT_ABORT */
#ifdef MCP_AUTO_UPDATE
#define CMD_T_UPDATE_APPLY 0x52u  /* AU2a: u32 sha4, 8 key bytes: puts the staged module in place as a trial (no reboot; the Mac sends REBOOT) */
#define CMD_T_UPDATE_COMMIT 0x53u /* AU2a: u32 sha4: keeps the module on trial */
#endif
#define CMD_T_SELF_UPDATE 0x50u /* M6d: stages the new module (PLAN 6.4); queued as an FS_WRITE_BEGIN of UPD_NEW with FsReq.selfup set */

/* M6d (PLAN 6.4, PROTOCOL 0x50): the staged update. UPD_CXI is the module, UPD_NEW the staged file beside it. MCP_SIZE_CAP is
 * SIZE_CAP of pins.env; build.sh passes it with -D (a host build takes the default, and a test holds the two equal). */
#define UPD_CXI "/luma/sysmodules/rosalina.cxi"
#define UPD_NEW "/luma/sysmodules/rosalina.cxi.new"
#ifndef MCP_SIZE_CAP
#define MCP_SIZE_CAP 204288u
#endif
#define UPD_MEDIA 0x200u  /* NCCH media unit */
#define UPD_TINY 0xC00u   /* sizeof(Cxi) 0xA00 + 0x200: the loader refuses this size or less (firm.c:518); cxi.py TINY_LIMIT */

#define FS_FLAG_RESUME 1u /* FS_WRITE_BEGIN */
#define FS_FLAG_ALL 1u    /* GRANT_REVOKE */
#define FS_GRANTS_FILE "/luma/mcp/grants.txt"
#define FS_SPACE_MARGIN (16ull * 1024ull * 1024ull) /* PROTOCOL 5 NO_SPACE: the bytes still to write plus 16 MB */
#define FS_FLUSH_EVERY (16ull * 1024ull * 1024ull)  /* the part file is flushed every 16 MiB while it grows (PLAN 6.2) */
#define FS_RESUME_UNIT (1ull * 1024ull * 1024ull)   /* a resume off the card trusts the length less one MiB, in whole MiB */
#define FS_RES_CAP 4096u
#define FS_FILE_MAX 0xFFFFFFFFull /* the journal's size field is 32 bits (FAT's own limit is the same) */
#define FS_DATA_MAX 65536u

/* ---- the half buffers: the block-write rule as a pure state machine ----------------------------------------------------
 * One producer and one consumer, strictly alternating over two halves. A write: mcp_net produces (the received bytes), the
 * worker consumes whole halves. A read: the worker produces (whole reads), mcp_net consumes (16 KB at a time). The caller
 * holds plat_lock around every call that changes the struct; the bytes themselves are copied outside the lock, which is safe
 * because a half in state FILLING belongs to the producer alone and one in READY to the consumer alone. */
enum { FSB_FREE = 0, FSB_FILLING, FSB_READY };
typedef struct {
    uint8_t *half[2];
    size_t block;  /* bytes of one half: arena_cap / 2 */
    size_t len[2]; /* bytes in the half */
    uint8_t st[2];
    unsigned p;    /* the half the producer fills */
    unsigned c;    /* the half the consumer takes */
    size_t c_off;  /* bytes of half c the consumer already took */
    int ended;     /* the producer has no more bytes */
} FsBlocks;

/* arena_cap must be at least 2 and even; NULL arena is refused (returns -1). */
int fsb_init(FsBlocks *b, uint8_t *arena, size_t arena_cap);
size_t fsb_prod_room(const FsBlocks *b);  /* bytes the producer may add now (0: it waits for the consumer, or it ended) */
uint8_t *fsb_prod_ptr(FsBlocks *b);       /* where they go (valid when room > 0) */
void fsb_prod_add(FsBlocks *b, size_t n); /* n <= room; a half that becomes full turns READY */
void fsb_prod_end(FsBlocks *b);           /* no more bytes: a part-filled half turns READY (the file's last, shorter block) */
size_t fsb_cons_peek(const FsBlocks *b, const uint8_t **ptr); /* bytes left of the READY half the consumer is on (0: none) */
void fsb_cons_advance(FsBlocks *b, size_t n);                  /* n <= peeked; a half taken whole turns FREE */
int fsb_finished(const FsBlocks *b);      /* ended and nothing READY */

/* ---- state ---------------------------------------------------------------------------------------------------------- */

enum { XS_IDLE = 0, XS_STAGED, XS_OPENING, XS_OPEN };
enum { XK_NONE = 0, XK_WRITE, XK_READ };

typedef struct {
    uint8_t type;
    uint16_t flags;
    uint32_t owner;
    uint32_t order; /* CmdPend.order of the entry this request belongs to (set before the entry exists: pend_order + 1) */
    uint64_t size;  /* FS_WRITE_BEGIN size; FS_READ offset */
    uint32_t len;   /* FS_READ length; FS_LIST start index */
    uint8_t sha[32];
    uint8_t selfup; /* M6d: this FS_WRITE_BEGIN is a SELF_UPDATE (no policy check, never resumed, journal name SELF_UPDATE) */
    uint32_t build; /* S3: the build number the SELF_UPDATE begin frame carried (shown only; the SHA binds the file) */
    char a[PLAT_PATH_MAX + 1u];
    char b[PLAT_PATH_MAX + 1u];
} FsReq;

typedef struct {
    int state;
    int kind;
    uint32_t owner; /* Session.serial */
    uint32_t order; /* CmdPend.order of the BEGIN / READ entry that made this transfer */
    uint8_t op_id[16];
    char path[PLAT_PATH_MAX + 1u];
    char part[PLAT_PATH_MAX + 1u];
    uint64_t size;  /* write: the declared size; read: the bytes to send */
    uint64_t off;   /* read: first byte */
    uint64_t done;  /* write: bytes the SD has (and the hash has seen); read: bytes read from the SD */
    uint64_t recv;  /* write: N plus the bytes the network side has taken */
    uint64_t served; /* read: bytes handed to cmd_fs_pull */
    uint64_t flushed;
    uint8_t sha[32];     /* write: the declared one; read: the digest once the last byte is read */
    Sha256Ctx hash;
    PlatFile f;
    int open;
    uint8_t selfup; /* M6d: a staged update: a drop deletes the part file and keeps no slot */
    uint32_t build; /* S3: its declared build number */
    int drop;       /* the connection ended: the worker drops the transfer */
    int end_req;    /* write: FS_WRITE_END was accepted; read: unused */
    int abort;      /* ABORT was accepted */
    int done_valid; /* write: done/hash are consistent (the slot may be saved) */
    int read_done;  /* read: every byte is in the halves and the digest is final */
    unsigned fail;  /* an ERR code, 0 = none */
    uint32_t fail_detail;
    FsBlocks blk;
} FsXfer;

typedef struct {
    int valid;
    char path[PLAT_PATH_MAX + 1u];
    uint64_t size;
    uint8_t sha[32];
    uint64_t n;
    Sha256Ctx hash;
} FsSlot;

/* A hash read off the SD in steps (FS_HASH, and the resume of a write from the card): one step per worker pass. */
typedef struct {
    PlatFile f;
    int open;
    uint64_t off;
    uint64_t end;
    Sha256Ctx ctx;
} FsHashJob;

/* Static or global ONLY (about 30 KB): never a local. */
typedef struct CmdFs {
    /* set by the glue before the link starts */
    uint8_t *arena;     /* the job arena (PLAN 2.4); NULL = FS_WRITE_BEGIN and FS_READ answer LOW_MEMORY */
    size_t arena_cap;   /* even; the halves are arena_cap / 2 (256 KB for 512 KB) */
    int arena_job;      /* the glue's mode: take the job arena per job (plat_job_arena_take) and give it back when the transfer goes idle */
    int bulk_mine;      /* this layer set link.bulk_running, so only it clears it (an install's flag is never touched) */
    int arena_held;     /* arena is a per-job one that cmd_fs must give back */
    int allow_write;    /* mcp.ini allow_write; off: every state change is PERM_OFF */
    /* Named levers H1a-12 may keep (PLAN 12.1 M6a): unused by the core, the glue sets and reads them. */
    uint32_t lever_sock_buf;
    uint32_t lever_second_soc;
    uint32_t lever_clock_804;
    /* owned by the core */
    PolicyGrants pg;
    GrantList gl;
    FsReq req;
    int req_state; /* 0 free, 1 staged, 2 taken by the worker */
    FsXfer x;
    FsSlot slot;
    uint8_t res[FS_RES_CAP]; /* FS_LIST / FS_STAT / GRANT_LIST reply */
    uint16_t res_len;
    int res_busy;
    uint32_t res_owner;
    uint8_t small[FS_RES_CAP + 64u]; /* scratch for the grants file and for a hash while the arena is in use */
    char lc_dir[PLAT_PATH_MAX + 1u]; /* FS_LIST: where the last page stopped, so the next page continues */
    uint32_t lc_vis;
    uint32_t lc_raw;
    int lc_valid;
    FsHashJob hj;
    GrantList gtmp;           /* the candidate list of a GRANT_ADD / GRANT_REVOKE (worker only) */
    uint8_t gbuf[FS_RES_CAP]; /* the GRANT_LIST reply (mcp_net only) */
    JournalReader jr;
    JournalLine jl;
    unsigned last_fail; /* the ERR code of the last write the card failed (for the glue's reply) */
    /* M6d: the staged update, set only after the file was read back from the SD and passed (cmd_fs.c upd_verify) */
    int upd_ready;
    uint32_t upd_build;   /* the build number the begin frame declared (S3), 0 = none */
    uint64_t upd_size;
    uint8_t upd_sha[32];
#ifdef MCP_AUTO_UPDATE
    int upd_applying;     /* AU2a: UPDATE_APPLY is inside trial_apply (set and cleared under plat_lock; trial_apply itself runs without it) */
#endif
    int upd_swap_open;    /* RAM only: a swap ended in E_IO and its `swap` line is still open; a new SELF_UPDATE is BUSY until the next link start (re-init) */
} CmdFs;

/* ---- the glue's calls ---
 * Contract for the glue (S6). Threads: cmd_fs_data, cmd_fs_pull and cmd_fs_delivered run on mcp_net; cmd_fs_pump and
 * cmd_fs_job_tick run on mcp_work. cmd_fs_data may take FEWER bytes than it was given: the glue keeps the rest of that DATA
 * payload and stops reading the socket until a later call takes it (0 = the worker has to write a block first).
 * CMD_FS_E_FAILED (cmd_fs_data) and PULL_FAIL (cmd_fs_pull) mean: call cmd_fs_net_fail, send ERR code/detail once, then drop
 * that transfer's later DATA frames without a reply until the next command. CMD_FS_E_OVER means BAD_FRAME and a close.
 * CMD_FS_E_NONE is a DATA with no write open. */

/* -------------------------------------------------------------------------------------------- */

/* Zero the state and attach it to c (c->fs = fs). arena may be NULL. */
void cmd_fs_init(struct CmdCtx *c, CmdFs *fs, uint8_t *arena, size_t arena_cap, int allow_write);
/* start_link, right after cmd_init: cmd_fs_init (arena taken per job, allow_write = perm_bits bit 0) then cmd_fs_grants_load. */
void cmd_fs_attach(struct CmdCtx *c, CmdFs *fs, uint8_t perm_bits);
/* Read /luma/mcp/grants.txt into the live list (start-up, after fsseq_list_recover). A missing, damaged or over-long file
 * leaves no grants. Returns the count, or -1 when the file was damaged. */
int cmd_fs_grants_load(struct CmdCtx *c);
unsigned cmd_fs_grant_count(const struct CmdCtx *c); /* STATUS byte 112 */

#define CMD_FS_E_NONE (-1)   /* no write for this connection */
#define CMD_FS_E_OVER (-2)   /* more bytes than the declared size: the transfer is dropped, close the connection */
#define CMD_FS_E_FAILED (-3) /* the card failed the write: cmd_fs_fail_code, then close */
/* mcp_net: bytes of a DATA frame. Takes as many as fit in the half being filled and returns that count (0 = the worker has
 * to write a block first: try again later). Negative = CMD_FS_E_*. Never touches the SD. */
long cmd_fs_data(struct CmdCtx *c, uint32_t serial, const uint8_t *p, size_t n);
unsigned cmd_fs_fail_code(const struct CmdCtx *c);
/* mcp_net: after CMD_FS_E_FAILED or PULL_FAIL. Reads the failed transfer's ERR code and detail in one locked step and, when
 * this serial owns the transfer, marks it dropped so the pump closes it (a write keeps its part file and slot and journals
 * `cancel`; a read closes). Without this call a failed transfer stays open and holds BUSY until the connection ends. */
void cmd_fs_net_fail(struct CmdCtx *c, uint32_t serial, unsigned *code, uint32_t *detail);
/* mcp_net: does this connection own an open or opening transfer? (Locked.) For the session's 60 s idle rule, beside
 * stream_owns. Not part of cmd_outstanding: that would BUSY the transfer's own WRITE_END and ABORT. */
int cmd_fs_owns(const struct CmdCtx *c, uint32_t serial);
/* A download is open for this serial (the console is the side that sends). */
int cmd_fs_owns_read(const struct CmdCtx *c, uint32_t serial);
/* Same, for a write transfer only (DATA frames are routed by this). */
int cmd_fs_owns_write(const struct CmdCtx *c, uint32_t serial);

#define PULL_DATA 1  /* *n bytes were copied */
#define PULL_WAIT 0  /* nothing yet: the worker is still reading */
#define PULL_END 2   /* the download is complete: *total and sha are the END frame's fields */
#define PULL_NONE (-1)
#define PULL_FAIL (-2) /* the read failed: close the connection */
/* mcp_net: the next bytes of the download for this connection (at most cap, usually 16 KB). */
int cmd_fs_pull(struct CmdCtx *c, uint32_t serial, uint8_t *out, size_t cap, size_t *n, uint64_t *total, uint8_t sha[32]);

/* ---- called by cmd.c ------------------------------------------------------------------------------------------------ */

int cmd_fs_is_type(uint8_t type);
const char *cmd_fs_name(uint8_t type);
int cmd_fs_dispatch(Session *s, const ProtoHeader *h, const uint8_t *payload);
void cmd_fs_session_gone(struct CmdCtx *c, uint32_t serial);
const uint8_t *cmd_fs_res(struct CmdCtx *c);
void cmd_fs_res_free(struct CmdCtx *c);
void cmd_fs_req_free(struct CmdCtx *c, const struct CmdPend *p);
void cmd_fs_line(const struct CmdCtx *c, const struct CmdPend *p, JournalLine *l);
int cmd_exec_fs(struct CmdCtx *c, struct CmdPend *p);
void cmd_fs_delivered(struct CmdCtx *c, const struct CmdPend *p); /* mcp_net, right after the OK of a BEGIN / READ was sent */
void cmd_post_fs(struct CmdCtx *c, struct CmdPend *p);
/* mcp_net or mcp_work: the user turned allow_write on or off (takes plat_lock). Off stops open uploads at the next block. */
void cmd_fs_set_allow_write(struct CmdCtx *c, int on);
void cmd_fs_undelivered(struct CmdCtx *c, struct CmdPend *p);
void cmd_fs_job_tick(struct CmdCtx *c, struct CmdPend *p, int *finished);
int cmd_fs_pump(struct CmdCtx *c);
/* M6d. cmd_update_info: 1 and the build number and the first 4 SHA-256 bytes when a verified staged update waits (page, STATUS 113 and
 * 114; takes plat_lock). cmd_update_use is the page's A (mcp_work): reads the staged file back once more and, only if it still passes,
 * runs the module swap of PLAN 6.2a (journal `swap`, delete the old .bak, two renames, `done`). cmd_update_discard is X: deletes the
 * staged file. cmd_update_stale runs at every link start, after the file recovery: a leftover .new is deleted (never offered), but only
 * while the module itself is there. */
int cmd_update_info(const struct CmdCtx *c, uint32_t *build, uint8_t sha4[4]);
/* S2: use and discard act only while the offered file's first 4 SHA bytes equal sha4 (the ones the page showed); otherwise they do nothing. */
void cmd_update_use(struct CmdCtx *c, const uint8_t sha4[4]);
void cmd_update_discard(struct CmdCtx *c, const uint8_t sha4[4]);
void cmd_update_stale(void);
#ifdef MCP_AUTO_UPDATE
/* AU2a: the glue gives the command layer the one static Trial (trial.h) after the CmdCtx is zeroed and the file layer attached. It keeps the pointer and the ini's
 * auto bit and sets capability bit 16 (CMD_CAP_TRIAL). Never called, or t NULL: the bit is clear and 0x52 and 0x53 answer UNSUPPORTED. cmd_fs_set_trial_auto changes only the
 * auto bit (the page saves it). cmd_fs_set_trial_flags fills the two cached readings STATUS sends: the boot marker is there, rosalina.cxi.bad is there. All take plat_lock. */
void cmd_fs_set_trial(struct CmdCtx *c, Trial *t, int auto_on);
void cmd_fs_set_trial_auto(struct CmdCtx *c, int auto_on);
void cmd_fs_set_trial_flags(struct CmdCtx *c, int marker_present, int bad_present);
/* 1 while UPDATE_APPLY runs trial_apply (it holds the trial lock over whole-file hashes: nothing on the network thread may call a Trial function then). */
int cmd_fs_update_applying(const struct CmdCtx *c);
/* The glue sets the same flag around trial_page_keep and trial_page_go_back (they hold the trial lock over file work too); the network thread then answers BUSY
 * and STATUS sends state 7 instead of calling a Trial function that would wait. */
void cmd_fs_set_trial_busy(struct CmdCtx *c, int on);
#endif
void cmd_fs_abandon(struct CmdCtx *c); /* M2-2 S1: close every handle of the file layer (a stop with a job running) */

#endif

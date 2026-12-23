/* SPDX-License-Identifier: GPL-3.0-or-later
 * The file commands and the folder grants (M6a). See cmd_fs.h for the payloads, the roles and the threads.
 *
 * Who touches what. mcp_net (cmd_fs_dispatch, cmd_fs_data, cmd_fs_pull, cmd_fs_session_gone) works on memory only: it parses,
 * runs the path policy (a pure function), stages ONE request (CmdFs.req) and accepts a pending entry; it fills and drains the
 * half buffers. mcp_work (cmd_exec_fs, cmd_fs_job_tick, cmd_fs_pump, the cmd_post_fs / cmd_fs_undelivered hooks) does every SD
 * call, every journal line and every hash. Fields both threads read are changed under plat_lock only; the lock is never held
 * across a plat_* call except plat_now_ms (plat.h).
 *
 * One request is staged at a time (the pending list has 8 entries and one command per connection, but the request text of a
 * path-carrying command lives here, not in the entry): a second connection's file command is ERR BUSY until the first one's
 * entry is released. The entry and the request are tied by CmdPend.order (= FsReq.order).
 *
 * A transfer (FsXfer) outlives the command that began it: FS_WRITE_BEGIN and FS_READ answer OK with `post` set; once the OK is
 * delivered cmd_fs_delivered (mcp_net) turns the transfer OPEN and the bytes flow (cmd_fs_data / cmd_fs_pull on the net side, cmd_fs_pump on
 * the worker's side). If the OK never reaches the Mac the transfer is dropped as if the connection had ended.
 */
#include "small.h"
#include "cmd_fs.h"
#include "cmd_title.h"

#include <string.h>

#include "cmd.h"
#include "plat.h"

#define MIB (1024ull * 1024ull)

/* ---- the half buffers ------------------------------------------------------------------------------------------------- */

int fsb_init(FsBlocks *b, uint8_t *arena, size_t arena_cap)
{
    if (b == NULL || arena == NULL || arena_cap < 2u || (arena_cap & 1u) != 0u) {
        return -1;
    }
    memset(b, 0, sizeof *b);
    b->block = arena_cap / 2u;
    b->half[0] = arena;
    b->half[1] = arena + b->block;
    return 0;
}

size_t fsb_prod_room(const FsBlocks *b)
{
    if (b == NULL || b->ended || (b->st[b->p] != FSB_FREE && b->st[b->p] != FSB_FILLING)) {
        return 0u;
    }
    return b->block - b->len[b->p];
}

uint8_t *fsb_prod_ptr(FsBlocks *b)
{
    return b->half[b->p] + b->len[b->p];
}

void fsb_prod_add(FsBlocks *b, size_t n)
{
    if (b == NULL || n == 0u) {
        return;
    }
    b->st[b->p] = FSB_FILLING;
    b->len[b->p] += n;
    if (b->len[b->p] >= b->block) {
        b->st[b->p] = FSB_READY;
        b->p ^= 1u;
    }
}

void fsb_prod_end(FsBlocks *b)
{
    if (b == NULL) {
        return;
    }
    if (b->st[b->p] == FSB_FILLING && b->len[b->p] > 0u) {
        b->st[b->p] = FSB_READY;
        b->p ^= 1u;
    }
    b->ended = 1;
}

size_t fsb_cons_peek(const FsBlocks *b, const uint8_t **ptr)
{
    if (b == NULL || b->st[b->c] != FSB_READY) {
        return 0u;
    }
    if (ptr != NULL) {
        *ptr = b->half[b->c] + b->c_off;
    }
    return b->len[b->c] - b->c_off;
}

void fsb_cons_advance(FsBlocks *b, size_t n)
{
    if (b == NULL || b->st[b->c] != FSB_READY) {
        return;
    }
    b->c_off += n;
    if (b->c_off >= b->len[b->c]) {
        b->len[b->c] = 0u;
        b->c_off = 0u;
        b->st[b->c] = FSB_FREE;
        b->c ^= 1u;
    }
}

int fsb_finished(const FsBlocks *b)
{
    return b != NULL && b->ended && b->st[0] != FSB_READY && b->st[1] != FSB_READY;
}

/* ---- small helpers ---------------------------------------------------------------------------------------------------- */

static unsigned char fold(unsigned char ch)
{
    return (ch >= 'A' && ch <= 'Z') ? (unsigned char)(ch + 32u) : ch;
}

static int path_eq(const char *a, const char *b)
{
    size_t i = 0;
    for (; a[i] != '\0' && b[i] != '\0'; i++) {
        if (fold((unsigned char)a[i]) != fold((unsigned char)b[i])) {
            return 0;
        }
    }
    return a[i] == b[i];
}

static void copy_str(char *dst, size_t cap, const char *src)
{
    size_t n = strlen(src);
    if (n >= cap) {
        n = cap - 1u;
    }
    memcpy(dst, src, n);
    dst[n] = '\0';
}

/* A string of PROTOCOL 1: u16 length + printable ASCII. 0 and *pos advanced, or -1. */
static int rd_str(const uint8_t *pl, size_t len, size_t *pos, char *out)
{
    size_t n;
    size_t i;
    if (*pos + 2u > len) {
        return -1;
    }
    n = rd_u16(pl + *pos);
    *pos += 2u;
    if (n == 0u || n > PLAT_PATH_MAX || *pos + n > len) {
        return -1;
    }
    for (i = 0; i < n; i++) {
        if (pl[*pos + i] < 0x20u || pl[*pos + i] > 0x7Eu) {
            return -1;
        }
    }
    memcpy(out, pl + *pos, n);
    out[n] = '\0';
    *pos += n;
    return 0;
}

static void hash_digest(const Sha256Ctx *h, uint8_t out[32])
{
    Sha256Ctx t;
    memcpy(&t, h, sizeof t);
    (void)sha256_final(&t, out);
}

static void plat_err(CmdPend *p, int rc)
{
    unsigned code = MCP_E_IO;
    switch (rc) {
    case PLAT_E_NOENT:
        code = MCP_E_NOT_FOUND;
        break;
    case PLAT_E_EXIST:
        code = MCP_E_EXISTS;
        break;
    case PLAT_E_NOSPC:
        code = MCP_E_NO_SPACE;
        break;
    case PLAT_E_NOTEMPTY:
        code = MCP_E_NOT_EMPTY;
        break;
    default:
        break;
    }
    cmd_pend_err(p, code, (uint32_t)(-rc));
}

static unsigned fail_code_of(int rc)
{
    return (rc == PLAT_E_NOSPC) ? MCP_E_NO_SPACE : MCP_E_IO;
}

static int refuse(Session *s, unsigned code, uint32_t detail)
{
    return (session_err(s, code, detail) != 0) ? 1 : 0;
}

static int bad_frame(Session *s, const ProtoHeader *h)
{
    (void)session_err(s, MCP_E_BAD_FRAME, h->type);
    return 1;
}

int cmd_fs_is_type(uint8_t type)
{
    return (type >= CMD_T_GRANT_ADD && type <= CMD_T_GRANT_LIST) || (type >= CMD_T_FS_LIST && type <= CMD_T_FS_FREE) ||
#ifdef MCP_AUTO_UPDATE
           type == CMD_T_UPDATE_APPLY || type == CMD_T_UPDATE_COMMIT ||
#endif
           type == CMD_T_ABORT || type == CMD_T_SELF_UPDATE;
}

const char *cmd_fs_name(uint8_t type)
{
    switch (type) {
    case CMD_T_GRANT_ADD:
        return "GRANT_ADD";
    case CMD_T_GRANT_REVOKE:
        return "GRANT_REVOKE";
    case CMD_T_GRANT_LIST:
        return "GRANT_LIST";
    case CMD_T_FS_LIST:
        return "FS_LIST";
    case CMD_T_FS_STAT:
        return "FS_STAT";
    case CMD_T_FS_READ:
        return "FS_READ";
    case CMD_T_FS_WRITE_BEGIN:
        return "FS_WRITE_BEGIN";
    case CMD_T_FS_WRITE_END:
        return "FS_WRITE_END";
    case CMD_T_FS_DELETE:
        return "FS_DELETE";
    case CMD_T_FS_MKDIR:
        return "FS_MKDIR";
    case CMD_T_FS_RENAME:
        return "FS_RENAME";
    case CMD_T_FS_HASH:
        return "FS_HASH";
    case CMD_T_FS_FREE:
        return "FS_FREE";
    case CMD_T_ABORT:
        return "ABORT";
    case CMD_T_SELF_UPDATE:
        return "SELF_UPDATE";
#ifdef MCP_AUTO_UPDATE
    case CMD_T_UPDATE_APPLY:
        return "UPDATE_APPLY";
    case CMD_T_UPDATE_COMMIT:
        return "UPDATE_COMMIT";
#endif
    default:
        return "UNKNOWN";
    }
}

/* The CmdPend of a transfer's journal lines after its BEGIN entry is gone (a drop, the commit). */
static void temp_pend(const FsXfer *x, CmdPend *t)
{
    memset(t, 0, sizeof *t);
    t->type = (uint8_t)CMD_T_FS_WRITE_BEGIN;
    t->nolog = 0u;
    memcpy(t->op_id, x->op_id, 16u);
}

static void sync_pg(CmdFs *fs)
{
    unsigned i;
    fs->pg.count = fs->gl.count;
    for (i = 0; i < fs->gl.count && i < POLICY_MAX_GRANTS; i++) {
        copy_str(fs->pg.folder[i], sizeof fs->pg.folder[i], fs->gl.path[i]);
    }
}

/* ---- init and the glue's calls ---------------------------------------------------------------------------------------- */

void cmd_fs_init(CmdCtx *c, CmdFs *fs, uint8_t *arena, size_t arena_cap, int allow_write)
{
    if (c == NULL || fs == NULL) {
        return;
    }
    memset(fs, 0, sizeof *fs);
    fs->arena = arena;
    fs->arena_cap = (arena != NULL) ? (arena_cap & ~(size_t)1u) : 0u;
    if (fs->arena_cap < 2u) {
        fs->arena = NULL;
        fs->arena_cap = 0u;
    }
    fs->allow_write = allow_write;
    c->fs = fs;
    c->caps_extra |= CMD_CAP_FILES | CMD_CAP_UPDATE | CMD_CAP_GRANTS; /* PROTOCOL 7: bits 4, 5 and 12 */
}

/* The glue's one call at every link start: attach the file layer, allow_write from the ini's perm bit 0, then read grants.txt.
 * The job arena (PLAN 2.4) is not held: each read, write or staged update takes it when its job starts and gives it back when
 * the transfer goes idle (arena_job; a refusal is LOW_MEMORY). The state is zeroed each time (the staged-update flags too). */
void cmd_fs_attach(CmdCtx *c, CmdFs *fs, uint8_t perm_bits)
{
    cmd_fs_init(c, fs, NULL, 0u, perm_bits & 1u);
    fs->arena_job = 1;
    (void)cmd_fs_grants_load(c);
}

/* The file layer clears link.bulk_running only when it set it (bulk_mine): an install's flag is never cleared from here. Caller holds the lock. */
static void bulk_set_locked(CmdCtx *c)
{
    c->link.bulk_running = 1;
    c->fs->bulk_mine = 1;
}

static void bulk_clear_locked(CmdCtx *c)
{
    if (c->fs->bulk_mine) {
        c->fs->bulk_mine = 0;
        c->link.bulk_running = 0;
    }
}

static void bulk_flag(CmdCtx *c, int on)
{
    plat_lock();
    if (on) {
        bulk_set_locked(c);
    } else {
        bulk_clear_locked(c);
    }
    plat_unlock();
}

/* 0 = the job has an arena (a fixed one from cmd_fs_init, or the one taken now); -1 = LOW_MEMORY. bulk_running is set first, under the
 * lock, then the arena is asked for (plat.h: the take's contract); a refused take clears it again. */
static int arena_hold(CmdCtx *c)
{
    CmdFs *fs = c->fs;
    size_t cap = 0u;
    uint8_t *a;
    int busy;
    if (fs->arena != NULL) {
        return 0;
    }
    plat_lock();
    busy = (c->link.bulk_running != 0);
    if (!busy) {
        bulk_set_locked(c);
    }
    plat_unlock();
    if (busy) {
        return -1;
    }
    a = fs->arena_job ? plat_job_arena_take(&cap) : NULL;
    cap &= ~(size_t)1u;
    if (a == NULL || cap < 2u) {
        if (a != NULL) {
            plat_job_arena_give(a);
        }
        bulk_flag(c, 0);
        return -1;
    }
    fs->arena = a;
    fs->arena_cap = cap;
    fs->arena_held = 1;
    return 0;
}

static void arena_put(CmdFs *fs)
{
    uint8_t *a = fs->arena;
    if (fs->arena_held) {
        fs->arena_held = 0;
        fs->arena = NULL;
        fs->arena_cap = 0u;
        plat_job_arena_give(a);
    }
}

int cmd_fs_grants_load(CmdCtx *c)
{
    CmdFs *fs;
    PlatStat st;
    PlatFile f;
    size_t got = 0;
    int rc;
    int bad = 0;
    if (c == NULL || c->fs == NULL) {
        return -1;
    }
    fs = c->fs;
    memset(&fs->gtmp, 0, sizeof fs->gtmp);
    rc = plat_fs_stat(FS_GRANTS_FILE, &st);
    if (rc == PLAT_E_NOENT) {
        plat_lock();
        memset(&fs->gl, 0, sizeof fs->gl);
        sync_pg(fs);
        plat_unlock();
        return 0;
    }
    if (rc != PLAT_OK || st.is_dir || st.size > LISTS_GRANTS_FILE_MAX || st.size > sizeof fs->small) {
        bad = 1;
    } else if (plat_fs_open(FS_GRANTS_FILE, PLAT_O_READ, &f) != PLAT_OK) {
        bad = 1;
    } else {
        if (plat_fs_read(f, 0, fs->small, (size_t)st.size, &got) != PLAT_OK || got != (size_t)st.size) {
            bad = 1;
        }
        (void)plat_fs_close(f);
    }
    if (!bad && grants_parse(fs->small, got, &fs->gtmp) != 0) {
        bad = 1;
    }
    if (!bad) { /* the GRANT_LIST reply must fit one frame (B3): a longer list is a damaged file */
        size_t total = 1u;
        unsigned k;
        for (k = 0; k < fs->gtmp.count && k < LISTS_MAX_GRANTS; k++) {
            total += 2u + strlen(fs->gtmp.path[k]);
        }
        if (total > FS_RES_CAP) {
            bad = 1;
        }
    }
    if (bad) {
        memset(&fs->gtmp, 0, sizeof fs->gtmp);
    }
    plat_lock();
    fs->gl = fs->gtmp;
    sync_pg(fs);
    plat_unlock();
    return bad ? -1 : (int)fs->gl.count;
}

void cmd_fs_set_allow_write(CmdCtx *c, int on)
{
    if (c == NULL || c->fs == NULL) {
        return;
    }
    plat_lock();
    c->fs->allow_write = on ? 1 : 0;
    plat_unlock();
}

unsigned cmd_fs_grant_count(const CmdCtx *c)
{
    unsigned n;
    if (c == NULL || c->fs == NULL) {
        return 0u;
    }
    plat_lock();
    n = c->fs->gl.count;
    plat_unlock();
    return n;
}

/* ---- policy, under the lock (the grants change under it) -------------------------------------------------------------- */

#define PK_WRITE 0
#define PK_MKDIR 1
#define PK_DELETE 2

/* 0 = allowed, else the ERR code; *detail = the policy verdict. */
static unsigned state_refusal(CmdFs *fs, int kind, const char *path, uint32_t *detail)
{
    PolicyVerdict v;
    unsigned code = 0u;
    plat_lock();
    if (!fs->allow_write) {
        code = MCP_E_PERM_OFF;
        *detail = 0u;
    } else {
        v = (kind == PK_WRITE) ? policy_may_write(path, &fs->pg)
                               : ((kind == PK_MKDIR) ? policy_may_mkdir(path, &fs->pg) : policy_may_delete(path, &fs->pg));
        if (v != POLICY_OK) {
            code = MCP_E_POLICY;
            *detail = (uint32_t)v;
        }
    }
    plat_unlock();
    return code;
}

static unsigned rename_refusal(CmdFs *fs, const char *from, const char *to, uint32_t *detail)
{
    PolicyVerdict v;
    unsigned code = 0u;
    plat_lock();
    if (!fs->allow_write) {
        code = MCP_E_PERM_OFF;
        *detail = 0u;
    } else {
        v = policy_may_rename(from, to, &fs->pg);
        if (v != POLICY_OK) {
            code = MCP_E_POLICY;
            *detail = (uint32_t)v;
        }
    }
    plat_unlock();
    return code;
}

/* ---- staging a request ------------------------------------------------------------------------------------------------ */

/* Claim the one request slot; 0 or -1 (busy). */
static int claim_req(CmdFs *fs)
{
    int ok = 0;
    plat_lock();
    if (fs->req_state == 0) {
        fs->req_state = 1;
        ok = 1;
    }
    plat_unlock();
    if (ok) {
        memset(&fs->req, 0, sizeof fs->req);
    }
    return ok ? 0 : -1;
}

static void unclaim_req(CmdFs *fs, uint32_t order)
{
    plat_lock();
    if (fs->req_state != 0 && fs->req.order == order) {
        fs->req_state = 0;
    }
    if (fs->x.state == XS_STAGED && fs->x.order == order) {
        fs->x.state = XS_IDLE;
    }
    plat_unlock();
}

/* Free the request slot at once (a bad frame, a refusal), under the lock. */
static void drop_req(CmdFs *fs)
{
    plat_lock();
    fs->req_state = 0;
    plat_unlock();
}

/* Queue the staged request: with an op id (has_op) or without. xkind != XK_NONE also claims the transfer slot. */
static int queue_req(Session *s, const ProtoHeader *h, const uint8_t *payload, int has_op, uint8_t jkind, int xkind)
{
    CmdCtx *c = s->cmd;
    CmdFs *fs = c->fs;
    int busy = 0;
    int queued = 0;
    int rc;
    uint32_t order;
    plat_lock();
    order = c->pend_order + 1u;
    fs->req.order = order;
    fs->req.type = (uint8_t)h->type;
    fs->req.owner = s->serial;
    if (xkind != XK_NONE) {
        if (fs->x.state != XS_IDLE) {
            busy = 1;
        } else {
            fs->x.state = XS_STAGED;
            fs->x.kind = xkind;
            fs->x.owner = s->serial;
            fs->x.order = order;
            fs->x.drop = 0;
            fs->x.fail = 0u;
        }
    }
    plat_unlock();
    if (busy) {
        drop_req(fs);
        return refuse(s, MCP_E_BUSY, 0u);
    }
    rc = has_op ? cmd_s_accept_q(s, h, payload, jkind, 0u, 0u, &queued) : cmd_w_accept(s, h, jkind, 0u, 0u, &queued);
    if (!queued) {
        unclaim_req(fs, order);
    }
    return rc;
}

/* A command with no staged request (FS_WRITE_END, ABORT, FS_FREE). */
static int queue_plain(Session *s, const ProtoHeader *h, uint8_t jkind, int *queued)
{
    return cmd_w_accept(s, h, jkind, 0u, 0u, queued);
}

static FsReq *req_of(CmdFs *fs, const CmdPend *p)
{
    return (fs->req_state != 0 && fs->req.order == p->order) ? &fs->req : NULL;
}

/* ---- the network side: dispatch --------------------------------------------------------------------------------------- */

static int role_ok(uint8_t type, unsigned role)
{
    switch (type) {
    case CMD_T_GRANT_ADD:
    case CMD_T_GRANT_REVOKE:
    case CMD_T_GRANT_LIST:
    case CMD_T_FS_FREE:
        return role == MCP_ROLE_CONTROL;
    case CMD_T_FS_LIST:
    case CMD_T_FS_STAT:
        return role == MCP_ROLE_CONTROL || role == MCP_ROLE_BULK;
    default:
        return role == MCP_ROLE_BULK;
    }
}

static uint8_t job_kind_of(uint8_t type)
{
    switch (type) {
    case CMD_T_FS_WRITE_BEGIN:
    case CMD_T_FS_WRITE_END:
        return JOB_WRITE;
    case CMD_T_FS_READ:
        return JOB_READ;
    case CMD_T_FS_HASH:
        return JOB_HASH;
    default:
        return JOB_OTHER;
    }
}

/* One transfer at a time, and a connection in a transfer takes no other command but FS_WRITE_END and ABORT. */
static int transfer_busy(CmdFs *fs, uint32_t serial, uint8_t type)
{
    int busy = 0;
    plat_lock();
    if (fs->x.state != XS_IDLE) {
        if (fs->x.owner == serial) {
            busy = (type != CMD_T_FS_WRITE_END && type != CMD_T_ABORT);
        } else {
            busy = (type == CMD_T_FS_WRITE_BEGIN || type == CMD_T_SELF_UPDATE || type == CMD_T_FS_READ || type == CMD_T_FS_HASH);
#ifdef MCP_AUTO_UPDATE
            busy = busy || type == CMD_T_UPDATE_APPLY || type == CMD_T_UPDATE_COMMIT; /* AU2a: both are busy while any transfer is open */
#endif
        }
    }
    plat_unlock();
    return busy;
}

static int dispatch_grant_list(Session *s, const ProtoHeader *h)
{
    CmdFs *fs = s->cmd->fs;
    size_t at = 1u;
    unsigned i;
    int overflow = 0;
    if (h->len != 0u) {
        return bad_frame(s, h);
    }
    plat_lock();
    fs->gbuf[0] = (uint8_t)fs->gl.count;
    for (i = 0; i < fs->gl.count && i < LISTS_MAX_GRANTS; i++) {
        size_t n = strlen(fs->gl.path[i]);
        if (at + 2u + n > sizeof fs->gbuf) {
            overflow = 1;
            break;
        }
        wr_u16(fs->gbuf + at, (uint16_t)n);
        memcpy(fs->gbuf + at + 2u, fs->gl.path[i], n);
        at += 2u + n;
    }
    plat_unlock();
    if (overflow) {
        return refuse(s, MCP_E_IO, 0u);
    }
    return (session_ok(s, fs->gbuf, at) != 0) ? 1 : 0;
}

/* The listing must fit one frame (PROTOCOL 2: 4,096): a grant that would break that is TOO_BIG. */
static int grants_fit(const CmdFs *fs, const char *adding)
{
    size_t total = 1u + 2u + strlen(adding);
    unsigned i;
    for (i = 0; i < fs->gl.count; i++) {
        total += 2u + strlen(fs->gl.path[i]);
    }
    return total <= FS_RES_CAP;
}

static int grant_present(const CmdFs *fs, const char *path)
{
    unsigned i;
    for (i = 0; i < fs->gl.count; i++) {
        if (path_eq(fs->gl.path[i], path)) {
            return 1;
        }
    }
    return 0;
}

static int dispatch_grant_add(Session *s, const ProtoHeader *h, const uint8_t *pl)
{
    CmdFs *fs = s->cmd->fs;
    size_t pos = 16u;
    PolicyVerdict v;
    unsigned err = 0u;
    uint32_t det = 0u;
    if (h->len < 18u || claim_req(fs) != 0) {
        return (h->len < 18u) ? bad_frame(s, h) : refuse(s, MCP_E_BUSY, 0u);
    }
    if (rd_str(pl, h->len, &pos, fs->req.a) != 0 || pos != h->len) {
        drop_req(fs);
        return bad_frame(s, h);
    }
    plat_lock();
    if (!fs->allow_write) {
        err = MCP_E_PERM_OFF;
    } else if ((v = policy_may_grant(fs->req.a, 0)) != POLICY_OK) {
        err = MCP_E_POLICY;
        det = (uint32_t)v;
    } else if (!grants_path_ok(fs->req.a)) {
        err = MCP_E_POLICY;
        det = 100u;
    } else if (!grant_present(fs, fs->req.a) && (fs->gl.count >= POLICY_MAX_GRANTS || !grants_fit(fs, fs->req.a))) {
        err = MCP_E_TOO_BIG;
        det = fs->gl.count;
    }
    plat_unlock();
    if (err != 0u) {
        drop_req(fs);
        return refuse(s, err, det);
    }
    return queue_req(s, h, pl, 1, JOB_OTHER, XK_NONE);
}

static int dispatch_grant_revoke(Session *s, const ProtoHeader *h, const uint8_t *pl)
{
    CmdFs *fs = s->cmd->fs;
    size_t pos = 16u;
    int all = (h->flags & FS_FLAG_ALL) != 0u;
    if (h->len < 16u || (all && h->len != 16u) || (!all && h->len < 18u)) {
        return bad_frame(s, h);
    }
    if (claim_req(fs) != 0) {
        return refuse(s, MCP_E_BUSY, 0u);
    }
    fs->req.flags = h->flags;
    if (!all && (rd_str(pl, h->len, &pos, fs->req.a) != 0 || pos != h->len)) {
        drop_req(fs);
        return bad_frame(s, h);
    }
    return queue_req(s, h, pl, 1, JOB_OTHER, XK_NONE);
}

/* One path (and for READ / LIST an extra field) with no op id: LIST, STAT, HASH, READ. */
static int dispatch_read_side(Session *s, const ProtoHeader *h, const uint8_t *pl)
{
    CmdFs *fs = s->cmd->fs;
    size_t pos = 0;
    size_t need_extra = (h->type == CMD_T_FS_LIST) ? 4u : ((h->type == CMD_T_FS_READ) ? 12u : 0u);
    PolicyVerdict v;
    int xkind = XK_NONE;
    if (claim_req(fs) != 0) {
        return refuse(s, MCP_E_BUSY, 0u);
    }
    if (rd_str(pl, h->len, &pos, fs->req.a) != 0 || pos + need_extra != h->len) {
        drop_req(fs);
        return bad_frame(s, h);
    }
    if (h->type == CMD_T_FS_LIST) {
        fs->req.len = rd_u32(pl + pos);
    } else if (h->type == CMD_T_FS_READ) {
        fs->req.size = rd_u64(pl + pos);
        fs->req.len = rd_u32(pl + pos + 8u);
        xkind = XK_READ;
    }
    v = policy_may_read(fs->req.a);
    if (v != POLICY_OK) {
        drop_req(fs);
        return refuse(s, MCP_E_POLICY, (uint32_t)v);
    }
    if (h->type == CMD_T_FS_READ && fs->arena == NULL && !fs->arena_job) {
        drop_req(fs);
        return refuse(s, MCP_E_LOW_MEMORY, 0u);
    }
    return queue_req(s, h, pl, 0, job_kind_of((uint8_t)h->type), xkind);
}

static int dispatch_write_begin(Session *s, const ProtoHeader *h, const uint8_t *pl)
{
    CmdFs *fs = s->cmd->fs;
    size_t pos = 16u;
    unsigned err = 0u;
    uint32_t det = 0u;
    if (h->len < 18u + 8u + 32u || claim_req(fs) != 0) {
        return (h->len < 18u + 8u + 32u) ? bad_frame(s, h) : refuse(s, MCP_E_BUSY, 0u);
    }
    if (rd_str(pl, h->len, &pos, fs->req.a) != 0 || pos + 8u + 32u != h->len) {
        drop_req(fs);
        return bad_frame(s, h);
    }
    fs->req.size = rd_u64(pl + pos);
    memcpy(fs->req.sha, pl + pos + 8u, 32u);
    fs->req.flags = h->flags;
    err = state_refusal(fs, PK_WRITE, fs->req.a, &det);
    if (err == 0u && strlen(fs->req.a) + sizeof FSSEQ_PART_SUFFIX - 1u > PLAT_PATH_MAX) {
        err = MCP_E_POLICY; /* the part file's name would not fit */
        det = 101u;
    }
    if (err == 0u && fs->req.size > FS_FILE_MAX) {
        err = MCP_E_TOO_BIG;
    }
    if (err == 0u && fs->arena == NULL && !fs->arena_job) {
        err = MCP_E_LOW_MEMORY;
    }
    if (err != 0u) {
        drop_req(fs);
        return refuse(s, err, det);
    }
    return queue_req(s, h, pl, 1, JOB_WRITE, XK_WRITE);
}

#ifdef MCP_AUTO_UPDATE
static int trial_busy_now(CmdFs *fs);
#endif

/* M6d: SELF_UPDATE = op id, u64 size, SHA-256, u32 build number (S3; shown only; no path: the staged file is always UPD_NEW). It runs as an FS_WRITE_BEGIN of that file with
 * FsReq.selfup set: the same part file, the same hash of what was written, the same DATA and FS_WRITE_END. A size no module can have
 * (the loader's floor, not a whole media unit, over SIZE_CAP) is refused before a byte is taken. */
static int dispatch_self_update(Session *s, const ProtoHeader *h, const uint8_t *pl)
{
    CmdFs *fs = s->cmd->fs;
    ProtoHeader w = *h;
    if (h->len != 16u + 8u + 32u + 4u) {
        return bad_frame(s, h);
    }
#ifdef MCP_AUTO_UPDATE
    if (s->cmd->trial != NULL) { /* AU2a / plan 4.9: no new stage while a record exists (the module files are the trial's) */
        if (trial_busy_now(fs)) {
            return refuse(s, MCP_E_BUSY, 0u);
        }
        if (trial_is_open(s->cmd->trial)) {
            return refuse(s, MCP_E_TRIAL, MCP_TRIAL_D_TRIAL_OPEN);
        }
        if (fsseq_swap_left_open()) { /* a swap line left open: the next link start would swap in whatever .new holds */
            return refuse(s, MCP_E_BUSY, 0u);
        }
    }
#endif
    if (fs->upd_swap_open || claim_req(fs) != 0) { /* S1: an open `swap` line must meet recovery before a new .new exists */
        return refuse(s, MCP_E_BUSY, 0u);
    }
    copy_str(fs->req.a, sizeof fs->req.a, UPD_NEW);
    fs->req.size = rd_u64(pl + 16u);
    memcpy(fs->req.sha, pl + 24u, 32u);
    fs->req.build = rd_u32(pl + 56u);
    fs->req.selfup = 1u;
    if (fs->req.size <= UPD_TINY || fs->req.size > MCP_SIZE_CAP || fs->req.size % UPD_MEDIA != 0u || (fs->arena == NULL && !fs->arena_job)) {
        unsigned err = (fs->arena == NULL && !fs->arena_job) ? MCP_E_LOW_MEMORY : MCP_E_BAD_MODULE;
        drop_req(fs);
        return refuse(s, err, 3u);
    }
    w.type = CMD_T_FS_WRITE_BEGIN;
    return queue_req(s, &w, pl, 1, JOB_STAGED, XK_WRITE);
}

#ifdef MCP_AUTO_UPDATE
/* AU2a: UPDATE_APPLY = u32 sha4 (the first 4 bytes of the staged SHA-256) + 8 key bytes; UPDATE_COMMIT = u32 sha4. No op id and no journal line (the trial's own
 * record is the log). Every check runs at execution, on the worker (exec_update_apply); dispatch only frames the request. The 12 or 4 bytes ride in FsReq.sha. */
static int dispatch_update(Session *s, const ProtoHeader *h, const uint8_t *pl)
{
    CmdFs *fs = s->cmd->fs;
    size_t want = (h->type == CMD_T_UPDATE_APPLY) ? 12u : 4u;
    if (s->cmd->trial == NULL) {
        return refuse(s, MCP_E_UNSUPPORTED, h->type); /* no handle (cmd_fs_set_trial never called) */
    }
    if (h->len != want) {
        return bad_frame(s, h);
    }
    if (claim_req(fs) != 0) {
        return refuse(s, MCP_E_BUSY, 0u);
    }
    memcpy(fs->req.sha, pl, want);
    return queue_req(s, h, pl, 0, JOB_OTHER, XK_NONE);
}

/* The network thread asks before it touches the Trial: while trial_apply (or the page's keep or go-back) holds the trial lock over file work, it must not wait there. */
static int trial_busy_now(CmdFs *fs)
{
    int b;
    plat_lock();
    b = fs->upd_applying;
    plat_unlock();
    return b;
}
#endif

/* DELETE, MKDIR (one path) and RENAME (two). */
static int dispatch_change(Session *s, const ProtoHeader *h, const uint8_t *pl)
{
    CmdFs *fs = s->cmd->fs;
    size_t pos = 16u;
    unsigned err;
    uint32_t det = 0u;
    if (h->len < 18u) {
        return bad_frame(s, h);
    }
    if (claim_req(fs) != 0) {
        return refuse(s, MCP_E_BUSY, 0u);
    }
    if (rd_str(pl, h->len, &pos, fs->req.a) != 0 ||
        (h->type == CMD_T_FS_RENAME && rd_str(pl, h->len, &pos, fs->req.b) != 0) || pos != h->len) {
        drop_req(fs);
        return bad_frame(s, h);
    }
    if (h->type == CMD_T_FS_RENAME) {
        err = rename_refusal(fs, fs->req.a, fs->req.b, &det);
    } else {
        err = state_refusal(fs, (h->type == CMD_T_FS_MKDIR) ? PK_MKDIR : PK_DELETE, fs->req.a, &det);
    }
    if (err != 0u) {
        drop_req(fs);
        return refuse(s, err, det);
    }
    return queue_req(s, h, pl, 1, JOB_OTHER, XK_NONE);
}

static int dispatch_write_end(Session *s, const ProtoHeader *h)
{
    CmdFs *fs = s->cmd->fs;
    FsXfer *x = &fs->x;
    int open;
    int short_up = 0;
    int queued = 0;
    int rc;
    if (h->len != 0u) {
        return bad_frame(s, h);
    }
    plat_lock();
    open = (x->state == XS_OPEN && x->kind == XK_WRITE && x->owner == s->serial && !x->drop && !x->end_req);
    if (open && x->fail == 0u && x->recv != x->size) {
        short_up = 1;
        x->drop = 1; /* the part file and the slot keep what was written; the Mac may resume */
    } else if (open) {
        x->end_req = 1; /* before the job is queued: the worker may run the moment it is (B2) */
    }
    plat_unlock();
    if (!open) {
        return refuse(s, MCP_E_NOT_FOUND, 1u); /* no write is open on this connection */
    }
    if (short_up) {
        (void)session_err(s, MCP_E_BAD_FRAME, 2u); /* FS_WRITE_END before all the declared bytes arrived */
        return 1;
    }
    rc = queue_plain(s, h, JOB_WRITE, &queued);
    if (!queued) {
        plat_lock();
        x->end_req = 0;
        plat_unlock();
    }
    return rc;
}

static int dispatch_abort(Session *s, const ProtoHeader *h)
{
    CmdFs *fs = s->cmd->fs;
    int mine;
    int queued = 0;
    int rc;
    if (h->len != 0u) {
        return bad_frame(s, h);
    }
    plat_lock();
    mine = (fs->x.state != XS_IDLE && fs->x.owner == s->serial);
    if (mine) {
        fs->x.abort = 1;
    }
    plat_unlock();
    if (!mine) {
        return (session_ok(s, NULL, 0u) != 0) ? 1 : 0; /* nothing of this connection's is in flight */
    }
    rc = queue_plain(s, h, JOB_OTHER, &queued);
    if (!queued) {
        plat_lock();
        if (fs->x.owner == s->serial) {
            fs->x.abort = 0;
        }
        plat_unlock();
    }
    return rc;
}

int cmd_fs_dispatch(Session *s, const ProtoHeader *h, const uint8_t *payload)
{
    CmdFs *fs;
    if (s == NULL || h == NULL || s->cmd == NULL || (payload == NULL && h->len > 0u)) {
        return 1;
    }
    fs = s->cmd->fs;
    if (fs == NULL || !role_ok((uint8_t)h->type, s->role)) {
        return refuse(s, MCP_E_UNSUPPORTED, h->type);
    }
    if (transfer_busy(fs, s->serial, (uint8_t)h->type) ||
        (cmd_title_busy(s->cmd) && (h->type == CMD_T_FS_WRITE_BEGIN || h->type == CMD_T_SELF_UPDATE || h->type == CMD_T_FS_READ ||
                                    h->type == CMD_T_FS_HASH))) {
        return refuse(s, MCP_E_BUSY, 0u); /* M7-1: one bulk transfer at a time, an install included */
    }
    switch (h->type) {
    case CMD_T_GRANT_LIST:
        return dispatch_grant_list(s, h);
    case CMD_T_GRANT_ADD:
        return dispatch_grant_add(s, h, payload);
    case CMD_T_GRANT_REVOKE:
        return dispatch_grant_revoke(s, h, payload);
    case CMD_T_FS_LIST:
    case CMD_T_FS_STAT:
    case CMD_T_FS_READ:
    case CMD_T_FS_HASH:
        return dispatch_read_side(s, h, payload);
    case CMD_T_FS_WRITE_BEGIN:
        return dispatch_write_begin(s, h, payload);
    case CMD_T_SELF_UPDATE:
        return dispatch_self_update(s, h, payload);
#ifdef MCP_AUTO_UPDATE
    case CMD_T_UPDATE_APPLY:
    case CMD_T_UPDATE_COMMIT:
        return dispatch_update(s, h, payload);
#endif
    case CMD_T_FS_WRITE_END:
        return dispatch_write_end(s, h);
    case CMD_T_FS_DELETE:
    case CMD_T_FS_MKDIR:
    case CMD_T_FS_RENAME:
        return dispatch_change(s, h, payload);
    case CMD_T_FS_FREE: {
        int queued = 0;
        if (h->len != 0u) {
            return bad_frame(s, h);
        }
        return queue_plain(s, h, JOB_OTHER, &queued);
    }
    case CMD_T_ABORT:
        return dispatch_abort(s, h);
    default:
        return refuse(s, MCP_E_UNSUPPORTED, h->type);
    }
}

/* ---- the network side: the data -------------------------------------------------------------------------------------- */

long cmd_fs_data(CmdCtx *c, uint32_t serial, const uint8_t *p, size_t n)
{
    CmdFs *fs;
    FsXfer *x;
    size_t room;
    size_t m;
    uint8_t *dst;
    if (c != NULL && serial != 0u && cmd_title_owns_write(c, serial)) {
        return cmd_title_data(c, serial, p, n); /* M7-1: an install's DATA */
    }
    if (c == NULL || c->fs == NULL || (p == NULL && n > 0u) || serial == 0u) {
        return CMD_FS_E_NONE;
    }
    fs = c->fs;
    x = &fs->x;
    plat_lock();
    if (x->state != XS_OPEN || x->kind != XK_WRITE || x->owner != serial || x->drop || x->abort || x->end_req) {
        plat_unlock();
        return CMD_FS_E_NONE;
    }
    if (x->fail != 0u) {
        plat_unlock();
        return CMD_FS_E_FAILED;
    }
    if (n > x->size - x->recv) {
        x->drop = 1; /* more than declared: the transfer ends, the Mac's connection is closed by the glue */
        plat_unlock();
        return CMD_FS_E_OVER;
    }
    room = fsb_prod_room(&x->blk);
    m = (n < room) ? n : room;
    dst = fsb_prod_ptr(&x->blk);
    plat_unlock();
    if (m == 0u) {
        return 0;
    }
    memcpy(dst, p, m); /* the half being filled belongs to this thread alone */
    plat_lock();
    fsb_prod_add(&x->blk, m);
    x->recv += m;
    if (x->recv == x->size) {
        fsb_prod_end(&x->blk);
    }
    plat_unlock();
    return (long)m;
}

unsigned cmd_fs_fail_code(const CmdCtx *c)
{
    unsigned code;
    if (c == NULL || c->fs == NULL) {
        return 0u;
    }
    plat_lock();
    code = c->fs->x.fail;
    plat_unlock();
    return code;
}

void cmd_fs_net_fail(CmdCtx *c, uint32_t serial, unsigned *code, uint32_t *detail)
{
    unsigned cd = 0u;
    uint32_t dt = 0u;
    if (c != NULL && serial != 0u && cmd_title_owns_write(c, serial)) {
        cmd_title_net_fail(c, serial, code, detail);
        return;
    }
    if (c != NULL && c->fs != NULL && serial != 0u) {
        FsXfer *x = &c->fs->x;
        plat_lock();
        cd = x->fail;
        dt = x->fail_detail;
        if (x->state != XS_IDLE && x->owner == serial && x->fail != 0u) {
            x->drop = 1; /* the pump runs drop_write (part file and slot kept) or close_read */
        }
        plat_unlock();
    }
    if (code != NULL) {
        *code = cd;
    }
    if (detail != NULL) {
        *detail = dt;
    }
}

int cmd_fs_owns(const CmdCtx *c, uint32_t serial)
{
    int r = 0;
    if (c != NULL && c->fs != NULL && serial != 0u) {
        plat_lock();
        r = (c->fs->x.state != XS_IDLE && c->fs->x.owner == serial);
        plat_unlock();
    }
    return r;
}

int cmd_fs_owns_read(const CmdCtx *c, uint32_t serial)
{
    int r = 0;
    if (c != NULL && c->fs != NULL && serial != 0u) {
        plat_lock();
        r = (c->fs->x.state != XS_IDLE && c->fs->x.kind != XK_WRITE && c->fs->x.owner == serial);
        plat_unlock();
    }
    return r;
}

int cmd_fs_owns_write(const CmdCtx *c, uint32_t serial)
{
    int r = 0;
    if (cmd_title_owns_write(c, serial)) {
        return 1; /* M7-1 */
    }
    if (c != NULL && c->fs != NULL && serial != 0u) {
        plat_lock();
        r = (c->fs->x.state != XS_IDLE && c->fs->x.kind == XK_WRITE && c->fs->x.owner == serial);
        plat_unlock();
    }
    return r;
}

int cmd_fs_pull(CmdCtx *c, uint32_t serial, uint8_t *out, size_t cap, size_t *n, uint64_t *total, uint8_t sha[32])
{
    CmdFs *fs;
    FsXfer *x;
    const uint8_t *src = NULL;
    size_t m;
    if (c == NULL || c->fs == NULL || out == NULL || n == NULL || total == NULL || sha == NULL || serial == 0u) {
        return PULL_NONE;
    }
    fs = c->fs;
    x = &fs->x;
    *n = 0u;
    plat_lock();
    if (x->state != XS_OPEN || x->kind != XK_READ || x->owner != serial || x->drop || x->abort || x->end_req) {
        plat_unlock();
        return PULL_NONE;
    }
    if (x->fail != 0u) {
        plat_unlock();
        return PULL_FAIL;
    }
    m = fsb_cons_peek(&x->blk, &src);
    if (m > 0u) {
        if (m > cap) {
            m = cap;
        }
        plat_unlock();
        memcpy(out, src, m); /* a READY half belongs to this thread alone */
        plat_lock();
        fsb_cons_advance(&x->blk, m);
        x->served += m;
        plat_unlock();
        *n = m;
        return PULL_DATA;
    }
    if (x->read_done && fsb_finished(&x->blk)) {
        x->end_req = 1; /* the END goes out now; the worker closes the file */
        *total = x->size;
        memcpy(sha, x->sha, 32u);
        plat_unlock();
        return PULL_END;
    }
    plat_unlock();
    return PULL_WAIT;
}

/* ---- the network side: a connection ended ----------------------------------------------------------------------------- */

void cmd_fs_session_gone(CmdCtx *c, uint32_t serial)
{
    CmdFs *fs;
    unsigned i;
    int has_pend = 0;
    if (c == NULL || c->fs == NULL || serial == 0u) {
        return;
    }
    fs = c->fs;
    plat_lock();
    if (fs->res_busy && fs->res_owner == serial) {
        fs->res_busy = 0;
    }
    if (fs->req_state != 0 && fs->req.owner == serial) {
        for (i = 0; i < CMD_PEND_MAX; i++) {
            if (c->pend[i].state != PEND_FREE && c->pend[i].order == fs->req.order) {
                has_pend = 1;
            }
        }
        if (!has_pend) { /* the entry was removed before the worker took it */
            fs->req_state = 0;
            if (fs->x.state == XS_STAGED && fs->x.order == fs->req.order) {
                fs->x.state = XS_IDLE;
            }
        }
    }
    if (fs->x.state != XS_IDLE && fs->x.owner == serial) {
        fs->x.drop = 1;
    }
    plat_unlock();
}

/* ---- the reply buffer ------------------------------------------------------------------------------------------------- */

const uint8_t *cmd_fs_res(CmdCtx *c)
{
    return (c != NULL && c->fs != NULL) ? c->fs->res : NULL;
}

void cmd_fs_res_free(CmdCtx *c)
{
    if (c != NULL && c->fs != NULL) {
        plat_lock();
        c->fs->res_busy = 0;
        plat_unlock();
    }
}

static int res_acquire(CmdFs *fs, uint32_t owner)
{
    int ok = 0;
    plat_lock();
    if (!fs->res_busy) {
        fs->res_busy = 1;
        fs->res_owner = owner;
        ok = 1;
    }
    plat_unlock();
    return ok ? 0 : -1;
}

void cmd_fs_req_free(CmdCtx *c, const CmdPend *p)
{
    CmdFs *fs;
    if (c == NULL || c->fs == NULL || p == NULL) {
        return;
    }
    fs = c->fs;
    plat_lock();
    if (p->big_len > 0u && p->owner == 0u) {
        fs->res_busy = 0; /* nobody is left to send it */
    }
    if (p->order != 0u) {
        if (fs->req_state != 0 && fs->req.order == p->order) {
            fs->req_state = 0;
        }
        if (fs->x.state == XS_STAGED && fs->x.order == p->order) {
            fs->x.state = XS_IDLE;
        }
    }
    plat_unlock();
}

/* ---- the journal lines of a file command ------------------------------------------------------------------------------ */

void cmd_fs_line(const CmdCtx *c, const CmdPend *p, JournalLine *l)
{
    const CmdFs *fs;
    const char *target = NULL;
    int su = 0;
    if (c == NULL || c->fs == NULL || p == NULL || l == NULL || !cmd_fs_is_type(p->type)) {
        return;
    }
    fs = c->fs;
    if (fs->req_state != 0 && fs->req.order == p->order && p->order != 0u) {
        if (p->type == CMD_T_GRANT_REVOKE && fs->req.a[0] == '\0') {
            target = NULL; /* revoke all: no name */
        } else {
            target = fs->req.a;
        }
        if (p->type == CMD_T_FS_WRITE_BEGIN && l->step == JSTEP_BEGIN) {
            l->has_file = 1;
            l->size = (uint32_t)fs->req.size;
            memcpy(l->sha, fs->req.sha, 32u);
        }
        su = fs->req.selfup;
    } else if (p->type == CMD_T_FS_WRITE_BEGIN && fs->x.path[0] != '\0') {
        target = fs->x.path;
        su = fs->x.selfup;
    }
    if (su) {
        copy_str(l->command, sizeof l->command, "SELF_UPDATE");
    }
    if (target != NULL && target[0] != '\0') {
        copy_str(l->target, sizeof l->target, target);
    }
}

/* ---- the worker: writing ---------------------------------------------------------------------------------------------- */

static void x_idle(CmdCtx *c)
{
    plat_lock();
    c->fs->x.state = XS_IDLE;
    bulk_clear_locked(c);
    plat_unlock();
    arena_put(c->fs);
}

/* The connection ended (or its OK never arrived, or a write failed): the part file is flushed and closed at its written
 * length, kept, and the hash state and N go into the slot (PROTOCOL 6.2). */
static void drop_write(CmdCtx *c, int cancel_line)
{
    CmdFs *fs = c->fs;
    FsXfer *x = &fs->x;
    int ok = 1;
    if (x->open) {
        ok = (plat_fs_close(x->f) == PLAT_OK);
        x->open = 0;
    }
    fs->slot.valid = 0;
    if (x->selfup) {
        (void)plat_fs_delete(x->part); /* M6d: a staged update whose connection ends is deleted (PROTOCOL 6.2), never resumed */
    } else if (ok && x->done_valid) {
        fs->slot.valid = 1;
        copy_str(fs->slot.path, sizeof fs->slot.path, x->path);
        fs->slot.size = x->size;
        memcpy(fs->slot.sha, x->sha, 32u);
        fs->slot.n = x->done;
        fs->slot.hash = x->hash;
    }
    if (cancel_line) {
        CmdPend t;
        temp_pend(x, &t);
        (void)cmd_journal_step(c, &t, JSTEP_CANCEL);
    }
    fs->lc_valid = 0;
    x_idle(c);
}

static void close_read(CmdCtx *c)
{
    FsXfer *x = &c->fs->x;
    if (x->open) {
        (void)plat_fs_close(x->f);
        x->open = 0;
    }
    x_idle(c);
}

/* ABORT: stop, delete the part file, forget the slot, `cancel`. */
static void abort_write(CmdCtx *c)
{
    CmdFs *fs = c->fs;
    FsXfer *x = &fs->x;
    CmdPend t;
    if (x->open) {
        (void)plat_fs_close(x->f);
        x->open = 0;
    }
    (void)plat_fs_delete(x->part);
    fs->slot.valid = 0;
    temp_pend(x, &t);
    (void)cmd_journal_step(c, &t, JSTEP_CANCEL);
    fs->lc_valid = 0;
    x_idle(c);
}

/* B4: the never-write list and allow_write are checked again at the time of each write (PLAN 6.3a). 0 = still allowed. */
static unsigned write_still_allowed(CmdFs *fs, const FsXfer *x, uint32_t *det)
{
    return x->selfup ? 0u : state_refusal(fs, PK_WRITE, x->path, det); /* M6d: the staged file is the fork's own */
}

/* Write the next READY block (a whole half, or the file's last shorter one). 1 = wrote, 0 = none ready, -1 = the card failed
 * (x.fail is set). The hash is fed only after the write returned success. */
static int write_one(CmdCtx *c)
{
    CmdFs *fs = c->fs;
    FsXfer *x = &fs->x;
    const uint8_t *src = NULL;
    size_t n;
    int rc;
    int flush_failed = 0;
    int flush_rc = PLAT_OK;
    plat_lock();
    n = fsb_cons_peek(&x->blk, &src);
    plat_unlock();
    if (n == 0u) {
        return 0;
    }
    {
        uint32_t pdet = 0u;
        unsigned pcode = write_still_allowed(fs, x, &pdet);
        if (pcode != 0u) { /* a revoke or allow_write off: no further byte goes to the card (B4) */
            plat_lock();
            x->fail = pcode;
            x->fail_detail = pdet;
            plat_unlock();
            return -1;
        }
    }
    rc = plat_fs_write(x->f, x->done, src, n);
    if (rc != PLAT_OK) {
        plat_lock();
        x->fail = fail_code_of(rc);
        x->fail_detail = (uint32_t)(-rc);
        plat_unlock();
        return -1;
    }
    (void)sha256_update(&x->hash, src, n);
    x->done += n;
    if (x->done - x->flushed >= FS_FLUSH_EVERY) {
        flush_rc = plat_fs_flush(x->f);
        if (flush_rc == PLAT_OK) {
            x->flushed = x->done;
        } else {
            flush_failed = 1;
        }
    }
    plat_lock();
    fsb_cons_advance(&x->blk, n);
    if (flush_failed) {
        x->fail = fail_code_of(flush_rc);
        x->fail_detail = (uint32_t)(-flush_rc);
    }
    plat_unlock();
    return flush_failed ? -1 : 1;
}

int cmd_fs_pump(CmdCtx *c)
{
    CmdFs *fs;
    FsXfer *x;
    int state;
    int kind;
    int drop;
    int abort_;
    int failed;
    int end_req;
    int read_done;
    size_t room;
    uint8_t *dst;
    uint64_t left;
    size_t want;
    size_t got = 0;
    int rc;
    if (c == NULL || c->fs == NULL) {
        return 0;
    }
    fs = c->fs;
    x = &fs->x;
    plat_lock();
    state = x->state;
    kind = x->kind;
    drop = x->drop;
    abort_ = x->abort;
    failed = (x->fail != 0u);
    end_req = x->end_req;
    read_done = x->read_done;
    plat_unlock();
    if (state != XS_OPEN) {
        return 0;
    }
    if (kind == XK_WRITE) {
        if (drop) {
            drop_write(c, 1);
            return 1;
        }
        if (abort_ || failed || end_req) {
            return 0; /* ABORT / FS_WRITE_END run as commands; a failed write waits for the connection to end */
        }
        return write_one(c) != 0 ? 1 : 0;
    }
    if (kind == XK_READ) {
        if (drop) {
            close_read(c);
            return 1;
        }
        if (abort_ || failed) {
            return 0;
        }
        if (read_done && end_req) { /* the END went out */
            close_read(c);
            return 1;
        }
        if (read_done) {
            return 0;
        }
        plat_lock();
        room = fsb_prod_room(&x->blk);
        dst = fsb_prod_ptr(&x->blk);
        plat_unlock();
        if (room == 0u) {
            return 0;
        }
        left = x->size - x->done;
        want = (left < room) ? (size_t)left : room;
        rc = plat_fs_read(x->f, x->off + x->done, dst, want, &got);
        if (rc != PLAT_OK || got == 0u) {
            plat_lock();
            x->fail = MCP_E_IO;
            x->fail_detail = (rc != PLAT_OK) ? (uint32_t)(-rc) : 0u;
            plat_unlock();
            return 1;
        }
        (void)sha256_update(&x->hash, dst, got);
        x->done += got;
        plat_lock();
        if (x->done >= x->size) {
            hash_digest(&x->hash, x->sha);
            x->read_done = 1;
            fsb_prod_add(&x->blk, got);
            fsb_prod_end(&x->blk);
        } else {
            fsb_prod_add(&x->blk, got);
        }
        plat_unlock();
        return 1;
    }
    return 0;
}

/* ---- the worker: FS_WRITE_BEGIN --------------------------------------------------------------------------------------- */

/* Only the current journal file is read, so after a rollover this finds no line and the resume restarts from 0: conservative
 * and correct (N7).
 * The newest `begin` line of another FS_WRITE_BEGIN for this path: does it name this size and hash? 0 = no such line (or the
 * journal cannot be read), 1 = it matches, -1 = it names another size or hash. */
static int journal_begin_matches(CmdCtx *c, const CmdPend *p, const char *path, uint64_t size, const uint8_t sha[32])
{
    CmdFs *fs = c->fs;
    int found = 0;
    int rc;
    if (c->journal == NULL || journal_reader_open(&fs->jr) != JOURNAL_OK) {
        return 0;
    }
    for (;;) {
        rc = journal_reader_next(&fs->jr, &fs->jl);
        if (rc <= 0) {
            break;
        }
        if (rc != 1) {
            continue;
        }
        if (fs->jl.step == JSTEP_BEGIN && fs->jl.has_file && strcmp(fs->jl.command, "FS_WRITE_BEGIN") == 0 &&
            path_eq(fs->jl.target, path) && memcmp(fs->jl.op_id, p->op_id, 16u) != 0) {
            found = (fs->jl.size == (uint32_t)size && memcmp(fs->jl.sha, sha, 32u) == 0) ? 1 : -1;
        }
    }
    journal_reader_close(&fs->jr);
    return found;
}

static void x_prepare(CmdFs *fs, const CmdPend *p, const FsReq *r, uint64_t n0)
{
    FsXfer *x = &fs->x;
    memcpy(x->op_id, p->op_id, 16u);
    copy_str(x->path, sizeof x->path, r->a);
    memcpy(x->part, r->a, strlen(r->a));
    memcpy(x->part + strlen(r->a), FSSEQ_PART_SUFFIX, sizeof FSSEQ_PART_SUFFIX);
    x->size = r->size;
    x->selfup = r->selfup;
    x->build = r->build;
    memcpy(x->sha, r->sha, 32u);
    x->off = 0u;
    x->done = n0;
    x->done_valid = 0;
    x->recv = n0;
    x->served = 0u;
    x->flushed = n0;
    x->end_req = 0;
    x->read_done = 0;
    x->abort = 0;
    x->fail = 0u;
    x->fail_detail = 0u;
}

/* The part file is open and the hash holds the first n0 bytes: make the transfer ready and leave the OK in the entry. */
static void begin_ready(CmdCtx *c, CmdPend *p)
{
    CmdFs *fs = c->fs;
    FsXfer *x = &fs->x;
    uint8_t reply[40];
    (void)fsb_init(&x->blk, fs->arena, fs->arena_cap);
    x->done_valid = 1;
    if (x->recv == x->size) {
        fsb_prod_end(&x->blk);
    }
    wr_u64(reply, x->done);
    hash_digest(&x->hash, reply + 8);
    plat_lock();
    x->state = XS_OPENING;
    plat_unlock();
    p->post = 1u;
    cmd_pend_ok(p, reply, sizeof reply);
}

static int exec_write_begin_in(CmdCtx *c, CmdPend *p)
{
    CmdFs *fs = c->fs;
    FsReq *r = req_of(fs, p);
    FsXfer *x = &fs->x;
    PlatStat st;
    PlatStat ps;
    uint64_t freeb = 0, totb = 0;
    uint64_t n0 = 0;
    uint64_t need;
    unsigned code;
    uint32_t det = 0u;
    int mode = 0; /* 0 fresh, 1 slot, 2 card */
    int resume;
    int slot_hit = 0;
    int rc;
    char part[PLAT_PATH_MAX + 1u];
    if (r == NULL || arena_hold(c) != 0) {
        cmd_pend_err(p, (r == NULL) ? MCP_E_IO : MCP_E_LOW_MEMORY, 0u);
        return 0;
    }
    code = r->selfup ? 0u : state_refusal(fs, PK_WRITE, r->a, &det); /* M6d: the staged file is the fork's own: no allow_write, no list */
#ifdef MCP_AUTO_UPDATE
    if (code == 0u && r->selfup && c->trial != NULL && trial_is_open(c->trial)) { /* AU2a: before the old stage is cleared */
        code = MCP_E_TRIAL;
        det = MCP_TRIAL_D_TRIAL_OPEN;
    }
#endif
    if (code != 0u) {
        cmd_pend_err(p, code, det);
        return 0;
    }
    memcpy(part, r->a, strlen(r->a));
    memcpy(part + strlen(r->a), FSSEQ_PART_SUFFIX, sizeof FSSEQ_PART_SUFFIX);
    rc = plat_fs_stat(r->a, &st);
    if (rc == PLAT_OK && st.is_dir) {
        cmd_pend_err(p, MCP_E_EXISTS, 1u); /* a folder is in the way */
        return 0;
    }
    if (rc != PLAT_OK && rc != PLAT_E_NOENT) {
        plat_err(p, rc);
        return 0;
    }
    resume = (r->flags & FS_FLAG_RESUME) != 0u && !r->selfup; /* a staged update is never resumed */
    if (r->selfup) { /* a new staging replaces the old one: nothing is offered from here until the new file passed */
        plat_lock();
        fs->upd_ready = 0;
        plat_unlock();
        rc = plat_fs_delete(r->a);
        if (rc != PLAT_OK && rc != PLAT_E_NOENT) {
            plat_err(p, rc);
            return 0;
        }
    }
    rc = plat_fs_stat(part, &ps);
    if (rc != PLAT_OK && rc != PLAT_E_NOENT) {
        plat_err(p, rc);
        return 0;
    }
    if (resume && rc == PLAT_OK && !ps.is_dir && ps.size > r->size) {
        rc = plat_fs_delete(part); /* longer than the declared size: stale or damaged, start at 0 (S1) */
        if (rc != PLAT_OK && rc != PLAT_E_NOENT) {
            plat_err(p, rc);
            return 0;
        }
        fs->slot.valid = 0;
    } else if (resume && rc == PLAT_OK && !ps.is_dir) {
        slot_hit = fs->slot.valid && path_eq(fs->slot.path, r->a) && fs->slot.size == r->size &&
                   memcmp(fs->slot.sha, r->sha, 32u) == 0 && ps.size >= fs->slot.n && fs->slot.n <= r->size;
        if (slot_hit) {
            mode = 1;
            n0 = fs->slot.n;
        } else if (journal_begin_matches(c, p, r->a, r->size, r->sha) == 1) {
            if (ps.size >= 2u * MIB) {
                n0 = (ps.size / MIB) * MIB - MIB;
                mode = 2;
            }
        } else {
            rc = plat_fs_delete(part); /* no begin line, or another size or hash: not ours to resume */
            if (rc != PLAT_OK && rc != PLAT_E_NOENT) {
                plat_err(p, rc);
                return 0;
            }
        }
    } else if (!resume && rc == PLAT_OK) {
        rc = plat_fs_delete(part); /* without the resume flag an old part file goes first */
        if (rc != PLAT_OK) {
            plat_err(p, rc);
            return 0;
        }
    }
    if (mode == 0 && resume && !slot_hit) {
        fs->slot.valid = 0;
    }
    rc = plat_fs_free_space(&freeb, &totb);
    if (rc != PLAT_OK) {
        plat_err(p, rc);
        return 0;
    }
    need = (r->size - n0) + FS_SPACE_MARGIN;
    if (freeb < need) {
        cmd_pend_err(p, MCP_E_NO_SPACE, (uint32_t)(need >> 20));
        return 0;
    }
    rc = plat_fs_open(part, PLAT_O_RDWR | PLAT_O_CREATE, &x->f);
    if (rc == PLAT_OK) {
        rc = plat_fs_set_size(x->f, n0); /* cuts whatever lies past the trusted bytes (and empties a fresh file) */
        if (rc != PLAT_OK) {
            (void)plat_fs_close(x->f);
        }
    }
    if (rc != PLAT_OK) {
        plat_err(p, rc);
        return 0;
    }
    x->open = 1;
    x_prepare(fs, p, r, n0);
    fs->lc_valid = 0;
    if (mode == 1) {
        x->hash = fs->slot.hash;
        fs->slot.valid = 0;
        begin_ready(c, p);
        return 0;
    }
    fs->slot.valid = 0;
    sha256_init(&x->hash);
    if (mode == 0) {
        begin_ready(c, p);
        return 0;
    }
    /* mode 2: hash the first n0 bytes of the part file, with PROGRESS on the way (a job) */
    fs->hj.f = x->f;
    fs->hj.open = 0; /* the handle belongs to the transfer */
    fs->hj.off = 0u;
    fs->hj.end = n0;
    sha256_init(&fs->hj.ctx);
    plat_lock();
    memset(&c->job, 0, sizeof c->job);
    c->job.active = 1;
    c->job.kind = JOB_HASH;
    c->job.slot = (uint8_t)(p - c->pend);
    c->job.start_ms = plat_now_ms();
    c->job.call_start_ms = c->job.start_ms;
    c->job.total = n0;
    bulk_set_locked(c);
    plat_unlock();
    return 1;
}

/* ---- M6d: the staged update (PLAN 6.4) ------------------------------------------------------------------------------- */

/* Reads `path` back from the SD, whole, and checks it as PLAN 6.4 says. 0 = it passes. Details (BAD_MODULE's detail byte): 2 missing,
 * 3 not the declared size or no module's size (the loader's floor, SIZE_CAP), 4 a read failed, 5 magic is not NCCH, 6 size is not
 * contentSize x 0x200 (cut or padded), 7 exheader title is not "rosalina", 8 the SHA-256 of what the card returned is not the declared
 * one. Uses fs->small. */
static unsigned upd_verify(CmdFs *fs, const char *path, uint64_t size, const uint8_t sha[32])
{
    PlatStat st;
    PlatFile f;
    Sha256Ctx h;
    uint8_t d[32];
    uint64_t off = 0u;
    size_t got = 0u;
    size_t n;
    unsigned bad = 0u;
    if (plat_fs_stat(path, &st) != PLAT_OK || st.is_dir) {
        return 2u;
    }
    if (st.size != size || size <= UPD_TINY || size > MCP_SIZE_CAP) {
        return 3u;
    }
    if (plat_fs_open(path, PLAT_O_READ, &f) != PLAT_OK) {
        return 4u;
    }
    sha256_init(&h);
    while (off < size && bad == 0u) {
        n = (size - off < sizeof fs->small) ? (size_t)(size - off) : sizeof fs->small;
        if (plat_fs_read(f, off, fs->small, n, &got) != PLAT_OK || got != n) {
            bad = 4u;
            break;
        }
        if (off == 0u) { /* size > 0xC00: the whole header is in this block */
            bad = (memcmp(fs->small + 0x100, "NCCH", 4u) != 0) ? 5u
                  : ((uint64_t)rd_u32(fs->small + 0x104) * UPD_MEDIA != size) ? 6u
                  : (memcmp(fs->small + 0x200, "rosalina", 8u) != 0) ? 7u : 0u;
        }
        (void)sha256_update(&h, fs->small, n);
        off += n;
    }
    (void)plat_fs_close(f);
    if (bad == 0u) {
        (void)sha256_final(&h, d);
        bad = (memcmp(d, sha, 32u) != 0) ? 8u : 0u;
    }
    return bad;
}

/* An error here gives the arena back at once; a success keeps it until the transfer goes idle (x_idle). */
static int exec_write_begin(CmdCtx *c, CmdPend *p)
{
    int rc = exec_write_begin_in(c, p);
    if (rc == 0 && p->code != 0u) {
        arena_put(c->fs);
        bulk_flag(c, 0);
    }
    return rc;
}

static int exec_write_end(CmdCtx *c, CmdPend *p)
{
    CmdFs *fs = c->fs;
    FsXfer *x = &fs->x;
    FsSeqOp op;
    uint8_t digest[32];
    unsigned bad;
    CmdPend t;
    int ok;
    int failed_ok;
    int rc;
    int w;
    plat_lock();
    ok = (x->state == XS_OPEN && x->kind == XK_WRITE && x->owner == p->owner && p->owner != 0u && !x->drop && !x->abort &&
          x->end_req && x->recv == x->size);
    failed_ok = (x->fail != 0u && x->state == XS_OPEN && x->kind == XK_WRITE && x->owner == p->owner && p->owner != 0u &&
                 !x->drop && !x->abort && x->end_req);
    plat_unlock();
    if (!ok && !failed_ok) {
        cmd_pend_err(p, MCP_E_NOT_FOUND, 1u);
        return 0;
    }
    if (x->fail == 0u) {
        uint32_t pdet = 0u;
        unsigned pcode = write_still_allowed(fs, x, &pdet);
        if (pcode != 0u) {
            plat_lock();
            x->fail = pcode;
            x->fail_detail = pdet;
            plat_unlock();
        }
    }
    if (x->fail != 0u) { /* refused by the policy, or the card failed earlier: the part file and the slot are kept */
        cmd_pend_err(p, x->fail, x->fail_detail);
        drop_write(c, 1);
        return 0;
    }
    do { /* every byte is in the halves (recv == size): write what is left, whole blocks and the last shorter one */
        w = write_one(c);
    } while (w > 0);
    if (w < 0) {
        cmd_pend_err(p, x->fail, x->fail_detail);
        drop_write(c, 1);
        return 0;
    }
    if (x->done != x->size) {
        cmd_pend_err(p, MCP_E_IO, 2u);
        drop_write(c, 1);
        return 0;
    }
    rc = plat_fs_close(x->f);
    x->open = 0;
    if (rc != PLAT_OK) {
        cmd_pend_err(p, MCP_E_IO, (uint32_t)(-rc));
        drop_write(c, 1);
        return 0;
    }
    hash_digest(&x->hash, digest);
    /* M6d: a staged update is also read back from the SD (closed, under its part name: the rename adds no byte) before it is offered */
    bad = (memcmp(digest, x->sha, 32u) != 0) ? 1u : (x->selfup ? upd_verify(fs, x->part, x->size, x->sha) : 0u);
    if (bad != 0u) {
        unsigned ecode = x->selfup ? MCP_E_BAD_MODULE : MCP_E_HASH_MISMATCH;
        (void)plat_fs_delete(x->part);
        fs->slot.valid = 0;
        temp_pend(x, &t);
        cmd_journal_done(c, &t, ecode);
        cmd_pend_err(p, ecode, x->selfup ? bad : 0u);
        fs->lc_valid = 0;
        x_idle(c);
        return 0;
    }
    memset(&op, 0, sizeof op);
    memcpy(op.op_id, x->op_id, 16u);
    op.command = x->selfup ? "SELF_UPDATE" : "FS_WRITE_BEGIN";
    op.secs = plat_clock_secs2000();
    if (c->journal != NULL) {
        rc = fsseq_file_replace(c->journal, &op, x->path, (uint32_t)x->size, x->sha);
    }
#ifdef MCP_HOST_TEST
    else { /* quick tests without a journal: the same two steps without the lines */
        rc = plat_fs_delete(x->path);
        if (rc == PLAT_OK || rc == PLAT_E_NOENT) {
            rc = (plat_fs_rename(x->part, x->path) == PLAT_OK) ? FSSEQ_OK : FSSEQ_E_IO;
        } else {
            rc = FSSEQ_E_IO;
        }
    }
#else
    else {
        rc = FSSEQ_E_JOURNAL;
    }
#endif
    fs->lc_valid = 0;
    if (rc == FSSEQ_OK || rc == FSSEQ_DONE_UNLOGGED) {
        static const uint8_t staged = 1u;
        fs->slot.valid = 0;
        if (x->selfup) { /* the file is in place under its staged name and passed the read-back: only now is it offered */
            plat_lock();
            fs->upd_ready = 1;
            fs->upd_build = x->build;
            fs->upd_size = x->size;
            memcpy(fs->upd_sha, x->sha, 32u);
            plat_unlock();
        }
        cmd_pend_ok(p, x->selfup ? &staged : NULL, x->selfup ? 1u : 0u);
        x_idle(c);
        return 0;
    }
    if (rc == FSSEQ_E_IO) { /* the sequence went to the recovery path inside the call: no closing line from here */
        fs->slot.valid = 0;
        cmd_pend_err(p, MCP_E_IO, (uint32_t)(-rc));
        x_idle(c);
        return 0;
    }
    /* nothing was changed (journal, inval, noent): the part file is whole and closed; a resume on the slot finishes it */
    if (x->selfup) {
        (void)plat_fs_delete(x->part); /* a staged update is never resumed */
    } else {
        fs->slot.valid = 1;
        copy_str(fs->slot.path, sizeof fs->slot.path, x->path);
        fs->slot.size = x->size;
        memcpy(fs->slot.sha, x->sha, 32u);
        fs->slot.n = x->done;
        fs->slot.hash = x->hash;
    }
    temp_pend(x, &t);
    (void)cmd_journal_step(c, &t, JSTEP_CANCEL);
    cmd_pend_err(p, (rc == FSSEQ_E_JOURNAL) ? MCP_E_JOURNAL : MCP_E_IO, (uint32_t)(-rc));
    x_idle(c);
    return 0;
}

/* ---- the worker: the other commands ----------------------------------------------------------------------------------- */

static void put_entry(uint8_t *o, size_t *at, const char *name, uint64_t size, int is_dir, uint64_t mtime)
{
    size_t n = strlen(name);
    wr_u16(o + *at, (uint16_t)n);
    memcpy(o + *at + 2u, name, n);
    *at += 2u + n;
    wr_u64(o + *at, size);
    o[*at + 8u] = is_dir ? 1u : 0u;
    wr_u64(o + *at + 9u, mtime);
    *at += 17u;
}

/* A name the listing shows: printable ASCII, not a part file, not the pairing key. */
static int entry_visible(const char *dir, const char *name)
{
    char path[PLAT_PATH_MAX + 1u];
    size_t dl = (dir[1] == '\0') ? 0u : strlen(dir);
    size_t nl = strlen(name);
    size_t i;
    PolicyVerdict v;
    if (nl == 0u || nl > PLAT_NAME_MAX || dl + 1u + nl > PLAT_PATH_MAX) {
        return 0;
    }
    for (i = 0; i < nl; i++) {
        if ((unsigned char)name[i] < 0x20u || (unsigned char)name[i] > 0x7Eu) {
            return 0;
        }
    }
    memcpy(path, dir, dl);
    path[dl] = '/';
    memcpy(path + dl + 1u, name, nl + 1u);
    v = policy_may_read(path);
    return v != POLICY_PART_FILE && v != POLICY_NOT_READABLE;
}

static int exec_list(CmdCtx *c, CmdPend *p)
{
    CmdFs *fs = c->fs;
    FsReq *r = req_of(fs, p);
    PlatDirEnt e;
    PlatStat st;
    uint32_t vis = 0u;
    uint32_t raw = 0u;
    size_t at = 0u;
    int more = 0;
    int rc;
    if (r == NULL) {
        cmd_pend_err(p, MCP_E_IO, 0u);
        return 0;
    }
    rc = plat_fs_stat(r->a, &st);
    if (rc != PLAT_OK || !st.is_dir) {
        if (rc == PLAT_OK) {
            cmd_pend_err(p, MCP_E_NOT_FOUND, 1u); /* a file, not a folder */
        } else {
            plat_err(p, rc);
        }
        return 0;
    }
    if (res_acquire(fs, p->owner) != 0) {
        cmd_pend_err(p, MCP_E_BUSY, 2u);
        return 0;
    }
    if (fs->lc_valid && path_eq(fs->lc_dir, r->a) && fs->lc_vis <= r->len) {
        vis = fs->lc_vis;
        raw = fs->lc_raw;
    }
    fs->lc_valid = 0;
    while (vis < r->len) { /* skip to the first entry of this page */
        rc = plat_fs_list(r->a, raw, &e);
        if (rc < 0) {
            plat_lock();
            fs->res_busy = 0;
            plat_unlock();
            plat_err(p, rc);
            return 0;
        }
        if (rc == 0) {
            break;
        }
        raw++;
        if (entry_visible(r->a, e.name)) {
            vis++;
        }
    }
    if (vis >= r->len) {
        for (;;) {
            rc = plat_fs_list(r->a, raw, &e);
            if (rc < 0) {
                plat_lock();
                fs->res_busy = 0;
                plat_unlock();
                plat_err(p, rc);
                return 0;
            }
            if (rc == 0) {
                break;
            }
            if (!entry_visible(r->a, e.name)) {
                raw++;
                continue;
            }
            if (at + 2u + strlen(e.name) + 17u + 1u > FS_RES_CAP) {
                more = 1;
                fs->lc_valid = 1;
                fs->lc_vis = vis;
                fs->lc_raw = raw;
                copy_str(fs->lc_dir, sizeof fs->lc_dir, r->a);
                break;
            }
            put_entry(fs->res, &at, e.name, e.is_dir ? 0u : e.size, e.is_dir, e.mtime);
            vis++;
            raw++;
        }
    }
    fs->res[at++] = (uint8_t)more;
    fs->res_len = (uint16_t)at;
    p->big_len = (uint16_t)at;
    p->code = 0u;
    return 0;
}

static int exec_stat(CmdCtx *c, CmdPend *p)
{
    CmdFs *fs = c->fs;
    FsReq *r = req_of(fs, p);
    PlatStat st;
    const char *name;
    size_t at = 0u;
    int rc;
    if (r == NULL) {
        cmd_pend_err(p, MCP_E_IO, 0u);
        return 0;
    }
    rc = plat_fs_stat(r->a, &st);
    if (rc != PLAT_OK) {
        plat_err(p, rc);
        return 0;
    }
    if (res_acquire(fs, p->owner) != 0) {
        cmd_pend_err(p, MCP_E_BUSY, 2u);
        return 0;
    }
    name = strrchr(r->a, '/');
    name = (name == NULL || name[1] == '\0') ? "" : name + 1;
    put_entry(fs->res, &at, name, st.is_dir ? 0u : st.size, st.is_dir, st.mtime);
    fs->res_len = (uint16_t)at;
    p->big_len = (uint16_t)at;
    p->code = 0u;
    return 0;
}

static int exec_read_in(CmdCtx *c, CmdPend *p)
{
    CmdFs *fs = c->fs;
    FsReq *r = req_of(fs, p);
    FsXfer *x = &fs->x;
    PlatStat st;
    uint64_t actual = 0u;
    uint8_t reply[4];
    int rc;
    if (r == NULL || arena_hold(c) != 0) {
        cmd_pend_err(p, (r == NULL) ? MCP_E_IO : MCP_E_LOW_MEMORY, 0u);
        return 0;
    }
    rc = plat_fs_stat(r->a, &st);
    if (rc != PLAT_OK) {
        plat_err(p, rc);
        return 0;
    }
    if (st.is_dir) {
        cmd_pend_err(p, MCP_E_IO, (uint32_t)(-PLAT_E_ISDIR));
        return 0;
    }
    if (r->size < st.size) {
        actual = st.size - r->size;
        if (actual > r->len) {
            actual = r->len;
        }
    }
    x->open = 0;
    if (actual > 0u) {
        rc = plat_fs_open(r->a, PLAT_O_READ, &x->f);
        if (rc != PLAT_OK) {
            plat_err(p, rc);
            return 0;
        }
        x->open = 1;
    }
    memcpy(x->op_id, p->op_id, 16u);
    copy_str(x->path, sizeof x->path, r->a);
    x->selfup = 0u;
    x->size = actual;
    x->off = r->size;
    x->done = 0u;
    x->done_valid = 0;
    x->recv = 0u;
    x->served = 0u;
    x->flushed = 0u;
    x->end_req = 0;
    x->abort = 0;
    x->fail = 0u;
    x->fail_detail = 0u;
    sha256_init(&x->hash);
    (void)fsb_init(&x->blk, fs->arena, fs->arena_cap);
    plat_lock();
    x->read_done = (actual == 0u);
    if (actual == 0u) {
        hash_digest(&x->hash, x->sha);
        fsb_prod_end(&x->blk);
    }
    x->state = XS_OPENING;
    plat_unlock();
    wr_u32(reply, (uint32_t)actual);
    p->post = 1u;
    cmd_pend_ok(p, reply, sizeof reply);
    return 0;
}

static int exec_read(CmdCtx *c, CmdPend *p)
{
    int rc = exec_read_in(c, p);
    if (rc == 0 && p->code != 0u) {
        arena_put(c->fs);
        bulk_flag(c, 0);
    }
    return rc;
}

static int exec_hash(CmdCtx *c, CmdPend *p)
{
    CmdFs *fs = c->fs;
    FsReq *r = req_of(fs, p);
    PlatStat st;
    int rc;
    if (r == NULL) {
        cmd_pend_err(p, MCP_E_IO, 0u);
        return 0;
    }
    rc = plat_fs_stat(r->a, &st);
    if (rc != PLAT_OK) {
        plat_err(p, rc);
        return 0;
    }
    if (st.is_dir) {
        cmd_pend_err(p, MCP_E_IO, (uint32_t)(-PLAT_E_ISDIR));
        return 0;
    }
    sha256_init(&fs->hj.ctx);
    fs->hj.off = 0u;
    fs->hj.end = st.size;
    fs->hj.open = 0;
    if (st.size == 0u) {
        uint8_t reply[40];
        hash_digest(&fs->hj.ctx, reply);
        wr_u64(reply + 32, 0u);
        cmd_pend_ok(p, reply, sizeof reply);
        return 0;
    }
    rc = plat_fs_open(r->a, PLAT_O_READ, &fs->hj.f);
    if (rc != PLAT_OK) {
        plat_err(p, rc);
        return 0;
    }
    fs->hj.open = 1;
    plat_lock();
    memset(&c->job, 0, sizeof c->job);
    c->job.active = 1;
    c->job.kind = JOB_HASH;
    c->job.slot = (uint8_t)(p - c->pend);
    c->job.start_ms = plat_now_ms();
    c->job.call_start_ms = c->job.start_ms;
    c->job.total = st.size;
    bulk_set_locked(c);
    plat_unlock();
    return 1;
}

static int exec_delete(CmdCtx *c, CmdPend *p)
{
    CmdFs *fs = c->fs;
    FsReq *r = req_of(fs, p);
    PlatStat st;
    char part[PLAT_PATH_MAX + 1u];
    uint32_t det = 0u;
    unsigned code;
    int rc;
    if (r == NULL) {
        cmd_pend_err(p, MCP_E_IO, 0u);
        return 0;
    }
    code = state_refusal(fs, PK_DELETE, r->a, &det);
    if (code != 0u) {
        cmd_pend_err(p, code, det);
        return 0;
    }
    rc = plat_fs_stat(r->a, &st);
    if (rc == PLAT_E_NOENT && strlen(r->a) + sizeof FSSEQ_PART_SUFFIX - 1u <= PLAT_PATH_MAX) {
        memcpy(part, r->a, strlen(r->a));
        memcpy(part + strlen(r->a), FSSEQ_PART_SUFFIX, sizeof FSSEQ_PART_SUFFIX);
        rc = plat_fs_delete(part); /* an orphan part file: its target never existed (S2) */
        if (rc == PLAT_OK) {
            if (fs->slot.valid && path_eq(fs->slot.path, r->a)) {
                fs->slot.valid = 0;
            }
            fs->lc_valid = 0;
            cmd_pend_ok(p, NULL, 0u);
            return 0;
        }
        rc = PLAT_E_NOENT;
    }
    if (rc != PLAT_OK) {
        plat_err(p, rc);
        return 0;
    }
    rc = plat_fs_delete(r->a); /* a folder with anything in it comes back PLAT_E_NOTEMPTY: NOT_EMPTY, nothing changed */
    if (rc != PLAT_OK) {
        plat_err(p, rc);
        return 0;
    }
    fs->lc_valid = 0;
    if (!st.is_dir && strlen(r->a) + sizeof FSSEQ_PART_SUFFIX - 1u <= PLAT_PATH_MAX) {
        memcpy(part, r->a, strlen(r->a));
        memcpy(part + strlen(r->a), FSSEQ_PART_SUFFIX, sizeof FSSEQ_PART_SUFFIX);
        (void)plat_fs_delete(part); /* a part file is removed when its target is deleted (PROTOCOL 6.2) */
        if (fs->slot.valid && path_eq(fs->slot.path, r->a)) {
            fs->slot.valid = 0;
        }
    }
    cmd_pend_ok(p, NULL, 0u);
    return 0;
}

#ifdef MCP_AUTO_UPDATE
/* ---- AU2a: UPDATE_APPLY and UPDATE_COMMIT (AUTO-UPDATE-PLAN 4.5, 4.10) --------------------------------------------------------- */

/* build.sh passes the frozen key of the build (MCP_FROZEN_KEY_A = key bytes 0-3, _B = bytes 4-7, first byte highest). A build without it has key 0 and refuses every apply. */
#ifndef MCP_FROZEN_KEY_A
#define MCP_FROZEN_KEY_A 0x0u
#endif
#ifndef MCP_FROZEN_KEY_B
#define MCP_FROZEN_KEY_B 0x0u
#endif

static uint32_t be32(const uint8_t *p)
{
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | (uint32_t)p[3];
}

static int key_matches(const uint8_t *key8)
{
    return (MCP_FROZEN_KEY_A | MCP_FROZEN_KEY_B) != 0u && be32(key8) == (uint32_t)MCP_FROZEN_KEY_A && be32(key8 + 4) == (uint32_t)MCP_FROZEN_KEY_B;
}

/* A bulk job runs, is queued or is on its way out, ahead of this entry (the test of cmd_app.c, which is not in every build). */
static int upd_bulk_busy(CmdCtx *c, const CmdPend *self)
{
    unsigned i;
    int busy;
    plat_lock();
    busy = (c->link.bulk_running != 0 || c->job.active != 0 || c->fs->x.state != XS_IDLE);
    for (i = 0u; i < CMD_PEND_MAX; i++) {
        const CmdPend *q = &c->pend[i];
        if (q->state != PEND_FREE && q->kind >= JOB_WRITE && q->kind <= JOB_RECOVERY && (int32_t)(q->order - self->order) < 0) {
            busy = 1;
        }
    }
    plat_unlock();
    return busy;
}

/* 0, or the code of the first refusal of the two settings; writes allowed (detail 1) and auto update on (detail 2). */
static unsigned upd_settings(CmdCtx *c, uint32_t *det)
{
    int w, a;
    plat_lock();
    w = c->fs->allow_write;
    a = c->trial_auto;
    plat_unlock();
    *det = w ? 2u : 1u;
    return (w && a) ? 0u : MCP_E_PERM_OFF;
}

static int exec_update_apply(CmdCtx *c, CmdPend *p)
{
    CmdFs *fs = c->fs;
    FsReq *r = req_of(fs, p);
    Trial *t = c->trial;
    uint8_t sha[32];
    uint8_t st[TRIAL_STATUS_LEN];
    uint32_t build;
    uint32_t det = 0u;
    unsigned code;
    uint64_t run = 0u;
    int ready;
    int rc;
    TrialReply tr;
    if (r == NULL || t == NULL) {
        cmd_pend_err(p, (r == NULL) ? MCP_E_IO : MCP_E_UNSUPPORTED, 0u);
        return 0;
    }
    code = upd_settings(c, &det);
    if (code != 0u) {
        cmd_pend_err(p, code, det);
        return 0;
    }
    if (trial_is_open(t)) {
        cmd_pend_err(p, MCP_E_TRIAL, MCP_TRIAL_D_TRIAL_OPEN);
        return 0;
    }
    plat_lock();
    ready = fs->upd_ready;
    build = fs->upd_build;
    memcpy(sha, fs->upd_sha, 32u);
    plat_unlock();
    if (!ready) {
        cmd_pend_err(p, MCP_E_NOT_FOUND, 0u);
        return 0;
    }
    if (memcmp(sha, r->sha, 4u) != 0) {
        cmd_pend_err(p, MCP_E_HASH_MISMATCH, 0u);
        return 0;
    }
    if (t->self_ok && memcmp(sha, t->self_sha, 32u) == 0) { /* self_sha is written once, by the early check, before the work loop runs */
        cmd_pend_err(p, MCP_E_TRIAL, MCP_TRIAL_D_DUPLICATE);
        return 0;
    }
    if (!key_matches(r->sha + 4)) {
        cmd_pend_err(p, MCP_E_TRIAL, MCP_TRIAL_D_KEY_MISMATCH);
        return 0;
    }
    if (fs->upd_swap_open || fsseq_swap_left_open() || upd_bulk_busy(c, p)) {
        cmd_pend_err(p, MCP_E_BUSY, 0u);
        return 0;
    }
    rc = plat_running_title(&run);
    if (rc != PLAT_OK || run != 0u) { /* never guess what runs */
        cmd_pend_err(p, MCP_E_RUNNING_TITLE, (rc != PLAT_OK) ? 2u : 1u);
        return 0;
    }
    plat_lock();
    fs->upd_applying = 1;
    plat_unlock();
    tr = trial_apply(t, sha, build, MCP_BUILD_NUMBER); /* without plat_lock: it holds the trial lock over whole-file hashes */
    plat_lock();
    fs->upd_applying = 0;
    plat_unlock();
    switch (tr) {
    case TRIAL_R_OK:
        plat_lock();
        fs->upd_ready = 0; /* the staged file is the running module's place now */
        plat_unlock();
        cmd_pend_ok(p, NULL, 0u);
        break;
    case TRIAL_R_DUPLICATE:
        cmd_pend_err(p, MCP_E_TRIAL, MCP_TRIAL_D_DUPLICATE); /* the state in memory stays STUCK with no record: not an error */
        break;
    case TRIAL_R_KEY_MISMATCH:
        cmd_pend_err(p, MCP_E_TRIAL, MCP_TRIAL_D_KEY_MISMATCH);
        break;
    default: /* TRIAL_R_IO: detail = the failed step, plus 0x100 when the trial is now STUCK */
        trial_status_fill(t, plat_now_ms(), 0, 0, 0, st);
        det = (uint32_t)t->fail_step | ((st[0] == (uint8_t)TRIAL_STUCK && st[3] != (uint8_t)TRIAL_STUCK_DUPLICATE) ? 0x100u : 0u);
        plat_lock();
        fs->upd_ready = 0;
        plat_unlock();
        cmd_pend_err(p, MCP_E_IO, det);
        break;
    }
    return 0;
}

static int exec_update_commit(CmdCtx *c, CmdPend *p)
{
    CmdFs *fs = c->fs;
    FsReq *r = req_of(fs, p);
    uint32_t det = 0u;
    unsigned code;
    if (r == NULL || c->trial == NULL) {
        cmd_pend_err(p, (r == NULL) ? MCP_E_IO : MCP_E_UNSUPPORTED, 0u);
        return 0;
    }
    code = upd_settings(c, &det);
    if (code != 0u) {
        cmd_pend_err(p, code, det);
        return 0;
    }
    switch (trial_commit(c->trial, r->sha)) {
    case TRIAL_R_OK:
        cmd_pend_ok(p, NULL, 0u);
        break;
    case TRIAL_R_NO_TRIAL:
        cmd_pend_err(p, MCP_E_TRIAL, MCP_TRIAL_D_NO_TRIAL);
        break;
    case TRIAL_R_TRIAL_ENDED:
        cmd_pend_err(p, MCP_E_TRIAL, MCP_TRIAL_D_TRIAL_ENDED);
        break;
    case TRIAL_R_SHA_MISMATCH:
        cmd_pend_err(p, MCP_E_HASH_MISMATCH, 0u);
        break;
    default:
        cmd_pend_err(p, MCP_E_IO, 0u);
        break;
    }
    return 0;
}

void cmd_fs_set_trial(CmdCtx *c, Trial *t, int auto_on)
{
    if (c == NULL) {
        return;
    }
    plat_lock();
    c->trial = t;
    c->trial_auto = auto_on ? 1u : 0u;
    if (t != NULL) {
        c->caps_extra |= CMD_CAP_TRIAL;
    } else {
        c->caps_extra &= ~CMD_CAP_TRIAL;
    }
    plat_unlock();
}

void cmd_fs_set_trial_auto(CmdCtx *c, int auto_on)
{
    if (c == NULL) {
        return;
    }
    plat_lock();
    c->trial_auto = auto_on ? 1u : 0u;
    plat_unlock();
}

void cmd_fs_set_trial_flags(CmdCtx *c, int marker_present, int bad_present)
{
    if (c == NULL) {
        return;
    }
    plat_lock();
    c->trial_marker = marker_present ? 1u : 0u;
    c->trial_bad = bad_present ? 1u : 0u;
    plat_unlock();
}

int cmd_fs_update_applying(const CmdCtx *c)
{
    int b = 0;
    if (c != NULL && c->fs != NULL) {
        plat_lock();
        b = c->fs->upd_applying;
        plat_unlock();
    }
    return b;
}

void cmd_fs_set_trial_busy(CmdCtx *c, int on)
{
    if (c != NULL && c->fs != NULL) {
        plat_lock();
        c->fs->upd_applying = on ? 1 : 0;
        plat_unlock();
    }
}
#endif /* MCP_AUTO_UPDATE */

static int exec_mkdir(CmdCtx *c, CmdPend *p)
{
    CmdFs *fs = c->fs;
    FsReq *r = req_of(fs, p);
    uint32_t det = 0u;
    unsigned code;
    int rc;
    if (r == NULL) {
        cmd_pend_err(p, MCP_E_IO, 0u);
        return 0;
    }
    code = state_refusal(fs, PK_MKDIR, r->a, &det);
    if (code != 0u) {
        cmd_pend_err(p, code, det);
        return 0;
    }
    rc = plat_fs_mkdir(r->a);
    if (rc != PLAT_OK) {
        plat_err(p, rc);
        return 0;
    }
    fs->lc_valid = 0;
    cmd_pend_ok(p, NULL, 0u);
    return 0;
}

static int exec_rename(CmdCtx *c, CmdPend *p)
{
    CmdFs *fs = c->fs;
    FsReq *r = req_of(fs, p);
    uint32_t det = 0u;
    unsigned code;
    int rc;
    if (r == NULL) {
        cmd_pend_err(p, MCP_E_IO, 0u);
        return 0;
    }
    code = rename_refusal(fs, r->a, r->b, &det);
    if (code != 0u) {
        cmd_pend_err(p, code, det);
        return 0;
    }
    rc = plat_fs_rename(r->a, r->b); /* never replaces: PLAT_E_EXIST is EXISTS */
    if (rc != PLAT_OK) {
        plat_err(p, rc);
        return 0;
    }
    fs->lc_valid = 0;
    if (strlen(r->a) + sizeof FSSEQ_PART_SUFFIX - 1u <= PLAT_PATH_MAX) { /* the old name's part file and slot go too (N2) */
        char opart[PLAT_PATH_MAX + 1u];
        memcpy(opart, r->a, strlen(r->a));
        memcpy(opart + strlen(r->a), FSSEQ_PART_SUFFIX, sizeof FSSEQ_PART_SUFFIX);
        (void)plat_fs_delete(opart);
        if (fs->slot.valid && path_eq(fs->slot.path, r->a)) {
            fs->slot.valid = 0;
        }
    }
    cmd_pend_ok(p, NULL, 0u);
    return 0;
}

static int exec_free(CmdCtx *c, CmdPend *p)
{
    uint64_t fr = 0, tot = 0;
    uint8_t reply[16];
    int rc;
    (void)c;
    rc = plat_fs_free_space(&fr, &tot);
    if (rc != PLAT_OK) {
        plat_err(p, rc);
        return 0;
    }
    wr_u64(reply, fr);
    wr_u64(reply + 8, tot);
    cmd_pend_ok(p, reply, sizeof reply);
    return 0;
}

static int exec_abort(CmdCtx *c, CmdPend *p)
{
    CmdFs *fs = c->fs;
    FsXfer *x = &fs->x;
    int mine;
    plat_lock();
    mine = (x->state == XS_OPEN && x->owner == p->owner && p->owner != 0u);
    plat_unlock();
    if (mine) {
        if (x->kind == XK_WRITE) {
            abort_write(c);
        } else {
            close_read(c);
        }
    }
    cmd_pend_ok(p, NULL, 0u);
    return 0;
}

/* ---- grants ----------------------------------------------------------------------------------------------------------- */

/* gtmp holds the new list: write the file, then make it the live one. */
static int commit_grants(CmdCtx *c, CmdPend *p)
{
    CmdFs *fs = c->fs;
    size_t len = 0;
    int rc;
    if (grants_format(&fs->gtmp, (char *)fs->small, sizeof fs->small, &len) != 0) {
        cmd_pend_err(p, MCP_E_IO, 1u);
        return 0;
    }
    rc = fsseq_list_replace(FS_GRANTS_FILE, fs->small, len, "end = 1");
    if (rc != FSSEQ_OK) {
        cmd_pend_err(p, MCP_E_IO, (uint32_t)(-rc));
        return 0;
    }
    plat_lock();
    fs->gl = fs->gtmp;
    sync_pg(fs);
    plat_unlock();
    cmd_pend_ok(p, NULL, 0u);
    return 0;
}

static int exec_grant_add(CmdCtx *c, CmdPend *p)
{
    CmdFs *fs = c->fs;
    FsReq *r = req_of(fs, p);
    PlatStat st;
    PolicyVerdict v;
    int exists_as_file = 0;
    int rc;
    if (r == NULL) {
        cmd_pend_err(p, MCP_E_IO, 0u);
        return 0;
    }
    plat_lock();
    rc = fs->allow_write;
    plat_unlock();
    if (!rc) {
        cmd_pend_err(p, MCP_E_PERM_OFF, 0u);
        return 0;
    }
    rc = plat_fs_stat(r->a, &st);
    if (rc == PLAT_OK) {
        exists_as_file = !st.is_dir;
    } else if (rc != PLAT_E_NOENT) {
        plat_err(p, rc);
        return 0;
    }
    v = policy_may_grant(r->a, exists_as_file);
    if (v != POLICY_OK) {
        cmd_pend_err(p, MCP_E_POLICY, (uint32_t)v);
        return 0;
    }
    if (grant_present(fs, r->a)) {
        cmd_pend_ok(p, NULL, 0u);
        return 0;
    }
    if (fs->gl.count >= POLICY_MAX_GRANTS || !grants_fit(fs, r->a)) {
        cmd_pend_err(p, MCP_E_TOO_BIG, fs->gl.count);
        return 0;
    }
    fs->gtmp = fs->gl;
    copy_str(fs->gtmp.path[fs->gtmp.count], sizeof fs->gtmp.path[0], r->a);
    fs->gtmp.count++;
    return commit_grants(c, p);
}

static int exec_grant_revoke(CmdCtx *c, CmdPend *p)
{
    CmdFs *fs = c->fs;
    FsReq *r = req_of(fs, p);
    unsigned i, o = 0u;
    int found = 0;
    if (r == NULL) {
        cmd_pend_err(p, MCP_E_IO, 0u);
        return 0;
    }
    memset(&fs->gtmp, 0, sizeof fs->gtmp);
    if ((r->flags & FS_FLAG_ALL) != 0u) {
        found = (fs->gl.count > 0u);
    } else {
        for (i = 0; i < fs->gl.count; i++) {
            if (path_eq(fs->gl.path[i], r->a)) {
                found = 1;
            } else {
                copy_str(fs->gtmp.path[o++], sizeof fs->gtmp.path[0], fs->gl.path[i]);
            }
        }
        fs->gtmp.count = (uint16_t)o;
    }
    if (!found) {
        cmd_pend_ok(p, NULL, 0u); /* it was not granted: nothing to write */
        return 0;
    }
    return commit_grants(c, p);
}

/* ---- cmd.c's hooks for the worker ------------------------------------------------------------------------------------- */

int cmd_exec_fs(CmdCtx *c, CmdPend *p)
{
    if (c == NULL || p == NULL || c->fs == NULL) {
        return 0;
    }
    switch (p->type) {
    case CMD_T_FS_LIST:
        return exec_list(c, p);
    case CMD_T_FS_STAT:
        return exec_stat(c, p);
    case CMD_T_FS_READ:
        return exec_read(c, p);
    case CMD_T_FS_WRITE_BEGIN:
        return exec_write_begin(c, p);
    case CMD_T_FS_WRITE_END:
        return exec_write_end(c, p);
    case CMD_T_FS_DELETE:
        return exec_delete(c, p);
    case CMD_T_FS_MKDIR:
        return exec_mkdir(c, p);
    case CMD_T_FS_RENAME:
        return exec_rename(c, p);
#ifdef MCP_AUTO_UPDATE
    case CMD_T_UPDATE_APPLY:
        return exec_update_apply(c, p);
    case CMD_T_UPDATE_COMMIT:
        return exec_update_commit(c, p);
#endif
    case CMD_T_FS_HASH:
        return exec_hash(c, p);
    case CMD_T_FS_FREE:
        return exec_free(c, p);
    case CMD_T_ABORT:
        return exec_abort(c, p);
    case CMD_T_GRANT_ADD:
        return exec_grant_add(c, p);
    case CMD_T_GRANT_REVOKE:
        return exec_grant_revoke(c, p);
    default:
        cmd_pend_err(p, MCP_E_UNSUPPORTED, p->type);
        return 0;
    }
}

/* mcp_net, from cmd_deliver, right after the OK of FS_WRITE_BEGIN / FS_READ went out: the transfer opens NOW, because the Mac
 * sends DATA (or FS_WRITE_END) as soon as it reads the OK and cmd_fs_data / cmd_fs_pull / dispatch_write_end run on this same
 * thread next. Waiting for the worker's post step would leave a window where they see "not open" (B1). */
void cmd_fs_delivered(CmdCtx *c, const CmdPend *p)
{
    FsXfer *x;
    if (c == NULL || c->fs == NULL || p == NULL) {
        return;
    }
    if (p->type != CMD_T_FS_WRITE_BEGIN && p->type != CMD_T_FS_READ) {
        return;
    }
    x = &c->fs->x;
    plat_lock();
    if (x->state == XS_OPENING && x->order == p->order) {
        x->state = XS_OPEN;
        bulk_set_locked(c);
    }
    plat_unlock();
}

/* mcp_work, from run_post, after the OK was delivered (cmd_fs_delivered has already opened the transfer): only the case of a
 * connection that ended before the post step, for a transfer still OPENING, is left. */
void cmd_post_fs(CmdCtx *c, CmdPend *p)
{
    FsXfer *x;
    if (c == NULL || c->fs == NULL || p == NULL) {
        return;
    }
    x = &c->fs->x;
    if (p->type != CMD_T_FS_WRITE_BEGIN && p->type != CMD_T_FS_READ) {
        return;
    }
    plat_lock();
    if (x->state == XS_OPENING && x->order == p->order) {
        if (p->owner == 0u) {
            x->drop = 1; /* the connection ended between the OK and now */
        }
        x->state = XS_OPEN;
        bulk_set_locked(c);
    }
    plat_unlock();
}

/* The OK never reached the Mac (or its connection ended first): the transfer is dropped as a connection end would. cmd.c writes
 * the `cancel` line itself afterwards for a command with an op id. */
void cmd_fs_undelivered(CmdCtx *c, CmdPend *p)
{
    FsXfer *x;
    int mine;
    if (c == NULL || c->fs == NULL || p == NULL) {
        return;
    }
    if (p->type != CMD_T_FS_WRITE_BEGIN && p->type != CMD_T_FS_READ) {
        return;
    }
    x = &c->fs->x;
    plat_lock();
    mine = (x->state == XS_OPENING && x->order == p->order);
    plat_unlock();
    if (!mine) {
        return;
    }
    if (p->type == CMD_T_FS_WRITE_BEGIN) {
        drop_write(c, 0);
    } else {
        close_read(c);
    }
}

/* M2-2 S1, mcp_work after the link ended (cmd_work_cancel): close every handle the file layer holds. An open transfer is dropped the
 * way a connection end drops it (the part file kept at its written length, `cancel`); a hash job's file, or the handle of a transfer
 * that never opened for the Mac, is closed here. Nothing is left open and the layer is idle. */
/* ---- M6d: what the page and STATUS ask, and the swap ----------------------------------------------------------------- */

int cmd_update_info(const CmdCtx *c, uint32_t *build, uint8_t sha4[4])
{
    int ready = 0;
    if (c == NULL || c->fs == NULL) {
        return 0;
    }
    plat_lock();
    if (c->fs->upd_ready) {
        ready = 1;
        *build = c->fs->upd_build;
        memcpy(sha4, c->fs->upd_sha, 4u);
    }
    plat_unlock();
    return ready;
}

/* Forget the staged update and delete its file (X, or a file that no longer passes: cmd_update_use calls this too). */
void cmd_update_discard(CmdCtx *c, const uint8_t sha4[4])
{
    if (c != NULL && c->fs != NULL && c->fs->upd_ready && memcmp(c->fs->upd_sha, sha4, 4u) == 0) {
        plat_lock();
        c->fs->upd_ready = 0;
        plat_unlock();
        (void)plat_fs_delete(UPD_NEW);
    }
}

#ifdef MCP_AUTO_UPDATE
/* AU2a: 1 when the file at `path` is the live module byte for byte, or the card hid the answer (then it is kept, never deleted). */
static int upd_is_twin(const char *path)
{
    return fsseq_is_twin(UPD_CXI, path);
}

static int upd_twin_refuses_new(void)
{
    return upd_is_twin(UPD_NEW);
}

static int upd_twin_refuses(void)
{
    return upd_is_twin(UPD_NEW) || upd_is_twin(UPD_CXI ".bak");
}
#endif

/* A: the file is read back once more (a card that changed it since staging, or a card swapped, is caught here), then PLAN 6.2a's swap.
 * The `begin` line comes first; a swap that could not even start writes `cancel`. The staged flag stays until the swap is done, so a
 * press that failed before changing anything can be repeated. */
void cmd_update_use(CmdCtx *c, const uint8_t sha4[4])
{
    CmdFs *fs;
    CmdPend t;
    FsSeqOp op;
    uint8_t sha[32];
    uint64_t size;
    int ready;
    int rc;
    if (c == NULL || c->fs == NULL || c->journal == NULL) {
        return;
    }
    fs = c->fs;
    plat_lock();
    ready = fs->upd_ready && fs->x.state == XS_IDLE && memcmp(fs->upd_sha, sha4, 4u) == 0; /* S2: the file the page showed */
    size = fs->upd_size;
    memcpy(sha, fs->upd_sha, 32u);
    plat_unlock();
    if (!ready) {
        return;
    }
#ifdef MCP_AUTO_UPDATE
    if (c->trial != NULL && trial_is_open(c->trial)) {
        return; /* AU2a: a record exists: the stage is left as it is (upd_verify could discard it) and no swap runs */
    }
#endif
#ifdef MCP_AUTO_UPDATE
    if (upd_twin_refuses()) {
        return; /* AU2a: the stage, or .bak, is a copy of the running module: no swap; the stage stays offered */
    }
#endif
    if (upd_verify(fs, UPD_NEW, size, sha) != 0u) {
        cmd_update_discard(c, sha4); /* it no longer passes: never swapped, and gone */
        return;
    }
    memset(&t, 0, sizeof t);
    t.type = CMD_T_SELF_UPDATE;
    wr_u32(t.op_id, c->boot_count);
    wr_u32(t.op_id + 4, journal_current_line(c->journal) + 1u);
    if (plat_random(t.op_id + 8, 8u) != PLAT_OK) {
        memset(t.op_id + 8, 0, 8u);
    }
    if (cmd_journal_step(c, &t, JSTEP_BEGIN) != JOURNAL_OK) {
        return; /* nothing changed; the page still offers it */
    }
    memset(&op, 0, sizeof op);
    memcpy(op.op_id, t.op_id, 16u);
    op.command = "SELF_UPDATE";
    op.secs = plat_clock_secs2000();
    rc = fsseq_module_swap(c->journal, &op, UPD_CXI);
    if (rc == FSSEQ_OK || rc == FSSEQ_DONE_UNLOGGED) {
        plat_lock();
        fs->upd_ready = 0;
        plat_unlock();
    } else if (rc != FSSEQ_E_IO) { /* nothing was changed: close the op (E_IO: the recovery inside the call did) */
        (void)cmd_journal_step(c, &t, JSTEP_CANCEL);
    } else {
        fs->upd_swap_open = 1; /* S1: the `swap` line stays open until the next link start's recovery; no new stage meanwhile */
    }
}

/* Every link start, after fsseq_recover: a .new left over (a stage cut by a power loss, or a staged update the last boot never
 * answered) is deleted, not offered. Only while the module is there: with no module, .new may be the one half of a cut swap. */
void cmd_update_stale(void)
{
    PlatStat st;
    if (plat_fs_stat(UPD_CXI, &st) == PLAT_OK && !st.is_dir) {
#ifdef MCP_AUTO_UPDATE
        if (fsseq_trial_record() || upd_twin_refuses_new()) {
            return; /* AU2a: a record exists, or .new is a copy of the live module (or unreadable): keep it */
        }
#endif
        (void)plat_fs_delete(UPD_NEW);
    }
}

void cmd_fs_abandon(CmdCtx *c)
{
    CmdFs *fs;
    FsXfer *x;
    unsigned n;
    int st;
    if (c == NULL || c->fs == NULL) {
        return;
    }
    fs = c->fs;
    x = &fs->x;
    if (fs->hj.open) {
        (void)plat_fs_close(fs->hj.f);
        fs->hj.open = 0;
    }
    plat_lock();
    if (x->state == XS_OPEN) {
        x->drop = 1;
    }
    plat_unlock();
    for (n = 0; n < 4u && cmd_fs_pump(c) != 0; n++) {
    }
    plat_lock();
    st = x->state;
    plat_unlock();
    if (st != XS_IDLE) {
        if (x->open) {
            (void)plat_fs_close(x->f);
            x->open = 0;
        }
        x_idle(c);
    }
}

/* One step of a job this file's commands started: FS_HASH, or the hash of the first N bytes of a write's part file. */
void cmd_fs_job_tick(CmdCtx *c, CmdPend *p, int *finished)
{
    CmdFs *fs = c->fs;
    FsXfer *x;
    uint8_t *buf;
    size_t cap;
    size_t chunk;
    size_t got = 0;
    uint64_t left;
    int orphan;
    int rc;
    int is_hash = (p->type == CMD_T_FS_HASH);
    PlatFile f;
    *finished = 0;
    if (fs == NULL || (!is_hash && p->type != CMD_T_FS_WRITE_BEGIN)) {
        plat_lock();
        c->job.active = 0;
        plat_unlock();
        cmd_pend_err(p, MCP_E_IO, 0u);
        *finished = 1;
        return;
    }
    x = &fs->x;
    f = is_hash ? fs->hj.f : x->f;
    buf = (fs->arena != NULL) ? fs->arena : fs->small;
    cap = (fs->arena != NULL) ? fs->arena_cap / 2u : sizeof fs->small;
    plat_lock();
    orphan = (p->owner == 0u);
    plat_unlock();
    left = fs->hj.end - fs->hj.off;
    chunk = (left < cap) ? (size_t)left : cap;
    rc = PLAT_OK;
    if (orphan) {
        rc = PLAT_E_CLOSED; /* the Mac is gone: stop reading */
    } else if (chunk > 0u) {
        rc = plat_fs_read(f, fs->hj.off, buf, chunk, &got);
        if (rc == PLAT_OK && got == 0u) {
            rc = PLAT_E_IO;
        }
    }
    if (rc != PLAT_OK) {
        if (is_hash) {
            (void)plat_fs_close(f);
            fs->hj.open = 0;
        } else {
            (void)plat_fs_close(x->f);
            x->open = 0;
            x_idle(c);
        }
        plat_lock();
        c->job.active = 0;
        bulk_clear_locked(c);
        plat_unlock();
        cmd_pend_err(p, MCP_E_IO, (uint32_t)(-rc));
        *finished = 1;
        return;
    }
    (void)sha256_update(&fs->hj.ctx, buf, got);
    fs->hj.off += got;
    plat_lock();
    c->job.done = fs->hj.off;
    c->job.call_start_ms = plat_now_ms();
    plat_unlock();
    if (fs->hj.off < fs->hj.end) {
        return;
    }
    plat_lock();
    c->job.active = 0;
    plat_unlock();
    if (is_hash) {
        uint8_t reply[40];
        hash_digest(&fs->hj.ctx, reply);
        wr_u64(reply + 32, fs->hj.end);
        (void)plat_fs_close(f);
        fs->hj.open = 0;
        bulk_flag(c, 0);
        cmd_pend_ok(p, reply, sizeof reply);
    } else {
        x->hash = fs->hj.ctx;
        begin_ready(c, p);
    }
    *finished = 1;
}

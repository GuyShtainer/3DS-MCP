/* SPDX-License-Identifier: GPL-3.0-or-later
 * The journal and its op ring. See journal.h. */
#include "small.h"
#include "journal.h"

#include <string.h>

#define MAX_FIELDS 10u

static const char *const k_step_names[JSTEP_COUNT] = {
    "begin", "delete-old", "replace", "swap", "commit", "done", "cancel", "cancel-at-boot", "arm", "launch", "terminate"};

/* ---- field helpers ---- */

static int parse_u32(const char *s, size_t len, uint32_t *out)
{
    if (len == 0 || len > 10u || (len > 1u && s[0] == '0')) {
        return -1;
    }
    uint64_t v = 0;
    for (size_t i = 0; i < len; i++) {
        if (s[i] < '0' || s[i] > '9') {
            return -1;
        }
        v = v * 10u + (uint64_t)(s[i] - '0');
    }
    if (v > 0xFFFFFFFFull) {
        return -1;
    }
    *out = (uint32_t)v;
    return 0;
}

static int hex_val(char c)
{
    if (c >= '0' && c <= '9') {
        return c - '0';
    }
    return (c >= 'a' && c <= 'f') ? c - 'a' + 10 : -1;
}

static int parse_hex(const char *s, size_t len, uint8_t *out, size_t nbytes)
{
    if (len != nbytes * 2u) {
        return -1;
    }
    for (size_t i = 0; i < nbytes; i++) {
        int hi = hex_val(s[i * 2u]);
        int lo = hex_val(s[i * 2u + 1u]);
        if (hi < 0 || lo < 0) {
            return -1;
        }
        out[i] = (uint8_t)(hi * 16 + lo);
    }
    return 0;
}

static int is_command_char(char c)
{
    return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '_' || c == '-';
}

/* Unescape a target token: %20 -> space, %25 -> '%', any other '%' or any byte outside 0x21..0x7E is refused. */
static int parse_target(const char *s, size_t len, char *out)
{
    size_t n = 0;
    for (size_t i = 0; i < len; i++) {
        unsigned char c = (unsigned char)s[i];
        if (c < 0x21u || c > 0x7Eu || n >= JOURNAL_TARGET_MAX) {
            return -1;
        }
        if (c == '%') {
            if (i + 2u >= len) {
                return -1;
            }
            if (s[i + 1u] == '2' && s[i + 2u] == '0') {
                out[n++] = ' ';
            } else if (s[i + 1u] == '2' && s[i + 2u] == '5') {
                out[n++] = '%';
            } else {
                return -1;
            }
            i += 2u;
        } else {
            out[n++] = (char)c;
        }
    }
    out[n] = '\0';
    return (n > 0) ? 0 : -1;
}

static int parse_step(const char *s, size_t len, JournalStep *out)
{
    for (unsigned i = 0; i < (unsigned)JSTEP_COUNT; i++) {
        if (strlen(k_step_names[i]) == len && memcmp(k_step_names[i], s, len) == 0) {
            *out = (JournalStep)i;
            return 0;
        }
    }
    return -1;
}

/* ---- parse ---- */

typedef struct {
    const char *p;
    size_t n;
} Tok;

/* Split on single spaces. Returns the field count, or 0 on an empty field, a control byte or too many fields. */
static unsigned split(const char *s, size_t len, Tok *t)
{
    unsigned count = 0;
    size_t start = 0;
    for (size_t i = 0; i <= len; i++) {
        if (i < len && (unsigned char)s[i] < 0x20u) {
            return 0;
        }
        if (i == len || s[i] == ' ') {
            if (i == start || count >= MAX_FIELDS) {
                return 0;
            }
            t[count].p = s + start;
            t[count].n = i - start;
            count++;
            start = i + 1u;
        }
    }
    return count;
}

static int parse_head(const Tok *t, JournalLine *o)
{
    uint32_t result = 0;
    if (parse_u32(t[0].p, t[0].n, &o->line) != 0 || o->line == 0 || parse_u32(t[1].p, t[1].n, &o->boot) != 0 ||
        parse_u32(t[2].p, t[2].n, &o->secs) != 0 || parse_hex(t[3].p, t[3].n, o->op_id, 16u) != 0) {
        return -1;
    }
    if (t[4].n == 0 || t[4].n > JOURNAL_COMMAND_MAX) {
        return -1;
    }
    for (size_t i = 0; i < t[4].n; i++) {
        if (!is_command_char(t[4].p[i])) {
            return -1;
        }
    }
    memcpy(o->command, t[4].p, t[4].n);
    o->command[t[4].n] = '\0';
    if (parse_target(t[5].p, t[5].n, o->target) != 0 || parse_step(t[6].p, t[6].n, &o->step) != 0 ||
        parse_u32(t[7].p, t[7].n, &result) != 0 || result > 255u) {
        return -1;
    }
    o->result = (uint8_t)result;
    return 0;
}

int journal_parse_line(const char *s, size_t len, JournalLine *out)
{
    Tok t[MAX_FIELDS];
    if (s == NULL || out == NULL || len == 0) {
        return -1;
    }
    unsigned n = split(s, len, t);
    if (n != 8u && n != 10u) {
        return -1;
    }
    JournalLine o;
    memset(&o, 0, sizeof o);
    if (parse_head(t, &o) != 0) {
        return -1;
    }
    if (o.step == JSTEP_REPLACE && n != 10u) {
        return -1; /* recovery trusts a replace line's size and hash: a torn fragment without them must not parse */
    }
    if (n == 10u) {
        if ((o.step != JSTEP_BEGIN && o.step != JSTEP_REPLACE) || parse_u32(t[8].p, t[8].n, &o.size) != 0 ||
            parse_hex(t[9].p, t[9].n, o.sha, 32u) != 0) {
            return -1;
        }
        o.has_file = 1;
    }
    *out = o;
    return 0;
}

/* ---- format ---- */

typedef struct {
    char *p;
    size_t cap;
    size_t len;
    int err;
} Out;

static void put_char(Out *o, char c)
{
    if (o->len + 1u > o->cap) {
        o->err = 1;
        return;
    }
    o->p[o->len++] = c;
}

static void put_u32(Out *o, uint32_t v)
{
    char tmp[10];
    unsigned n = 0;
    do {
        tmp[n++] = (char)('0' + (v % 10u));
        v /= 10u;
    } while (v != 0 && n < sizeof tmp);
    while (n > 0) {
        put_char(o, tmp[--n]);
    }
}

static void put_hex(Out *o, const uint8_t *b, size_t n)
{
    static const char digits[] = "0123456789abcdef";
    for (size_t i = 0; i < n; i++) {
        put_char(o, digits[b[i] >> 4]);
        put_char(o, digits[b[i] & 15u]);
    }
}

static void put_target(Out *o, const char *t)
{
    size_t n = 0;
    for (; t[n] != '\0' && n <= JOURNAL_TARGET_MAX; n++) {
        unsigned char c = (unsigned char)t[n];
        if (c == ' ') {
            put_char(o, '%');
            put_char(o, '2');
            put_char(o, '0');
        } else if (c == '%') {
            put_char(o, '%');
            put_char(o, '2');
            put_char(o, '5');
        } else if (c > 0x20u && c <= 0x7Eu) {
            put_char(o, (char)c);
        } else {
            o->err = 1;
        }
    }
    if (n == 0 || n > JOURNAL_TARGET_MAX) {
        o->err = 1;
    }
}

static void put_word(Out *o, const char *w)
{
    for (size_t i = 0; w[i] != '\0'; i++) {
        put_char(o, w[i]);
    }
}

static int command_ok(const char *c)
{
    size_t n = 0;
    for (; c[n] != '\0' && n <= JOURNAL_COMMAND_MAX; n++) {
        if (!is_command_char(c[n])) {
            return 0;
        }
    }
    return n > 0 && n <= JOURNAL_COMMAND_MAX;
}

int journal_format_line(const JournalLine *l, char *out, size_t cap)
{
    if (l == NULL || out == NULL || (unsigned)l->step >= (unsigned)JSTEP_COUNT || !command_ok(l->command) ||
        (l->has_file && l->step != JSTEP_BEGIN && l->step != JSTEP_REPLACE) ||
        (l->step == JSTEP_REPLACE && !l->has_file)) {
        return JOURNAL_E_INVAL;
    }
    Out o = {out, cap, 0, 0};
    put_u32(&o, l->line);
    put_char(&o, ' ');
    put_u32(&o, l->boot);
    put_char(&o, ' ');
    put_u32(&o, l->secs);
    put_char(&o, ' ');
    put_hex(&o, l->op_id, 16u);
    put_char(&o, ' ');
    put_word(&o, l->command);
    put_char(&o, ' ');
    put_target(&o, l->target);
    put_char(&o, ' ');
    put_word(&o, k_step_names[l->step]);
    put_char(&o, ' ');
    put_u32(&o, l->result);
    if (l->has_file) {
        put_char(&o, ' ');
        put_u32(&o, l->size);
        put_char(&o, ' ');
        put_hex(&o, l->sha, 32u);
    }
    put_char(&o, '\n');
    return (o.err || o.len > JOURNAL_LINE_MAX) ? JOURNAL_E_INVAL : (int)o.len;
}

/* ---- reader ---- */

static const char *stage_path(int stage) { return (stage == 0) ? JOURNAL_PREV : JOURNAL_LOG; }

/* Opens the file of the current stage; a missing file is an empty one. */
static int reader_open_stage(JournalReader *r)
{
    while (r->stage < 2) {
        int rc = plat_fs_open(stage_path(r->stage), PLAT_O_READ, &r->f);
        if (rc == PLAT_OK) {
            r->open = 1;
            r->off = 0;
            r->chunk_len = 0;
            r->chunk_pos = 0;
            r->line_len = 0;
            r->line_too_long = 0;
            return 0;
        }
        if (rc != PLAT_E_NOENT) {
            return rc;
        }
        r->stage++;
    }
    return 0;
}

int journal_reader_open(JournalReader *r)
{
    if (r == NULL) {
        return JOURNAL_E_INVAL;
    }
    memset(r, 0, sizeof *r);
    int rc = reader_open_stage(r);
    return (rc == 0) ? JOURNAL_OK : JOURNAL_E_IO;
}

void journal_reader_close(JournalReader *r)
{
    if (r != NULL && r->open) {
        (void)plat_fs_close(r->f); /* read-only handle: nothing to lose, a failure changes nothing */
        r->open = 0;
    }
    if (r != NULL) {
        r->stage = 2;
    }
}

static int reader_fill(JournalReader *r)
{
    size_t got = 0;
    int rc = plat_fs_read(r->f, r->off, r->chunk, sizeof r->chunk, &got);
    if (rc != PLAT_OK) {
        return rc;
    }
    r->chunk_len = got;
    r->chunk_pos = 0;
    r->off += got;
    return 0;
}

/* Moves to the next file. Returns 0 (ready or finished) or a card error. */
static int reader_advance(JournalReader *r)
{
    journal_reader_close(r);
    r->stage = r->line_stage + 1;
    return reader_open_stage(r);
}

/* Appends one byte to the pending line; returns 1 when the byte was the newline that ends it. */
static int reader_take(JournalReader *r, char c)
{
    if (c == '\n') {
        return 1;
    }
    if (r->line_len < JOURNAL_LINE_MAX) {
        r->line[r->line_len++] = c;
    } else {
        r->line_too_long = 1;
    }
    return 0;
}

int journal_reader_next(JournalReader *r, JournalLine *out)
{
    if (r == NULL || out == NULL) {
        return JOURNAL_E_INVAL;
    }
    for (;;) {
        if (r->stage >= 2) {
            return 0;
        }
        r->line_stage = r->stage;
        if (r->chunk_pos >= r->chunk_len) {
            int rc = reader_fill(r);
            if (rc != PLAT_OK) {
                journal_reader_close(r);
                return JOURNAL_E_IO;
            }
            if (r->chunk_len == 0) {
                int torn = r->line_len > 0 || r->line_too_long; /* bytes without a newline at the end of a file */
                rc = reader_advance(r);
                if (rc != 0) {
                    return JOURNAL_E_IO;
                }
                if (torn) {
                    return 2;
                }
                continue;
            }
        }
        while (r->chunk_pos < r->chunk_len) {
            char c = (char)r->chunk[r->chunk_pos++];
            if (reader_take(r, c)) {
                int bad = r->line_too_long || journal_parse_line(r->line, r->line_len, out) != 0;
                r->line_len = 0;
                r->line_too_long = 0;
                return bad ? 2 : 1;
            }
        }
    }
}

/* ---- ring ---- */

static JournalOp *ring_at(Journal *j, uint32_t i) { return &j->ring[(j->ring_start + i) % JOURNAL_RING_CAP]; }

static JournalOp *ring_find(Journal *j, const uint8_t *id8)
{
    for (uint32_t i = j->ring_count; i > 0; i--) {
        JournalOp *op = ring_at(j, i - 1u);
        if (memcmp(op->id, id8, 8) == 0) {
            return op;
        }
    }
    return NULL;
}

/* Only reached for an id that is not in the ring (journal_write refuses a duplicate begin, load flags it). */
static void ring_begin(Journal *j, const JournalLine *l)
{
    if (j->ring_count == JOURNAL_RING_CAP) {
        j->ring_start = (j->ring_start + 1u) % JOURNAL_RING_CAP;
        j->ring_count--;
        j->evicted = 1;
    }
    JournalOp *op = ring_at(j, j->ring_count++);
    memcpy(op->id, l->op_id + 8, 8);
    op->line = l->line;
    op->state = JOP_STARTED;
    op->result = 0;
    op->reserved = 0;
    if (j->evicted) {
        j->ring_oldest_line = ring_at(j, 0)->line;
    }
}

static void ring_apply(Journal *j, const JournalLine *l)
{
    if (l->step == JSTEP_BEGIN) {
        if (ring_find(j, l->op_id + 8) != NULL) {
            j->parse_failed = 1; /* a second begin of one id in the kept lines: the history cannot be trusted */
            return;
        }
        ring_begin(j, l);
        return;
    }
    JournalOp *op = ring_find(j, l->op_id + 8);
    if (op == NULL) {
        return; /* began before the ring's reach: the line cannot change an answer we do not hold */
    }
    if (l->step == JSTEP_DONE) {
        op->state = (l->result == 0) ? JOP_DONE_OK : JOP_DONE_ERR;
        op->result = l->result;
#ifdef MCP_TITLES
    } else if (l->step == JSTEP_CANCEL) { /* cancel-at-boot is not an end line (PROTOCOL v3.2): it changes no state; only a titles build writes one */
#else
    } else if (l->step == JSTEP_CANCEL || l->step == JSTEP_CANCEL_AT_BOOT) {
#endif
        op->state = JOP_CANCELLED;
        op->result = l->result;
    }
}

/* ---- load ---- */

/* Reads the log's size and last byte (calls: stat, open, read, close). */
static int sync_tail(Journal *j)
{
    PlatStat st;
    int rc = plat_fs_stat(JOURNAL_LOG, &st);
    if (rc == PLAT_E_NOENT) {
        j->log_size = 0;
        j->need_newline = 0;
        j->tail_unknown = 0;
        return 0;
    }
    if (rc != PLAT_OK || st.is_dir || st.size > 0x7FFFFFFFu) {
        return -1;
    }
    j->log_size = (uint32_t)st.size;
    j->need_newline = 0;
    if (st.size > 0) {
        PlatFile f;
        uint8_t last = 0;
        size_t got = 0;
        if (plat_fs_open(JOURNAL_LOG, PLAT_O_READ, &f) != PLAT_OK) {
            return -1;
        }
        rc = plat_fs_read(f, st.size - 1u, &last, 1u, &got);
        int crc = plat_fs_close(f);
        if (rc != PLAT_OK || crc != PLAT_OK || got != 1u) {
            return -1;
        }
        j->need_newline = (last != '\n');
    }
    j->tail_unknown = 0;
    return 0;
}

static void load_line(Journal *j, const JournalLine *l, uint32_t *last, uint32_t *first, int stage)
{
    if (l->line <= *last) {
        j->parse_failed = 1; /* numbers must rise: this line cannot be trusted */
        return;
    }
    if (*first == 0) {
        *first = l->line;
    }
    if (stage == 1 && j->log_first_line == 0) {
        j->log_first_line = l->line;
    }
    *last = l->line;
    ring_apply(j, l);
}

int journal_load(Journal *j, uint32_t boot)
{
    static JournalReader reader;
    JournalLine line;
    uint32_t last = 0;
    uint32_t first = 0;
    if (j == NULL) {
        return JOURNAL_E_INVAL;
    }
    memset(j, 0, sizeof *j);
    j->boot = boot;
    if (journal_reader_open(&reader) != JOURNAL_OK) {
        j->unreadable = 1;
    }
    while (!j->unreadable) {
        int rc = journal_reader_next(&reader, &line);
        if (rc == 0) {
            break;
        }
        if (rc < 0) {
            j->unreadable = 1;
        } else if (rc == 2) {
            j->parse_failed = 1;
        } else {
            load_line(j, &line, &last, &first, reader.line_stage);
        }
    }
    journal_reader_close(&reader);
    if (last == 0 && boot > 1u) {
        j->parse_failed = 1; /* an earlier boot wrote lines and none are left: the history is gone */
    }
    j->next_line = last + 1u;
    j->boot_first_line = j->next_line;
    if (!j->evicted) {
        j->ring_oldest_line = (first > 1u) ? first : 0u;
    }
    j->tail_unknown = 1;
    if (sync_tail(j) != 0) {
        j->unreadable = 1;
        j->tail_unknown = 1;
    }
    return JOURNAL_OK;
}

/* ---- write ---- */

static int rotate(Journal *j)
{
    int rc = plat_fs_delete(JOURNAL_PREV);
    if (rc != PLAT_OK && rc != PLAT_E_NOENT) {
        return JOURNAL_E_IO;
    }
    if (plat_fs_rename(JOURNAL_LOG, JOURNAL_PREV) != PLAT_OK) {
        return JOURNAL_E_IO;
    }
    j->log_size = 0;
    j->log_first_line = 0;
    j->need_newline = 0;
    return JOURNAL_OK;
}

static int append(Journal *j, const char *buf, size_t len)
{
    PlatFile f;
    if (plat_fs_open(JOURNAL_LOG, PLAT_O_RDWR | PLAT_O_CREATE, &f) != PLAT_OK) {
        return JOURNAL_E_IO;
    }
    int rc = plat_fs_write(f, j->log_size, buf, len);
    int frc = (rc == PLAT_OK) ? plat_fs_flush(f) : rc;
    (void)plat_fs_close(f); /* the line is already flushed; a close that fails after a good flush loses nothing */
    return (rc == PLAT_OK && frc == PLAT_OK) ? JOURNAL_OK : JOURNAL_E_IO;
}

/* Writes one line: assigns its number, rotates when it would not fit, and appends. A torn tail is closed first with
 * " \n" (a space, then the newline): the fragment then ends in an empty field, so no cut of a real line can turn into
 * a line that parses (a plain "\n" could: "... done 1" cut from "... done 12"). */
static int write_line(Journal *j, JournalLine *l)
{
    if (j->next_line == 0xFFFFFFFFu) {
        return JOURNAL_E_INVAL;
    }
    JournalLine tmp = *l;
    tmp.line = j->next_line;
    tmp.boot = j->boot;
    int n = journal_format_line(&tmp, j->linebuf + 2, JOURNAL_LINE_MAX);
    if (n < 0) {
        return JOURNAL_E_INVAL;
    }
    if (j->tail_unknown && sync_tail(j) != 0) {
        return JOURNAL_E_IO;
    }
    /* rotate first: it clears need_newline, so the torn-tail prefix is decided after it (a blank first line in the
     * new log would fail every later load) */
    size_t total = (size_t)n + (j->need_newline ? 2u : 0u);
    if (j->log_size > 0 && (uint64_t)j->log_size + total > JOURNAL_ROTATE_BYTES) {
        if (rotate(j) != JOURNAL_OK) {
            j->tail_unknown = 1;
            return JOURNAL_E_IO;
        }
        total = (size_t)n;
    }
    j->linebuf[0] = ' ';
    j->linebuf[1] = '\n';
    const char *start = j->need_newline ? j->linebuf : j->linebuf + 2;
    if (j->need_newline) {
        total = (size_t)n + 2u;
    }
    if (append(j, start, total) != JOURNAL_OK) {
        j->tail_unknown = 1; /* part of the line may be on the card */
        plat_lock();         /* B1: OP_QUERY and the op id check read next_line from mcp_net */
        j->next_line++;      /* so burn its number: a retry must never write the same number twice */
        plat_unlock();
        return JOURNAL_E_IO;
    }
    j->log_size += (uint32_t)total;
    j->need_newline = 0;
    if (j->log_first_line == 0) {
        j->log_first_line = tmp.line;
    }
    plat_lock(); /* B1: the ring and the line number are read by mcp_net (OP_QUERY, the op id check, STATUS) */
    ring_apply(j, &tmp);
    j->next_line++;
    plat_unlock();
    *l = tmp;
    return JOURNAL_OK;
}

static int is_end_step(JournalStep s) { return s == JSTEP_DONE || s == JSTEP_CANCEL || s == JSTEP_CANCEL_AT_BOOT; }

void journal_owe_done(Journal *j, const JournalLine *done)
{
    if (j != NULL && done != NULL && !j->owed && done->step == JSTEP_DONE) {
        j->owed_line = *done;
        j->owed_line.has_file = 0;
        j->owed = 1;
    }
}

int journal_write(Journal *j, JournalLine *l)
{
    if (j == NULL || l == NULL || (unsigned)l->step >= (unsigned)JSTEP_COUNT) {
        return JOURNAL_E_INVAL;
    }
    if (l->step == JSTEP_BEGIN) {
        if (ring_find(j, l->op_id + 8) != NULL) {
            return JOURNAL_E_DUP; /* PROTOCOL 10: run at most once; the caller answers from the ring */
        }
        if (j->owed) { /* the `done` of an earlier sequence could not be written: it goes first */
            JournalLine owed = j->owed_line;
            if (write_line(j, &owed) != JOURNAL_OK) {
                return JOURNAL_E_OWED; /* the console refuses new writes until it can be logged */
            }
            j->owed = 0;
        }
    }
    int rc = write_line(j, l);
    if (rc == JOURNAL_OK && j->owed && is_end_step(l->step) && memcmp(j->owed_line.op_id, l->op_id, 16) == 0) {
        j->owed = 0; /* the op was closed by another line */
    }
    return rc;
}

/* ---- queries ---- */

static uint32_t le32(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

uint32_t journal_current_line(const Journal *j) { return (j == NULL) ? 0u : j->next_line - 1u; }

int journal_op_id_ok(const Journal *j, const uint8_t op_id[16])
{
    return j != NULL && op_id != NULL && le32(op_id) <= j->boot && le32(op_id + 4) <= journal_current_line(j);
}

unsigned journal_query(const Journal *j, const uint8_t op_id[16], uint8_t *result)
{
    if (j == NULL || op_id == NULL) {
        return JOP_UNKNOWN;
    }
    for (uint32_t i = j->ring_count; i > 0; i--) {
        const JournalOp *op = &j->ring[(j->ring_start + i - 1u) % JOURNAL_RING_CAP];
        if (memcmp(op->id, op_id + 8, 8) == 0) {
            if (result != NULL) {
                *result = op->result;
            }
            return op->state;
        }
    }
    uint32_t line = le32(op_id + 4);
    if (j->unreadable || le32(op_id) > j->boot || line < j->ring_oldest_line) {
        return JOP_UNKNOWN;
    }
    return (j->parse_failed && line < j->boot_first_line) ? JOP_UNKNOWN : JOP_NOT_SEEN;
}

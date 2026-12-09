/* SPDX-License-Identifier: GPL-3.0-or-later
 * The kit request parser. See kitreq.h for the grammar and the order the faults are found in. */
#include <string.h>

#include "kitreq.h"
#include "../../rosalina-mcp/src/core/crc32.h"

typedef enum {
	K_OP, K_ID, K_RUN, K_ACK, K_TITLE, K_PATH, K_FROM, K_ARGV, K_REGION, K_LANGUAGE, K_CLEAR, K_SEQ, K_COPY,
	K_SHA, K_EXTDATA, K_IPS, K__COUNT
} keyid;

static const struct { const char *name; keyid id; } KEYS[] = {
	{ "op", K_OP }, { "id", K_ID }, { "run", K_RUN }, { "ack_unsure", K_ACK }, { "title", K_TITLE },
	{ "path", K_PATH }, { "from", K_FROM }, { "argv", K_ARGV }, { "region", K_REGION },
	{ "language", K_LANGUAGE }, { "clear", K_CLEAR }, { "seq", K_SEQ }, { "copy", K_COPY },
	{ "manifest_sha", K_SHA }, { "extdata", K_EXTDATA }, { "ips_listed", K_IPS },
};
#define NKEYS (sizeof KEYS / sizeof KEYS[0])

static const char *const OP_NAMES[KITOP__COUNT] = {
	"", "status", "save_out", "save_in", "save_wipe", "ext_out", "ext_in", "plugin_next", "locale", "mod_write",
	"undo", "hbldr_target",
};

#define B(k) (1u << (k))
/* every op needs op, id and run, and may carry ack_unsure; below are the op's own keys */
static const struct { unsigned required; unsigned optional; } OPKEYS[KITOP__COUNT] = {
	[KITOP_STATUS]       = { 0, 0 },
	[KITOP_SAVE_OUT]     = { B(K_TITLE), 0 },
	[KITOP_SAVE_IN]      = { B(K_TITLE) | B(K_COPY) | B(K_SHA), 0 },
	[KITOP_SAVE_WIPE]    = { B(K_TITLE), 0 },
	[KITOP_EXT_OUT]      = { B(K_TITLE), B(K_EXTDATA) },
	[KITOP_EXT_IN]       = { B(K_TITLE) | B(K_COPY) | B(K_SHA), B(K_EXTDATA) },
	[KITOP_PLUGIN_NEXT]  = { B(K_TITLE) | B(K_PATH), 0 },
	[KITOP_LOCALE]       = { B(K_TITLE), B(K_REGION) | B(K_LANGUAGE) | B(K_CLEAR) },
	[KITOP_MOD_WRITE]    = { B(K_TITLE) | B(K_FROM), B(K_IPS) },
	[KITOP_UNDO]         = { B(K_SEQ), 0 },
	[KITOP_HBLDR_TARGET] = { B(K_PATH) | B(K_ARGV), 0 },
};
#define COMMON (B(K_OP) | B(K_ID) | B(K_RUN) | B(K_ACK))

static int is_hex(char c) { return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F'); }
static int hexval(char c) { return c <= '9' ? c - '0' : (c | 0x20) - 'a' + 10; }

/* decimal 1..4294967295, no sign, no leading zero, no space */
static int parse_u32(const char *v, size_t n, uint32_t *out)
{
	uint64_t x = 0;
	size_t i;
	if (n == 0 || n > 10 || v[0] == '0') return 0;
	for (i = 0; i < n; i++) {
		if (v[i] < '0' || v[i] > '9') return 0;
		x = x * 10 + (uint64_t)(v[i] - '0');
	}
	if (x > 0xFFFFFFFFull) return 0;
	*out = (uint32_t)x;
	return 1;
}

static int all_hex(const char *v, size_t n)
{
	size_t i;
	for (i = 0; i < n; i++) if (!is_hex(v[i])) return 0;
	return 1;
}

/* an absolute path: starts with '/', printable ASCII without space (the byte pass already ruled out the rest) */
static int parse_path(const char *v, size_t n, char *dst)
{
	size_t i;
	if (n < 1 || n > KITREQ_PATH_MAX || v[0] != '/') return 0;
	for (i = 0; i < n; i++) if (v[i] == ' ') return 0;
	memcpy(dst, v, n);
	dst[n] = 0;
	return 1;
}

static int parse_word(const char *v, size_t n, char *dst)
{
	size_t i;
	if (n < 1 || n > KITREQ_WORD_MAX) return 0;
	for (i = 0; i < n; i++)
		if (!((v[i] >= '0' && v[i] <= '9') || (v[i] >= 'a' && v[i] <= 'z') || v[i] == '_')) return 0;
	memcpy(dst, v, n);
	dst[n] = 0;
	return 1;
}

/* store one key's value into r; 1 when the value is well formed. have_op is filled by the caller (op is decided after). */
static int take_value(keyid k, const char *v, size_t n, kitreq *r, kitreq_op *op_out)
{
	size_t i;
	switch (k) {
	case K_OP:
		for (i = 1; i < KITOP__COUNT; i++)
			if (strlen(OP_NAMES[i]) == n && memcmp(OP_NAMES[i], v, n) == 0) { *op_out = (kitreq_op)i; return 1; }
		*op_out = KITOP_NONE;
		return 1;  /* an unknown op is its own fault, found once every key is read */
	case K_ID: return parse_u32(v, n, &r->id);
	case K_RUN:
		if (n < 1 || n > KITREQ_RUN_MAX) return 0;
		for (i = 0; i < n; i++)
			if (!((v[i] >= '0' && v[i] <= '9') || (v[i] >= 'a' && v[i] <= 'z'))) return 0;
		memcpy(r->run, v, n);
		r->run[n] = 0;
		return 1;
	case K_ACK:
		if (!parse_u32(v, n, &r->ack_unsure)) return 0;
		r->has_ack_unsure = 1;
		return 1;
	case K_TITLE:
		if (n != 16 || !all_hex(v, n)) return 0;
		memcpy(r->title, v, n);
		r->title[n] = 0;
		return 1;
	case K_PATH: return parse_path(v, n, r->path);
	case K_FROM: return parse_path(v, n, r->from);
	case K_ARGV:
		if (n < 1 || n > KITREQ_ARGV_MAX) return 0;
		memcpy(r->argv, v, n);
		r->argv[n] = 0;
		return 1;
	case K_REGION: return parse_word(v, n, r->region);
	case K_LANGUAGE: return parse_word(v, n, r->language);
	case K_CLEAR:
		if (n != 1 || v[0] != '1') return 0;
		r->clear = 1;
		return 1;
	case K_SEQ:
		if (n == 3 && memcmp(v, "all", 3) == 0) { r->undo_all = 1; return 1; }
		return parse_u32(v, n, &r->seq);
	case K_COPY: return parse_u32(v, n, &r->copy);
	case K_SHA:
		if (n != 64 || !all_hex(v, n)) return 0;
		memcpy(r->manifest_sha, v, n);
		r->manifest_sha[n] = 0;
		return 1;
	case K_EXTDATA:
		if (n == 4 && memcmp(v, "none", 4) == 0) { memcpy(r->extdata, "none", 5); r->has_extdata = 1; return 1; }
		if (n != 16 || !all_hex(v, n)) return 0;
		memcpy(r->extdata, v, n);
		r->extdata[n] = 0;
		r->has_extdata = 1;
		return 1;
	case K_IPS:
		if (n != 1 || v[0] != '1') return 0;
		r->ips_listed = 1;
		return 1;
	default: return 0;
	}
}

kitreq_reason kitreq_parse(const uint8_t *buf, size_t len, uint32_t file_id, kitreq *out)
{
	kitreq tmp;
	kitreq *r = out ? out : &tmp;
	const char *s = (const char *)buf;
	size_t i, ls, crc_ls = 0, n_lines = 0;
	unsigned seen = 0, line_no;
	kitreq_op op = KITOP_NONE;
	unsigned need, allowed, k_i;

	memset(r, 0, sizeof *r);
	if (buf == NULL || len == 0) return KITREQ_EMPTY;
	if (len > KITREQ_MAX_FILE) return KITREQ_TOO_BIG;

	/* bytes and line lengths, first fault in file order; every later check may then trust the bytes */
	line_no = 1;
	ls = 0;
	for (i = 0; i < len; i++) {
		unsigned char c = (unsigned char)s[i];
		if (c == 0) { r->err_line = line_no; return KITREQ_NUL_BYTE; }
		if (c >= 0x80) { r->err_line = line_no; return KITREQ_NON_ASCII; }
		if (c == '\n') {
			if (i - ls > KITREQ_MAX_LINE) { r->err_line = line_no; return KITREQ_LINE_TOO_LONG; }
			line_no++;
			ls = i + 1;
			n_lines++;
		} else if (c < 0x20 || c == 0x7f) {
			r->err_line = line_no;
			return KITREQ_BAD_BYTE;
		}
	}
	if (len - ls > KITREQ_MAX_LINE) { r->err_line = line_no; return KITREQ_LINE_TOO_LONG; }
	if (s[len - 1] != '\n') { r->err_line = line_no; return KITREQ_NO_FINAL_LF; }

	/* magic: the first line, exactly */
	if (len < 5 || memcmp(s, "KIT1\n", 5) != 0) { r->err_line = 1; return KITREQ_BAD_MAGIC; }

	/* the last line is the crc line, and no other line is */
	for (i = len - 1; i > 0 && s[i - 1] != '\n'; i--) {}
	crc_ls = i;
	if (n_lines < 2 || len - crc_ls < 4 || memcmp(s + crc_ls, "crc=", 4) != 0) {
		r->err_line = (unsigned)n_lines;
		return KITREQ_CRC_MISSING;
	}
	line_no = 1;
	for (i = 0; i < crc_ls; i++) {
		if (s[i] == '\n') {
			line_no++;
			if (crc_ls - (i + 1) >= 4 && memcmp(s + i + 1, "crc=", 4) == 0 && i + 1 < crc_ls) {
				r->err_line = line_no;
				return KITREQ_CRC_NOT_LAST;
			}
		}
	}
	{
		size_t vn = len - 1 - (crc_ls + 4);  /* digits between "crc=" and the LF */
		uint32_t want = 0, got;
		size_t d;
		if (vn != 8) { r->err_line = (unsigned)n_lines; return KITREQ_BAD_CRC_FORMAT; }
		for (d = 0; d < 8; d++) {
			char c = s[crc_ls + 4 + d];
			if (!is_hex(c)) { r->err_line = (unsigned)n_lines; return KITREQ_BAD_CRC_FORMAT; }
			want = (want << 4) | (uint32_t)hexval(c);
		}
		got = crc32_of(buf, crc_ls);
		if (got != want) { r->err_line = (unsigned)n_lines; return KITREQ_BAD_CRC; }
		r->request_crc = want;
	}

	/* the keys, in line order (line 1 is the magic, the last line the crc) */
	line_no = 1;
	ls = 5;
	while (ls < crc_ls) {
		size_t le = ls, kn;
		const char *eq = NULL;
		const char *v;
		unsigned ki;
		keyid kid = K__COUNT;
		line_no++;
		while (s[le] != '\n') le++;
		for (i = ls; i < le; i++) if (s[i] == '=') { eq = s + i; break; }
		if (eq == NULL || eq == s + ls) { r->err_line = line_no; return KITREQ_BAD_LINE; }
		kn = (size_t)(eq - (s + ls));
		v = eq + 1;
		for (ki = 0; ki < NKEYS; ki++)
			if (strlen(KEYS[ki].name) == kn && memcmp(KEYS[ki].name, s + ls, kn) == 0) { kid = KEYS[ki].id; break; }
		if (kid == K__COUNT) { r->err_line = line_no; return KITREQ_UNKNOWN_KEY; }
		if (seen & B(kid)) { r->err_line = line_no; return KITREQ_REPEATED_KEY; }
		seen |= B(kid);
		if (!take_value(kid, v, le - (size_t)(v - s), r, &op)) { r->err_line = line_no; return KITREQ_BAD_VALUE; }
		ls = le + 1;
	}

	/* the op and its key table */
	if (!(seen & B(K_OP))) { r->err_line = 0; return KITREQ_MISSING_KEY; }
	if (op == KITOP_NONE) return KITREQ_UNKNOWN_OP;
	if (!(seen & B(K_ID)) || !(seen & B(K_RUN))) return KITREQ_MISSING_KEY;
	if (r->id != file_id) return KITREQ_ID_MISMATCH;
	need = OPKEYS[op].required;
	allowed = COMMON | OPKEYS[op].required | OPKEYS[op].optional;
	for (k_i = 0; k_i < K__COUNT; k_i++)
		if ((seen & B(k_i)) && !(allowed & B(k_i))) return KITREQ_KEY_NOT_ALLOWED;
	if ((need & seen) != need) return KITREQ_MISSING_KEY;
	if (op == KITOP_LOCALE) {
		unsigned has_pair = (seen & B(K_REGION)) || (seen & B(K_LANGUAGE));
		if (seen & B(K_CLEAR)) {
			if (has_pair) return KITREQ_KEY_NOT_ALLOWED;
		} else if (!((seen & B(K_REGION)) && (seen & B(K_LANGUAGE)))) {
			return KITREQ_MISSING_KEY;
		}
	}
	r->op = op;
	r->err_line = 0;
	return KITREQ_OK;
}

const char *kitreq_reason_word(kitreq_reason r)
{
	static const char *const W[KITREQ__COUNT] = {
		"ok", "req_empty", "req_too_big", "req_nul_byte", "req_non_ascii", "req_bad_byte", "req_line_too_long",
		"req_no_final_lf", "req_bad_magic", "req_crc_missing", "req_crc_not_last", "req_bad_crc_format",
		"req_bad_crc", "req_bad_line", "req_unknown_key", "req_repeated_key", "req_unknown_op",
		"req_missing_key", "req_key_not_allowed", "req_bad_value", "req_id_mismatch",
	};
	if ((int)r < 0 || (int)r >= (int)KITREQ__COUNT) return "unknown";
	return W[r];
}

const char *kitreq_op_name(kitreq_op op)
{
	if ((int)op < 0 || (int)op >= (int)KITOP__COUNT) return "";
	return OP_NAMES[op];
}

/* SPDX-License-Identifier: GPL-3.0-or-later
 * The kit app's rules. See kitrules.h. Pure C, no allocation, no recursion, every loop bounded by a length. */
#include "kitrules.h"

#include <string.h>

/* ---- reason words ---- */

static const char *const k_words[KR__COUNT] = {
	"ok", "bad_path", "path_not_allowed", "path_not_readable", "title_not_listed", "title_running",
	"game_patching_off", "loader_off", "allow_list_bad", "owned_list_bad", "mod_too_big", "code_ips_not_owned",
	"code_ips_not_marked", "archive_not_allowed", "archive_open_failed", "extdata_id_unknown",
	"plg_command_refused", "plg_persistent_refused", "bad_argument",
};

const char *kitrules_reason_word(kitrules_reason r)
{
	return ((unsigned)r < (unsigned)KR__COUNT) ? k_words[r] : "";
}

/* ---- small helpers ---- */

static int is_hex(unsigned char c)
{
	return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F');
}

static unsigned hexval(unsigned char c)
{
	return (c >= '0' && c <= '9') ? (unsigned)(c - '0') : (unsigned)((c | 0x20u) - 'a' + 10u);
}

/* Exactly n hex digits at s (either case); the value goes to *v (n <= 16). */
static int scan_hex(const char *s, size_t n, uint64_t *v)
{
	uint64_t r = 0;
	size_t i;
	for (i = 0; i < n; i++) {
		if (!is_hex((unsigned char)s[i])) return -1;
		r = (r << 4) | hexval((unsigned char)s[i]);
	}
	*v = r;
	return 0;
}

int kittitle_parse(const char *hex16, uint64_t *id)
{
	size_t i;
	if (hex16 == NULL || id == NULL) return -1;
	for (i = 0; i < 16u; i++) {
		if (hex16[i] == '\0') return -1;
	}
	if (hex16[16] != '\0') return -1;
	return scan_hex(hex16, 16u, id);
}

static int starts(const char *s, const char *prefix)
{
	return strncmp(s, prefix, strlen(prefix)) == 0;
}

/* norm equals root or lies below it. */
static int under(const char *norm, const char *root)
{
	size_t n = strlen(root);
	return strncmp(norm, root, n) == 0 && (norm[n] == '\0' || norm[n] == '/');
}

/* below root, and not root itself */
static int strictly_under(const char *norm, const char *root)
{
	size_t n = strlen(root);
	return strncmp(norm, root, n) == 0 && norm[n] == '/' && norm[n + 1u] != '\0';
}

static int ends_with(const char *s, const char *suffix)
{
	size_t n = strlen(s), m = strlen(suffix);
	return n >= m && strcmp(s + (n - m), suffix) == 0;
}

/* ---- path normalisation ---- */

kitrules_reason kitpath_norm(const char *in, char *out, size_t cap)
{
	size_t len = 0, i, start;
	if (in == NULL || out == NULL || cap == 0) return KR_BAD_PATH;
	while (len <= KITRULES_PATH_MAX && in[len] != '\0') len++;
	if (len == 0 || len > KITRULES_PATH_MAX || in[0] != '/') return KR_BAD_PATH;
	for (i = 0; i < len; i++) {
		unsigned char c = (unsigned char)in[i];
		if (c < 0x20u || c > 0x7Eu || c == '\\' || c == ':' || c == '"' || c == '*' || c == '<' || c == '>' ||
		    c == '?' || c == '|') {
			return KR_BAD_PATH;
		}
	}
	if (len > 1u) {
		start = 1u;
		for (i = 1u; i <= len; i++) {
			size_t clen;
			size_t k;
			if (in[i] != '/' && in[i] != '\0') continue;
			clen = i - start;
			if (clen == 0) return KR_BAD_PATH; /* "//" or a trailing "/" */
			if (in[start] == '.' && (clen == 1u || (clen == 2u && in[start + 1u] == '.'))) return KR_BAD_PATH;
			if (in[start] == ' ' || in[i - 1u] == '.' || in[i - 1u] == ' ') return KR_BAD_PATH; /* FAT trims these */
			for (k = start; k + 1u < i; k++) {
				if (in[k] == '~' && in[k + 1u] >= '0' && in[k + 1u] <= '9') return KR_BAD_PATH; /* short name */
			}
			start = i + 1u;
		}
	}
	if (cap < len + 1u) return KR_BAD_PATH;
	for (i = 0; i < len; i++) {
		char c = in[i];
		out[i] = (c >= 'A' && c <= 'Z') ? (char)(c + ('a' - 'A')) : c;
	}
	out[len] = '\0';
	return KR_OK;
}

#define NORM(var, path) char var[KITRULES_PATH_MAX + 1u]; \
	do { kitrules_reason nr_ = kitpath_norm((path), var, sizeof var); if (nr_ != KR_OK) return nr_; } while (0)

/* ---- the two lists ---- */

int kitallow_find(const kitallow *a, uint64_t id)
{
	unsigned i;
	if (a == NULL) return -1;
	for (i = 0; i < a->count && i < KITALLOW_MAX; i++) {
		if (a->e[i].id == id) return (int)i;
	}
	return -1;
}

static unsigned line_of(const uint8_t *buf, size_t upto)
{
	unsigned line = 1;
	size_t i;
	for (i = 0; i < upto; i++) {
		if (buf[i] == '\n') line++;
	}
	return line;
}

static kitrules_reason allow_fail(kitallow *out, unsigned *err_line, unsigned line)
{
	memset(out, 0, sizeof *out);
	if (err_line != NULL) *err_line = line;
	return KR_ALLOW_LIST_BAD;
}

kitrules_reason kitallow_parse(const uint8_t *buf, size_t len, kitallow *out, unsigned *err_line)
{
	size_t pos = 0, i;
	unsigned lineno = 0;
	static const char mark[] = "code_ips";
	if (out == NULL) return KR_ALLOW_LIST_BAD;
	memset(out, 0, sizeof *out);
	if (err_line != NULL) *err_line = 0;
	if (buf == NULL) return len == 0 ? KR_OK : allow_fail(out, err_line, 1);
	if (len > KITALLOW_FILE_MAX) return allow_fail(out, err_line, line_of(buf, KITALLOW_FILE_MAX));
	for (i = 0; i < len; i++) {
		if (buf[i] == 0) return allow_fail(out, err_line, line_of(buf, i));
	}
	if (len >= 3u && buf[0] == 0xEF && buf[1] == 0xBB && buf[2] == 0xBF) pos = 3u;
	while (pos < len) {
		size_t e = pos, n;
		const char *s;
		uint64_t id;
		int has_mark = 0;
		while (e < len && buf[e] != '\n') e++;
		lineno++;
		if (lineno > KITALLOW_MAX) return allow_fail(out, err_line, lineno);
		n = e - pos;
		s = (const char *)buf + pos;
		pos = (e < len) ? e + 1u : e;
		if (n > 0 && s[n - 1u] == '\r') n--; /* CRLF */
		if (n == 0 || s[0] == '#') continue;
		if (n < 16u || scan_hex(s, 16u, &id) != 0) return allow_fail(out, err_line, lineno);
		if (n > 16u) {
			if (n != 16u + 1u + sizeof mark - 1u || s[16] != ' ' || memcmp(s + 17, mark, sizeof mark - 1u) != 0) {
				return allow_fail(out, err_line, lineno);
			}
			has_mark = 1;
		}
		if (kitallow_find(out, id) >= 0) return allow_fail(out, err_line, lineno);
		out->e[out->count].id = id;
		out->e[out->count].code_ips = has_mark;
		out->count++;
	}
	return KR_OK;
}

kitrules_reason kitowned_parse(const uint8_t *buf, size_t len, OwnedList *out)
{
	if (out == NULL) return KR_OWNED_LIST_BAD;
	return (owned_parse(buf, len, out) == 0) ? KR_OK : KR_OWNED_LIST_BAD;
}

int kitowned_has(const OwnedList *o, uint64_t id)
{
	unsigned i;
	if (o == NULL) return 0;
	for (i = 0; i < o->count && i < LISTS_MAX_OWNED; i++) {
		if (o->e[i].id == id) return 1;
	}
	return 0;
}

/* ---- the title's standing ---- */

static int is_listed(const kitenv *env, uint64_t id)
{
	return env->allow != NULL && !env->allow_bad && kitallow_find(env->allow, id) >= 0;
}

static int is_marked(const kitenv *env, uint64_t id)
{
	int k = is_listed(env, id) ? kitallow_find(env->allow, id) : -1;
	return k >= 0 && env->allow->e[k].code_ips;
}

static int is_running(const kitenv *env, uint64_t id)
{
	unsigned i;
	if (env->running == NULL) return 0;
	for (i = 0; i < env->n_running; i++) {
		if (env->running[i] == id) return 1;
	}
	return 0;
}

/* listed or owned (or listed only). A refused allow file is named when it is what could have let the title in. */
static kitrules_reason gate(const kitenv *env, uint64_t id, int listed_only)
{
	if (!listed_only && kitowned_has(env->owned, id)) return KR_OK;
	if (env->allow_bad) return KR_ALLOW_LIST_BAD;
	return is_listed(env, id) ? KR_OK : KR_TITLE_NOT_LISTED;
}

/* In a path check a refused file is just "not listed". */
static int path_title_ok(const kitenv *env, uint64_t id)
{
	return kitowned_has(env->owned, id) || is_listed(env, id);
}

/* ---- /luma/titles/<id>/rest ---- */

/* 1 and *id, *rest (the text after the id: "" or starting with '/') when norm is /luma/titles/<16 hex>[/...]. */
static int titles_split(const char *norm, uint64_t *id, const char **rest)
{
	static const char root[] = "/luma/titles/";
	const char *p;
	if (!starts(norm, root)) return 0;
	p = norm + sizeof root - 1u;
	if (strlen(p) < 16u || scan_hex(p, 16u, id) != 0 || (p[16] != '\0' && p[16] != '/')) return 0;
	*rest = p + 16;
	return 1;
}

kitrules_reason kitrules_read_ok(const kitenv *env, const char *path)
{
	uint64_t id;
	const char *rest;
	NORM(n, path);
	if (env == NULL) return KR_BAD_ARGUMENT;
	if (under(n, "/3ds-mcp/kit") || under(n, "/luma/kit")) return KR_OK;
	if (strcmp(n, "/luma/mcp/owned.txt") == 0 || strcmp(n, "/luma/mcp/kit-allow.txt") == 0) return KR_OK;
	if (titles_split(n, &id, &rest) && path_title_ok(env, id)) return KR_OK;
	return KR_PATH_NOT_READABLE;
}

kitrules_reason kitrules_write_ok(const kitenv *env, const char *path)
{
	uint64_t id;
	const char *rest;
	char work[KITRULES_PATH_MAX + 1u];
	size_t rl;
	int code = 0;
	NORM(n, path);
	if (env == NULL) return KR_BAD_ARGUMENT;
	if (under(n, "/luma/kit")) return KR_OK;
	if (!titles_split(n, &id, &rest)) return KR_PATH_NOT_ALLOWED;
	rl = strlen(rest);
	memcpy(work, rest, rl + 1u);
	if (ends_with(work, ".kit-tmp")) work[rl - 8u] = '\0';
	if (strcmp(work, "/code.ips") == 0) {
		code = 1;
	} else if (strcmp(work, "/locale.txt") != 0 && !strictly_under(work, "/romfs")) {
		return KR_PATH_NOT_ALLOWED;
	}
	if (!path_title_ok(env, id)) return KR_TITLE_NOT_LISTED;
	if (code && !kitowned_has(env->owned, id)) {
		if (!env->code_ips_build) return KR_CODE_IPS_NOT_OWNED;
		if (!is_marked(env, id)) return KR_CODE_IPS_NOT_MARKED;
	}
	return KR_OK;
}

kitrules_reason kitrules_mkdir_ok(const kitenv *env, const char *path)
{
	uint64_t id;
	const char *rest;
	NORM(n, path);
	if (env == NULL) return KR_BAD_ARGUMENT;
	if (under(n, "/luma/kit")) return KR_OK;
	if (!titles_split(n, &id, &rest)) return KR_PATH_NOT_ALLOWED;
	if (rest[0] != '\0' && !under(rest, "/romfs")) return KR_PATH_NOT_ALLOWED;
	return path_title_ok(env, id) ? KR_OK : KR_TITLE_NOT_LISTED;
}

/* "/3ds-mcp/kit/req-<n>.<ext>": n of 1 to 10 digits, no leading zero, at most 4294967295. Returns the length of
 * the text up to and including the '.' of the extension, or 0. */
static size_t req_name(const char *norm, const char **ext)
{
	static const char pre[] = "/3ds-mcp/kit/req-";
	const char *p;
	unsigned long long v = 0;
	size_t d = 0;
	if (!starts(norm, pre)) return 0;
	p = norm + sizeof pre - 1u;
	while (p[d] >= '0' && p[d] <= '9' && d < 11u) {
		v = v * 10u + (unsigned)(p[d] - '0');
		d++;
	}
	if (d == 0 || d > 10u || p[0] == '0' || v > 0xFFFFFFFFull || p[d] != '.') return 0;
	*ext = p + d + 1u;
	return (size_t)(p - norm) + d + 1u;
}

kitrules_reason kitrules_rename_ok(const kitenv *env, const char *from, const char *to)
{
	const char *ef = NULL, *et = NULL;
	size_t lf, lt;
	kitrules_reason r;
	NORM(nf, from);
	NORM(nt, to);
	if (env == NULL) return KR_BAD_ARGUMENT;
	lf = req_name(nf, &ef);
	lt = req_name(nt, &et);
	if (lf != 0 && lf == lt && strncmp(nf, nt, lf) == 0 && strcmp(ef, "txt") == 0 &&
	    (strcmp(et, "done") == 0 || strcmp(et, "stale") == 0)) {
		return KR_OK;
	}
	r = kitrules_write_ok(env, from);
	if (r != KR_OK) return r;
	return kitrules_write_ok(env, to);
}

kitrules_reason kitrules_mod_target(const char *title_hex, const char *rel, char *out, size_t cap)
{
	static const char pre[] = "/luma/titles/";
	uint64_t id;
	char probe[KITRULES_PATH_MAX + 2u];
	char n[KITRULES_PATH_MAX + 1u];
	const char *tail;       /* what follows the title folder */
	const char *tail2 = ""; /* and the part of rel kept in its written case */
	size_t rl, pl = sizeof pre - 1u, tl, t2l;
	kitrules_reason r;
	if (title_hex == NULL || rel == NULL || out == NULL || kittitle_parse(title_hex, &id) != 0) return KR_BAD_ARGUMENT;
	rl = strlen(rel);
	if (rl == 0 || rl > KITRULES_PATH_MAX - 1u) return KR_BAD_PATH;
	probe[0] = '/';
	memcpy(probe + 1, rel, rl + 1u);
	r = kitpath_norm(probe, n, sizeof n);
	if (r != KR_OK) return r;
	if (strcmp(n, "/code.ips") == 0) {
		tail = "/code.ips";
	} else if (strictly_under(n, "/romfs")) {
		tail = "/romfs/";
		tail2 = rel + 6; /* "romfs/" is 6 bytes of rel; the rest keeps its case */
	} else {
		return KR_PATH_NOT_ALLOWED;
	}
	tl = strlen(tail);
	t2l = strlen(tail2);
	if (pl + 16u + tl + t2l > KITRULES_PATH_MAX) return KR_BAD_PATH;
	if (cap < pl + 16u + tl + t2l + 1u) return KR_BAD_PATH;
	memcpy(out, pre, pl);
	memcpy(out + pl, title_hex, 16u);
	memcpy(out + pl + 16u, tail, tl);
	memcpy(out + pl + 16u + tl, tail2, t2l + 1u);
	return KR_OK;
}

/* ---- the archive allow table, the not-found table, the extdata id, plg:ldr ---- */

kitrules_reason kitrules_archive_ok(uint32_t archive_id, int media_sd, uint64_t path_title, uint64_t req_title)
{
	if (archive_id == KITARCHIVE_SDMC) return KR_OK;
	if (archive_id == KITARCHIVE_USER_SAVEDATA || archive_id == KITARCHIVE_EXTDATA) {
		return (media_sd && req_title != 0 && path_title == req_title) ? KR_OK : KR_ARCHIVE_NOT_ALLOWED;
	}
	return KR_ARCHIVE_NOT_ALLOWED;
}

kitopen kitrules_open_result(uint32_t fs_code)
{
	if ((fs_code & 0x80000000u) == 0) return KITOPEN_OK;
	if (fs_code == KITRULES_FS_NOT_FOUND_A || fs_code == KITRULES_FS_NOT_FOUND_B) return KITOPEN_NONE;
	return KITOPEN_FAILED;
}

kitrules_reason kitrules_open_reason(kitopen o)
{
	return (o == KITOPEN_FAILED) ? KR_ARCHIVE_OPEN_FAILED : KR_OK;
}

kitext kitrules_extdata_decide(const kitreq *rq, int am_ok, uint64_t am_id, uint64_t *id)
{
	uint64_t v;
	if (id != NULL) *id = 0;
	if (rq == NULL) return KITEXT_UNKNOWN;
	if (rq->has_extdata) {
		if (strcmp(rq->extdata, "none") == 0) return KITEXT_NONE;
		if (strlen(rq->extdata) == 16u && scan_hex(rq->extdata, 16u, &v) == 0) {
			if (id != NULL) *id = v;
			return KITEXT_USE;
		}
		return KITEXT_UNKNOWN;
	}
	if (am_ok && am_id != 0) {
		if (id != NULL) *id = am_id;
		return KITEXT_USE;
	}
	return KITEXT_UNKNOWN;
}

kitrules_reason kitrules_plg_ok(uint32_t command, int persistent)
{
	if (command == 2u) return KR_OK;
	if (command == 4u) return persistent != 0 ? KR_PLG_PERSISTENT_REFUSED : KR_OK;
	return KR_PLG_COMMAND_REFUSED; /* command 3 and every command not named here */
}

/* ---- the ops ---- */

static int word_in(const char *w, const char *const *set, size_t n)
{
	size_t i;
	for (i = 0; i < n; i++) {
		if (strcmp(w, set[i]) == 0) return 1;
	}
	return 0;
}

/* Luma's locale.txt words (verified against Luma's patcher.c:468-511 in K10-2b: upper case there; the glue upper-cases these). The parser keeps them lower case. */
static const char *const k_regions[] = { "jpn", "usa", "eur", "aus", "chn", "kor", "twn" };
static const char *const k_languages[] = { "jp", "en", "fr", "de", "it", "es", "zh", "ko", "nl", "pt", "ru", "tw" };
#define N_OF(a) (sizeof (a) / sizeof (a)[0])

/* A request path that must lie strictly under root (a normalised, lower-case literal). */
static kitrules_reason src_under(const char *path, const char *root)
{
	NORM(n, path);
	return strictly_under(n, root) ? KR_OK : KR_PATH_NOT_ALLOWED;
}

static kitrules_reason mod_bounds(const kitmod_scan *s, kitverdict *v)
{
	const char *b = "";
	if (s->files == 0) return KR_BAD_ARGUMENT;
	if (s->files > KITRULES_MOD_FILES_MAX) b = "files";
	else if (s->max_dirs > KITRULES_MOD_DEPTH_MAX) b = "depth";
	else if ((uint64_t)s->max_rel_len + KITRULES_MOD_TARGET_PREFIX > KITRULES_PATH_MAX) b = "path";
	else if (s->total_bytes > KITRULES_MOD_BYTES_MAX) b = "bytes";
	else if (s->free_bytes < s->total_bytes + KITRULES_MOD_SPACE_SLACK) b = "space"; /* total is at most 64 MiB here */
	if (b[0] == '\0') return KR_OK;
	if (v != NULL) v->bound = b;
	return KR_MOD_TOO_BIG;
}

static kitrules_reason decide(const kitenv *env, const kitreq *rq, const kitmod_scan *scan, kitverdict *v)
{
	uint64_t id = 0;
	kitrules_reason r;
	int listed_only = 0, not_running = 0;
	switch (rq->op) {
	case KITOP_STATUS:
	case KITOP_UNDO:
		return KR_OK;
	case KITOP_HBLDR_TARGET:
		return src_under(rq->path, "/3ds-mcp/kit/hb");
	case KITOP_SAVE_OUT:
	case KITOP_EXT_OUT:
	case KITOP_PLUGIN_NEXT:
		break;
	case KITOP_SAVE_IN:
	case KITOP_SAVE_WIPE:
	case KITOP_EXT_IN:
		listed_only = 1;
		break;
	case KITOP_LOCALE:
	case KITOP_MOD_WRITE:
		break;
	default:
		return KR_BAD_ARGUMENT;
	}
	if (kittitle_parse(rq->title, &id) != 0) return KR_BAD_ARGUMENT;
	r = gate(env, id, listed_only);
	if (r != KR_OK) return r;
	not_running = rq->op != KITOP_PLUGIN_NEXT; /* every op but plugin_next works on the title's save or files */
	if (not_running && is_running(env, id)) return KR_TITLE_RUNNING;
	switch (rq->op) {
	case KITOP_PLUGIN_NEXT:
		r = src_under(rq->path, "/3ds-mcp/kit/plugins");
		if (r != KR_OK) return r;
		return env->loader_on ? KR_OK : KR_LOADER_OFF;
	case KITOP_LOCALE:
		if (!env->game_patching_on) return KR_GAME_PATCHING_OFF;
		if (rq->clear) return KR_OK;
		return (word_in(rq->region, k_regions, N_OF(k_regions)) && word_in(rq->language, k_languages, N_OF(k_languages)))
			? KR_OK : KR_BAD_ARGUMENT;
	case KITOP_MOD_WRITE:
		if (!env->game_patching_on) return KR_GAME_PATCHING_OFF;
		if (scan == NULL) return KR_BAD_ARGUMENT;
		r = src_under(rq->from, "/3ds-mcp/kit/mods");
		if (r != KR_OK) return r;
		r = mod_bounds(scan, v);
		if (r != KR_OK) return r;
		if (scan->has_code_ips && !kitowned_has(env->owned, id)) {
			if (!env->code_ips_build) return KR_CODE_IPS_NOT_OWNED;
			if (!(rq->ips_listed && is_marked(env, id))) return KR_CODE_IPS_NOT_MARKED;
		}
		return KR_OK;
	default:
		return KR_OK; /* the save and extdata ops: the title gate and the running check were the rules */
	}
}

kitrules_reason kitrules_decide(const kitenv *env, const kitreq *rq, const kitmod_scan *scan, kitverdict *v)
{
	kitrules_reason r;
	if (v != NULL) { v->reason = KR_BAD_ARGUMENT; v->bound = ""; }
	if (env == NULL || rq == NULL) return KR_BAD_ARGUMENT;
	r = decide(env, rq, scan, v);
	if (v != NULL) v->reason = r;
	return r;
}

kitrules_reason kitrules_undo_title_ok(const kitenv *env, uint64_t title)
{
	if (env == NULL) return KR_BAD_ARGUMENT;
	return is_running(env, title) ? KR_TITLE_RUNNING : KR_OK;
}

int kitrules_op_undoes_at_start(kitreq_op op)
{
	switch (op) {
	case KITOP_LOCALE:
	case KITOP_MOD_WRITE:
	case KITOP_SAVE_IN:
	case KITOP_SAVE_WIPE:
	case KITOP_EXT_IN:
	case KITOP_UNDO:
		return 1;
	default:
		return 0;
	}
}

int kitrules_process_list_ok(const uint64_t *ids, unsigned n, unsigned open_failed, uint64_t self)
{
	unsigned i;
	if (ids == NULL || n == 0u || open_failed != 0u) return 0;
	for (i = 0; i < n; i++) if (ids[i] == self) return 1;
	return 0;
}

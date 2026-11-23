/* Pure-C core of the test app's peer mode; see peer.h. */
#include "peer.h"

#include <string.h>

#define TICK_LIMIT (1ULL << 62)   /* run-file ticks above this are refused, so no addition below can wrap */

/* ---------------------------------------------------------------------------------------------
 * run file */

typedef struct {
	const char *p, *end;
} cur_t;

static void skip_ws(cur_t *c) {
	while (c->p < c->end && (*c->p == ' ' || *c->p == '\t' || *c->p == '\n' || *c->p == '\r')) {
		c->p++;
	}
}

static int eat(cur_t *c, char ch) {
	skip_ws(c);
	if (c->p < c->end && *c->p == ch) {
		c->p++;
		return 1;
	}
	return 0;
}

/* A JSON string with no escapes but \" and \; control characters refused; at most cap-1 characters. */
static int get_str(cur_t *c, char *out, size_t cap) {
	size_t n = 0;
	skip_ws(c);
	if (c->p >= c->end || *c->p != '"') {
		return -1;
	}
	c->p++;
	while (c->p < c->end && *c->p != '"') {
		char ch = *c->p++;
		if ((unsigned char)ch < 0x20u) {
			return -1;
		}
		if (ch == '\\') {
			if (c->p >= c->end || (*c->p != '"' && *c->p != '\\')) {
				return -1;
			}
			ch = *c->p++;
		}
		if (n + 1 >= cap) {
			return -1;
		}
		out[n++] = ch;
	}
	if (c->p >= c->end) {
		return -1;
	}
	c->p++;   /* closing quote */
	out[n] = '\0';
	return 0;
}

/* Decimal digits, no sign, no leading zero (but "0"), no overflow of 64 bits. */
static int parse_u64(const char *s, size_t n, uint64_t *out) {
	uint64_t v = 0;
	size_t i;
	if (n == 0 || (n > 1 && s[0] == '0')) {
		return -1;
	}
	for (i = 0; i < n; i++) {
		unsigned d;
		if (s[i] < '0' || s[i] > '9') {
			return -1;
		}
		d = (unsigned)(s[i] - '0');
		if (v > (UINT64_MAX - d) / 10u) {
			return -1;
		}
		v = v * 10u + d;
	}
	*out = v;
	return 0;
}

static int get_u64(cur_t *c, uint64_t *out) {
	const char *s;
	skip_ws(c);
	s = c->p;
	while (c->p < c->end && *c->p >= '0' && *c->p <= '9') {
		c->p++;
	}
	return parse_u64(s, (size_t)(c->p - s), out);
}

static int gid_ok(const char *g) {
	size_t i, n = strlen(g);
	if (n == 0 || n > PEER_GID_MAX) {
		return 0;
	}
	for (i = 0; i < n; i++) {
		char ch = g[i];
		if (!((ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') || (ch >= '0' && ch <= '9') || ch == '_' ||
			ch == '-')) {
			return 0;
		}
	}
	return 1;
}

/* "echo <count> <size>" or "hold <seconds>" */
static int parse_step(const char *s, peer_step *st) {
	uint64_t a, b;
	const char *sp;
	size_t n;
	if (strncmp(s, "echo ", 5) == 0) {
		s += 5;
		sp = strchr(s, ' ');
		if (sp == NULL || parse_u64(s, (size_t)(sp - s), &a) != 0) {
			return -1;
		}
		n = strlen(sp + 1);
		if (parse_u64(sp + 1, n, &b) != 0 || a < 1 || a > PEER_ECHO_MAX || b < PEER_MSG_MIN || b > PEER_MSG_MAX) {
			return -1;
		}
		st->kind = PEER_STEP_ECHO;
		st->a = (uint32_t)a;
		st->b = (uint32_t)b;
		return 0;
	}
	if (strncmp(s, "hold ", 5) == 0) {
		s += 5;
		if (parse_u64(s, strlen(s), &a) != 0 || a < 1 || a > PEER_HOLD_MAX_S) {
			return -1;
		}
		st->kind = PEER_STEP_HOLD;
		st->a = (uint32_t)a;
		st->b = 0;
		return 0;
	}
	return -1;
}

int peer_parse_ipv4(const char *s, uint8_t out[4]) {
	int f;
	for (f = 0; f < 4; f++) {
		const char *st = s;
		uint64_t v;
		while (*s >= '0' && *s <= '9') {
			s++;
		}
		if (parse_u64(st, (size_t)(s - st), &v) != 0 || v > 255u) {
			return -1;
		}
		out[f] = (uint8_t)v;
		if (f < 3) {
			if (*s != '.') {
				return -1;
			}
			s++;
		}
	}
	return *s == '\0' ? 0 : -1;
}

static void set_err(char *err, size_t cap, const char *msg) {
	if (err != NULL && cap > 0) {
		size_t n = strlen(msg);
		if (n >= cap) {
			n = cap - 1;
		}
		memcpy(err, msg, n);
		err[n] = '\0';
	}
}

enum { K_ROLE = 1, K_TRANSPORT = 2, K_GID = 4, K_FIT = 8, K_START = 16, K_END = 32, K_SCRIPT = 64, K_PEER = 128,
	K_PORT = 256, K_SCAN = 512, K_JOINS = 1024 };

int peer_run_parse(const char *buf, size_t len, peer_run *out, char *err, size_t errcap) {
	cur_t c;
	unsigned seen = 0;
	peer_run r;
	uint64_t v;
	char key[24], sval[64];
	if (buf == NULL || out == NULL) {
		set_err(err, errcap, "bad arguments");
		return -1;
	}
	if (len > PEER_RUN_MAX) {
		set_err(err, errcap, "run file too big");
		return -1;
	}
	memset(&r, 0, sizeof(r));
	r.port = PEER_PORT_DEFAULT;
	r.scan_s = PEER_SCAN_S_DEFAULT;
	r.joins = 1;
	c.p = buf;
	c.end = buf + len;
	if (!eat(&c, '{')) {
		set_err(err, errcap, "run file is not an object");
		return -1;
	}
	if (!eat(&c, '}')) {
		for (;;) {
			unsigned bit = 0;
			if (get_str(&c, key, sizeof(key)) != 0 || !eat(&c, ':')) {
				set_err(err, errcap, "bad key");
				return -1;
			}
			if (strcmp(key, "role") == 0) bit = K_ROLE;
			else if (strcmp(key, "transport") == 0) bit = K_TRANSPORT;
			else if (strcmp(key, "gid") == 0) bit = K_GID;
			else if (strcmp(key, "fit_tick") == 0) bit = K_FIT;
			else if (strcmp(key, "start_tick") == 0) bit = K_START;
			else if (strcmp(key, "end_tick") == 0) bit = K_END;
			else if (strcmp(key, "script") == 0) bit = K_SCRIPT;
			else if (strcmp(key, "peer") == 0) bit = K_PEER;
			else if (strcmp(key, "port") == 0) bit = K_PORT;
			else if (strcmp(key, "scan_s") == 0) bit = K_SCAN;
			else if (strcmp(key, "joins") == 0) bit = K_JOINS;
			else {
				set_err(err, errcap, "unknown key");
				return -1;
			}
			if (seen & bit) {
				set_err(err, errcap, "repeated key");
				return -1;
			}
			seen |= bit;
			switch (bit) {
			case K_ROLE:
				if (get_str(&c, sval, sizeof(sval)) != 0) goto bad_value;
				if (strcmp(sval, "host") == 0) r.role = PEER_ROLE_HOST;
				else if (strcmp(sval, "join") == 0) r.role = PEER_ROLE_JOIN;
				else goto bad_value;
				break;
			case K_TRANSPORT:
				if (get_str(&c, sval, sizeof(sval)) != 0) goto bad_value;
				if (strcmp(sval, "sock") == 0) r.transport = PEER_TR_SOCK;
				else if (strcmp(sval, "uds") == 0) r.transport = PEER_TR_UDS;
				else goto bad_value;
				break;
			case K_GID:
				if (get_str(&c, r.gid, sizeof(r.gid)) != 0 || !gid_ok(r.gid)) goto bad_value;
				break;
			case K_FIT:
			case K_START:
			case K_END:
				if (get_u64(&c, &v) != 0 || v >= TICK_LIMIT) goto bad_value;
				if (bit == K_FIT) r.fit_tick = v;
				else if (bit == K_START) r.start_tick = v;
				else r.end_tick = v;
				break;
			case K_PEER: {
				uint8_t ip[4];
				if (get_str(&c, r.peer, sizeof(r.peer)) != 0 || peer_parse_ipv4(r.peer, ip) != 0) goto bad_value;
				break;
			}
			case K_PORT:
				if (get_u64(&c, &v) != 0 || v < 1024u || v > 65535u) goto bad_value;
				r.port = (uint16_t)v;
				break;
			case K_SCAN:
				if (get_u64(&c, &v) != 0 || v < 2u || v > PEER_SCAN_S_MAX) goto bad_value;
				r.scan_s = (uint32_t)v;
				break;
			case K_JOINS:
				if (get_u64(&c, &v) != 0 || v < 1u || v > PEER_JOINS_MAX) goto bad_value;
				r.joins = (uint32_t)v;
				break;
			case K_SCRIPT:
				if (!eat(&c, '[')) goto bad_value;
				if (!eat(&c, ']')) {
					for (;;) {
						if (r.n_steps >= PEER_STEP_MAX || get_str(&c, sval, sizeof(sval)) != 0 ||
							parse_step(sval, &r.steps[r.n_steps]) != 0) {
							set_err(err, errcap, "bad script step");
							return -1;
						}
						r.n_steps++;
						if (eat(&c, ',')) continue;
						if (eat(&c, ']')) break;
						goto bad_value;
					}
				}
				break;
			default:
				break;
			}
			if (eat(&c, ',')) continue;
			if (eat(&c, '}')) break;
			set_err(err, errcap, "bad object");
			return -1;
		}
	}
	skip_ws(&c);
	if (c.p != c.end) {
		set_err(err, errcap, "text after the object");
		return -1;
	}
	if ((seen & (K_ROLE | K_TRANSPORT | K_GID | K_FIT | K_START | K_END | K_SCRIPT)) !=
		(K_ROLE | K_TRANSPORT | K_GID | K_FIT | K_START | K_END | K_SCRIPT)) {
		set_err(err, errcap, "missing key");
		return -1;
	}
	if (r.n_steps == 0) {
		set_err(err, errcap, "empty script");
		return -1;
	}
	if (r.fit_tick > r.start_tick || r.start_tick >= r.end_tick) {
		set_err(err, errcap, "ticks out of order");
		return -1;
	}
	if (r.transport == PEER_TR_SOCK && r.role == PEER_ROLE_JOIN && !(seen & K_PEER)) {
		set_err(err, errcap, "join over sockets needs peer");
		return -1;
	}
	if ((seen & K_PEER) && !(r.transport == PEER_TR_SOCK && r.role == PEER_ROLE_JOIN)) {
		set_err(err, errcap, "peer only for a socket join");
		return -1;
	}
	if ((seen & K_JOINS) && r.role != PEER_ROLE_HOST) {
		set_err(err, errcap, "joins only for the host");
		return -1;
	}
	if ((seen & K_PORT) && r.transport != PEER_TR_SOCK) {
		set_err(err, errcap, "port only for sockets");
		return -1;
	}
	*out = r;
	if (err != NULL && errcap > 0) {
		err[0] = '\0';
	}
	return 0;
bad_value:
	set_err(err, errcap, "bad value");
	return -1;
}

/* ---------------------------------------------------------------------------------------------
 * ticks */

int peer_tick_check(uint64_t now, const peer_run *r) {
	if (now < r->fit_tick) {
		return PEER_T_REBOOTED;
	}
	if (now > r->start_tick + (uint64_t)PEER_LATE_START_S * PEER_TICKS_PER_S) {
		return PEER_T_MISSED;
	}
	return now >= r->start_tick ? PEER_T_GO : PEER_T_WAIT;
}

int peer_past_end(uint64_t now, const peer_run *r) {
	return now >= r->end_tick;
}

uint32_t peer_ticks_to_ms(uint64_t ticks) {
	uint64_t secs = ticks / PEER_TICKS_PER_S, rem = ticks % PEER_TICKS_PER_S;
	if (secs > 4294966u) {
		return 0xFFFFFFFFu;
	}
	return (uint32_t)(secs * 1000u + rem * 1000u / PEER_TICKS_PER_S);
}

uint32_t peer_scan_left_ms(uint64_t now, uint64_t since_tick, const peer_run *r) {
	uint64_t deadline = since_tick + (uint64_t)r->scan_s * PEER_TICKS_PER_S;
	uint32_t ms;
	if (deadline > r->end_tick) {
		deadline = r->end_tick;
	}
	if (now >= deadline) {
		return 0;
	}
	ms = peer_ticks_to_ms(deadline - now);
	return ms == 0 ? 1u : ms;
}

int peer_may_block(uint64_t now, const peer_run *r) {
	if (now >= r->end_tick) {
		return 0;
	}
	return r->end_tick - now >= (uint64_t)PEER_BLOCK_GUARD_S * PEER_TICKS_PER_S;
}

uint32_t peer_over_ms(uint64_t now, const peer_run *r) {
	return now <= r->end_tick ? 0u : peer_ticks_to_ms(now - r->end_tick);
}

/* ---------------------------------------------------------------------------------------------
 * messages */

uint32_t peer_gid_hash(const char *gid) {
	uint32_t h = 2166136261u;
	while (*gid != '\0') {
		h ^= (uint8_t)*gid++;
		h *= 16777619u;
	}
	return h;
}

static void put32(uint8_t *p, uint32_t v) {
	p[0] = (uint8_t)v;
	p[1] = (uint8_t)(v >> 8);
	p[2] = (uint8_t)(v >> 16);
	p[3] = (uint8_t)(v >> 24);
}

static uint32_t get32(const uint8_t *p) {
	return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static uint8_t fill_byte(uint32_t seq, size_t i) {
	return (uint8_t)(seq * 31u + (uint32_t)i * 7u + 0x5Au);
}

int peer_msg_build(uint8_t *buf, size_t cap, uint32_t gid_hash, uint32_t seq, uint8_t type, size_t size) {
	size_t i;
	if (buf == NULL || size < PEER_MSG_MIN || size > PEER_MSG_MAX || cap < size) {
		return -1;
	}
	memcpy(buf, "MCPP", 4);
	put32(buf + 4, gid_hash);
	put32(buf + 8, seq);
	buf[12] = type;
	buf[13] = 0;
	buf[14] = (uint8_t)size;
	buf[15] = (uint8_t)(size >> 8);
	for (i = PEER_MSG_HDR; i < size; i++) {
		buf[i] = fill_byte(seq, i);
	}
	return (int)size;
}

int peer_msg_check(const uint8_t *buf, size_t len, uint32_t gid_hash, uint32_t *seq, uint8_t *type) {
	size_t i, want;
	uint32_t sq;
	if (len < PEER_MSG_HDR) {
		return PEER_MC_SHORT;
	}
	if (memcmp(buf, "MCPP", 4) != 0) {
		return PEER_MC_MAGIC;
	}
	if (get32(buf + 4) != gid_hash) {
		return PEER_MC_GID;
	}
	want = (size_t)buf[14] | ((size_t)buf[15] << 8);
	if (want != len || want > PEER_MSG_MAX || buf[13] != 0 || buf[12] > PEER_MSG_BYE) {
		return PEER_MC_LEN;
	}
	sq = get32(buf + 8);
	for (i = PEER_MSG_HDR; i < len; i++) {
		if (buf[i] != fill_byte(sq, i)) {
			return PEER_MC_FILL;
		}
	}
	if (seq != NULL) {
		*seq = sq;
	}
	if (type != NULL) {
		*type = buf[12];
	}
	return PEER_MC_OK;
}

int peer_msg_frame_len(const uint8_t *buf, size_t have) {
	size_t n;
	if (have < PEER_MSG_HDR) {
		return 0;
	}
	if (memcmp(buf, "MCPP", 4) != 0) {
		return -1;
	}
	n = (size_t)buf[14] | ((size_t)buf[15] << 8);
	if (n < PEER_MSG_MIN || n > PEER_MSG_MAX) {
		return -1;
	}
	return (int)n;
}

/* ---------------------------------------------------------------------------------------------
 * counters and the verdict */

void peer_rtt_init(peer_rtt *r) {
	memset(r, 0, sizeof(*r));
}

void peer_rtt_add(peer_rtt *r, uint32_t us) {
	if (r->n == 0 || us < r->min_us) {
		r->min_us = us;
	}
	if (us > r->max_us) {
		r->max_us = us;
	}
	r->sum_us += us;
	r->n++;
}

uint32_t peer_rtt_avg(const peer_rtt *r) {
	return r->n == 0 ? 0u : (uint32_t)(r->sum_us / r->n);
}

void peer_stats_init(peer_stats *s) {
	memset(s, 0, sizeof(*s));
	peer_rtt_init(&s->rtt);
}

int peer_host_take(peer_stats *s, uint32_t *byed, unsigned src, uint8_t type) {
	if (type == PEER_MSG_BYE) {
		if (src < 32u && !(*byed & (1u << src))) {
			*byed |= 1u << src;
			s->byes++;
		}
		return 0;
	}
	s->recv++;
	return 1;
}

const char *peer_verdict_name(int v) {
	switch (v) {
	case PEER_V_PASS: return "PASS";
	case PEER_V_FAIL: return "FAIL";
	case PEER_V_MISSED: return "MISSED";
	case PEER_V_ENDED: return "ENDED";
	default: return "FAIL";
	}
}

int peer_verdict(const peer_run *r, const peer_stats *s, int tick_state, int hit_end, const char **reason) {
	const char *dummy;
	if (reason == NULL) {
		reason = &dummy;
	}
	if (tick_state == PEER_T_REBOOTED) {
		*reason = "start missed: console restarted after the fit";
		return PEER_V_MISSED;
	}
	if (tick_state == PEER_T_MISSED) {
		*reason = "start missed: later than start tick plus 60 s";
		return PEER_V_MISSED;
	}
	if (s->quit) {
		*reason = "the app was closed";
		return PEER_V_FAIL;
	}
	if (s->init_failed) {
		*reason = "local wireless could not start (udsInit); the release did not free the radio";
		return PEER_V_FAIL;
	}
	if (s->bad > 0) {
		*reason = "a message was bad";
		return PEER_V_FAIL;
	}
	if (s->errors > 0) {
		*reason = "a call failed";
		return PEER_V_FAIL;
	}
	if (!s->connected) {
		if (hit_end) {
			*reason = "ended before connected";
			return PEER_V_ENDED;
		}
		*reason = r->role == PEER_ROLE_HOST ? "could not start" : "no host found within the scan limit";
		return PEER_V_FAIL;
	}
	if (s->script_done) {
		if (r->role == PEER_ROLE_HOST && s->joins_seen < r->joins) {
			*reason = "fewer joins than expected";
			return PEER_V_FAIL;
		}
		if (r->role == PEER_ROLE_JOIN) {
			uint32_t k;
			int echo = 0;
			if (s->steps_done != r->n_steps) {
				*reason = "script steps not all done";
				return PEER_V_FAIL;
			}
			for (k = 0; k < r->n_steps; k++) {
				echo |= r->steps[k].kind == PEER_STEP_ECHO;
			}
			if (echo && s->recv == 0) {
				*reason = "no echo came back";
				return PEER_V_FAIL;
			}
		}
		*reason = "script done";
		return PEER_V_PASS;
	}
	if (hit_end) {
		if (r->role == PEER_ROLE_HOST && s->joins_seen < r->joins) {
			*reason = "fewer joins than expected";
			return PEER_V_FAIL;
		}
		*reason = "ended before the script finished";
		return PEER_V_ENDED;
	}
	*reason = "stopped early";
	return PEER_V_FAIL;
}

/* ---------------------------------------------------------------------------------------------
 * evidence lines */

void peer_jw_begin(peer_jw *w, char *buf, size_t cap) {
	w->buf = buf;
	w->cap = cap > PEER_EV_LINE_MAX ? PEER_EV_LINE_MAX : cap;
	w->len = 0;
	w->err = 0;
	w->first = 1;
	if (w->cap < 4) {
		w->err = 1;
		return;
	}
	buf[w->len++] = '{';
}

static void jw_raw(peer_jw *w, const char *s) {
	size_t n = strlen(s);
	if (w->err || w->len + n + 3 > w->cap) {   /* keep room for the closing "}\n" and a NUL */
		w->err = 1;
		return;
	}
	memcpy(w->buf + w->len, s, n);
	w->len += n;
}

static void jw_chr(peer_jw *w, char ch) {
	char t[2];
	t[0] = ch;
	t[1] = '\0';
	jw_raw(w, t);
}

static void jw_key(peer_jw *w, const char *key) {
	if (!w->first) {
		jw_chr(w, ',');
	}
	w->first = 0;
	jw_chr(w, '"');
	jw_raw(w, key);
	jw_raw(w, "\":");
}

void peer_jw_str(peer_jw *w, const char *key, const char *val) {
	static const char hex[] = "0123456789abcdef";
	jw_key(w, key);
	jw_chr(w, '"');
	for (; *val != '\0'; val++) {
		unsigned char ch = (unsigned char)*val;
		if (ch == '"' || ch == '\\') {
			jw_chr(w, '\\');
			jw_chr(w, (char)ch);
		} else if (ch < 0x20u || ch >= 0x7Fu) {
			jw_raw(w, "\\u00");
			jw_chr(w, hex[ch >> 4]);
			jw_chr(w, hex[ch & 15u]);
		} else {
			jw_chr(w, (char)ch);
		}
	}
	jw_chr(w, '"');
}

void peer_jw_u(peer_jw *w, const char *key, uint64_t val) {
	char t[21];
	size_t i = sizeof(t) - 1;
	t[i] = '\0';
	do {
		t[--i] = (char)('0' + (int)(val % 10u));
		val /= 10u;
	} while (val != 0);
	jw_key(w, key);
	jw_raw(w, t + i);
}

void peer_jw_hex(peer_jw *w, const char *key, uint32_t val) {
	static const char hex[] = "0123456789abcdef";
	char t[11];
	int i;
	t[0] = '0';
	t[1] = 'x';
	for (i = 0; i < 8; i++) {
		t[2 + i] = hex[(val >> (28 - 4 * i)) & 15u];
	}
	t[10] = '\0';
	peer_jw_str(w, key, t);
}

int peer_jw_end(peer_jw *w) {
	if (w->err || w->len + 3 > w->cap) {
		return -1;
	}
	w->buf[w->len++] = '}';
	w->buf[w->len++] = '\n';
	w->buf[w->len] = '\0';
	return (int)w->len;
}

void peer_ev_init(peer_ev *e) {
	memset(e, 0, sizeof(*e));
}

int peer_ev_admit(peer_ev *e, size_t len, int is_final) {
	uint32_t limit = is_final ? PEER_EV_FILE_MAX : PEER_EV_FILE_MAX - PEER_EV_RESERVE;
	if (e->closed || len == 0 || len > PEER_EV_LINE_MAX || (size_t)e->total + len > limit) {
		e->dropped++;
		return 0;
	}
	e->total += (uint32_t)len;
	e->lines++;
	if (is_final) {
		e->closed = 1;
	}
	return 1;
}

void peer_ev_refuse(peer_ev *e) {
	e->dropped++;
}

static const char *role_name(const peer_run *r) {
	return r->role == PEER_ROLE_HOST ? "host" : "join";
}

static void common(peer_jw *w, const char *ev, const peer_run *r, uint64_t tick) {
	peer_jw_str(w, "ev", ev);
	peer_jw_str(w, "gid", r->gid);
	peer_jw_str(w, "role", role_name(r));
	peer_jw_u(w, "tick", tick);
}

int peer_fmt_start(char *buf, size_t cap, const peer_run *r, uint64_t tick, uint32_t gid_hash) {
	peer_jw w;
	peer_jw_begin(&w, buf, cap);
	common(&w, "start", r, tick);
	peer_jw_str(&w, "transport", r->transport == PEER_TR_SOCK ? "sock" : "uds");
	peer_jw_u(&w, "fit_tick", r->fit_tick);
	peer_jw_u(&w, "start_tick", r->start_tick);
	peer_jw_u(&w, "end_tick", r->end_tick);
	peer_jw_u(&w, "steps", r->n_steps);
	peer_jw_u(&w, "gid_hash", gid_hash);
	return peer_jw_end(&w);
}

int peer_fmt_event(char *buf, size_t cap, const peer_run *r, uint64_t tick, const char *ev, uint32_t n) {
	peer_jw w;
	peer_jw_begin(&w, buf, cap);
	common(&w, ev, r, tick);
	peer_jw_u(&w, "n", n);
	return peer_jw_end(&w);
}

int peer_fmt_timed(char *buf, size_t cap, const peer_run *r, uint64_t tick, const char *ev, uint32_t n, uint32_t ms) {
	peer_jw w;
	peer_jw_begin(&w, buf, cap);
	common(&w, ev, r, tick);
	peer_jw_u(&w, "n", n);
	peer_jw_u(&w, "ms", ms);
	return peer_jw_end(&w);
}

int peer_fmt_closed(char *buf, size_t cap, const peer_run *r, uint64_t tick, const char *what, uint32_t over_ms) {
	peer_jw w;
	peer_jw_begin(&w, buf, cap);
	common(&w, "closed", r, tick);
	peer_jw_str(&w, "what", what);
	peer_jw_u(&w, "over_ms", over_ms);
	return peer_jw_end(&w);
}

int peer_fmt_err(char *buf, size_t cap, const peer_run *r, uint64_t tick, const char *what, uint32_t rc) {
	peer_jw w;
	peer_jw_begin(&w, buf, cap);
	common(&w, "err", r, tick);
	peer_jw_str(&w, "what", what);
	peer_jw_hex(&w, "rc", rc);
	return peer_jw_end(&w);
}

int peer_fmt_summary(char *buf, size_t cap, const peer_run *r, uint64_t tick, const peer_stats *s, const peer_ev *e) {
	peer_jw w;
	peer_jw_begin(&w, buf, cap);
	common(&w, "summary", r, tick);
	peer_jw_u(&w, "sent", s->sent);
	peer_jw_u(&w, "recv", s->recv);
	peer_jw_u(&w, "bad", s->bad);
	peer_jw_u(&w, "lost", s->lost);
	peer_jw_u(&w, "errors", s->errors);
	peer_jw_u(&w, "steps_done", s->steps_done);
	peer_jw_u(&w, "joins_seen", s->joins_seen);
	peer_jw_u(&w, "byes", s->byes);
	peer_jw_u(&w, "rtt_n", s->rtt.n);
	peer_jw_u(&w, "rtt_min_us", s->rtt.min_us);
	peer_jw_u(&w, "rtt_avg_us", peer_rtt_avg(&s->rtt));
	peer_jw_u(&w, "rtt_max_us", s->rtt.max_us);
	peer_jw_u(&w, "ev_lines", e->lines);
	peer_jw_u(&w, "ev_dropped", e->dropped);
	return peer_jw_end(&w);
}

int peer_fmt_verdict(char *buf, size_t cap, const peer_run *r, uint64_t tick, int verdict, const char *reason) {
	peer_jw w;
	peer_jw_begin(&w, buf, cap);
	common(&w, "verdict", r, tick);
	peer_jw_str(&w, "result", peer_verdict_name(verdict));
	peer_jw_str(&w, "reason", reason);
	return peer_jw_end(&w);
}

int peer_fmt_badrun(char *buf, size_t cap, uint64_t tick, const char *reason) {
	peer_jw w;
	peer_jw_begin(&w, buf, cap);
	peer_jw_str(&w, "ev", "verdict");
	peer_jw_u(&w, "tick", tick);
	peer_jw_str(&w, "result", "MISSED");
	peer_jw_str(&w, "reason", reason);
	return peer_jw_end(&w);
}

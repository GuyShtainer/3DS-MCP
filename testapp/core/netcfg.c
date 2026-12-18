/* See netcfg.h. Host-tested by test_netcfg.c. */
#include "netcfg.h"

#include <string.h>

static void set_err(char *err, size_t cap, const char *msg) {
	size_t n;
	if (err == NULL || cap == 0u) {
		return;
	}
	n = strlen(msg);
	if (n >= cap) {
		n = cap - 1u;
	}
	memcpy(err, msg, n);
	err[n] = '\0';
}

static int is_hex(char c) {
	return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F');
}

static int name_ok(const char *s, size_t n) {
	size_t i;
	if (n == 0u || n >= NETCFG_NAME_MAX) {
		return 0;
	}
	for (i = 0; i < n; i++) {
		char c = s[i];
		if (!((c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_' || c == '-')) {
			return 0;
		}
	}
	return 1;
}

/* value is "<host>:<port>"; the port is the part after the last ':' */
static int parse_service(const char *name, size_t nlen, const char *val, size_t vlen, netcfg_svc *out) {
	size_t colon = vlen, i, hlen;
	unsigned long port = 0;
	for (i = 0; i < vlen; i++) {
		if (val[i] == ':') {
			colon = i;
		}
	}
	hlen = colon;
	if (hlen == 0u || hlen >= NETCFG_HOST_MAX || colon + 1u >= vlen || vlen - colon - 1u > 5u) {
		return -1;
	}
	for (i = 0; i < hlen; i++) {
		if (val[i] <= ' ' || val[i] > '~') {
			return -1;
		}
	}
	for (i = colon + 1u; i < vlen; i++) {
		if (val[i] < '0' || val[i] > '9') {
			return -1;
		}
		port = port * 10u + (unsigned long)(val[i] - '0');
	}
	if (port == 0u || port > 65535u) {
		return -1;
	}
	memset(out, 0, sizeof(*out));
	memcpy(out->name, name, nlen);
	memcpy(out->host, val, hlen);
	out->port = (uint16_t)port;
	return 0;
}

static int parse_line(const char *ln, size_t n, netcfg *out, char *err, size_t errcap) {
	size_t eq = n, i;
	const char *val;
	size_t vlen;
	int has_colon = 0;
	for (i = 0; i < n; i++) {
		if (ln[i] == '=') {
			eq = i;
			break;
		}
	}
	if (eq == n) {
		set_err(err, errcap, "line without '='");
		return -1;
	}
	val = ln + eq + 1u;
	vlen = n - eq - 1u;
	if (eq == 5u && memcmp(ln, "nonce", 5) == 0) {
		if (vlen != NETCFG_NONCE_LEN) {
			set_err(err, errcap, "nonce is not 32 hex digits");
			return -1;
		}
		for (i = 0; i < vlen; i++) {
			if (!is_hex(val[i])) {
				set_err(err, errcap, "nonce is not 32 hex digits");
				return -1;
			}
		}
		memcpy(out->nonce, val, vlen);
		out->nonce[vlen] = '\0';
		out->has_nonce = 1;
		return 0;
	}
	for (i = 0; i < vlen; i++) {
		if (val[i] == ':') {
			has_colon = 1;
		}
	}
	if (!has_colon) {
		return 0;   /* an unknown key: ignored */
	}
	if (!name_ok(ln, eq)) {
		set_err(err, errcap, "bad service name");
		return -1;
	}
	if (out->n >= NETCFG_SVC_MAX) {
		set_err(err, errcap, "too many services");
		return -1;
	}
	for (i = 0; i < out->n; i++) {
		if (strlen(out->svc[i].name) == eq && memcmp(out->svc[i].name, ln, eq) == 0) {
			set_err(err, errcap, "service listed twice");
			return -1;
		}
	}
	if (parse_service(ln, eq, val, vlen, &out->svc[out->n]) != 0) {
		set_err(err, errcap, "bad host or port");
		return -1;
	}
	out->n++;
	return 0;
}

int netcfg_parse(const char *buf, size_t len, netcfg *out, char *err, size_t errcap) {
	size_t pos = 0;
	memset(out, 0, sizeof(*out));
	if (err != NULL && errcap > 0u) {
		err[0] = '\0';
	}
	while (pos < len) {
		size_t end = pos, n;
		while (end < len && buf[end] != '\n') {
			end++;
		}
		n = end - pos;
		if (n > 0u && buf[pos + n - 1u] == '\r') {
			n--;
		}
		if (n > NETCFG_LINE_MAX) {
			set_err(err, errcap, "line too long");
			return -1;
		}
		if (n > 0u && buf[pos] != '#' && parse_line(buf + pos, n, out, err, errcap) != 0) {
			return -1;
		}
		pos = end + 1u;
	}
	return 0;
}

const netcfg_svc *netcfg_find(const netcfg *c, const char *name) {
	unsigned i;
	for (i = 0; i < c->n; i++) {
		if (strcmp(c->svc[i].name, name) == 0) {
			return &c->svc[i];
		}
	}
	return NULL;
}

/* Appends s (text field, sanitised) at out[*pos]; returns 0 when it does not fit within lim. */
static int put_text(char *out, size_t *pos, size_t lim, const char *s) {
	for (; *s != '\0'; s++) {
		char c = *s;
		if (*pos >= lim) {
			return 0;
		}
		out[(*pos)++] = (c == ',' || c == '"' || c == '\r' || c == '\n') ? '_' : c;
	}
	return 1;
}

static int put_char(char *out, size_t *pos, size_t lim, char c) {
	if (*pos >= lim) {
		return 0;
	}
	out[(*pos)++] = c;
	return 1;
}

static int put_u32(char *out, size_t *pos, size_t lim, uint32_t v) {
	char tmp[10];
	size_t n = 0;
	do {
		tmp[n++] = (char)('0' + (v % 10u));
		v /= 10u;
	} while (v != 0u);
	while (n > 0u) {
		if (!put_char(out, pos, lim, tmp[--n])) {
			return 0;
		}
	}
	return 1;
}

size_t netcfg_csv_row(char *out, size_t cap, uint32_t t_ms, const char *service, const char *op, const char *result,
	int status, uint32_t bytes, uint32_t elapsed_ms) {
	size_t pos = 0, lim;
	if (cap < 2u) {
		return 0;
	}
	lim = cap - 1u;   /* room for the NUL */
	if (!put_u32(out, &pos, lim, t_ms) || !put_char(out, &pos, lim, ',') || !put_text(out, &pos, lim, service) ||
		!put_char(out, &pos, lim, ',') || !put_text(out, &pos, lim, op) || !put_char(out, &pos, lim, ',') ||
		!put_text(out, &pos, lim, result) || !put_char(out, &pos, lim, ',')) {
		return 0;
	}
	if (status < 0) {
		if (!put_char(out, &pos, lim, '-')) {
			return 0;
		}
		if (!put_u32(out, &pos, lim, (uint32_t)0u - (uint32_t)status)) {
			return 0;
		}
	} else if (!put_u32(out, &pos, lim, (uint32_t)status)) {
		return 0;
	}
	if (!put_char(out, &pos, lim, ',') || !put_u32(out, &pos, lim, bytes) || !put_char(out, &pos, lim, ',') ||
		!put_u32(out, &pos, lim, elapsed_ms) || !put_char(out, &pos, lim, '\n')) {
		return 0;
	}
	out[pos] = '\0';
	return pos;
}

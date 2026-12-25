/* SPDX-License-Identifier: GPL-3.0-or-later */
#include "mcpprobe_wire.h"

#include <string.h>

#include "mcpprobe_abi.h"
#include "mcpprobe_crc.h"
#include "mcpprobe_feed.h"
#include "mcpprobe_override.h"
#include "mcpprobe_sense.h"

uint32_t mcpprobe_get_u32(const uint8_t *p)
{
	return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}
uint16_t mcpprobe_get_u16(const uint8_t *p)
{
	return (uint16_t)(p[0] | (p[1] << 8));
}
void mcpprobe_put_u32(uint8_t *p, uint32_t v)
{
	p[0] = (uint8_t)v;
	p[1] = (uint8_t)(v >> 8);
	p[2] = (uint8_t)(v >> 16);
	p[3] = (uint8_t)(v >> 24);
}
void mcpprobe_put_u16(uint8_t *p, uint16_t v)
{
	p[0] = (uint8_t)v;
	p[1] = (uint8_t)(v >> 8);
}

/* ---- names ---- */

/* exactly 8 lower-case hex digits at p; 1 and *v set, or 0 */
static int hex8(const char *p, uint32_t *v)
{
	uint32_t r = 0;
	int i;
	for (i = 0; i < 8; i++) {
		char c = p[i];
		uint32_t d;
		if (c >= '0' && c <= '9') {
			d = (uint32_t)(c - '0');
		} else if (c >= 'a' && c <= 'f') {
			d = (uint32_t)(c - 'a') + 10u;
		} else {
			return 0; /* includes NUL: a short name stops here */
		}
		r = (r << 4) | d;
	}
	*v = r;
	return 1;
}

static int has_prefix(const char *s, const char *prefix)
{
	while (*prefix != '\0') {
		if (*s++ != *prefix++) {
			return 0;
		}
	}
	return 1;
}

int mcpprobe_name_parse(const char *name, mcpprobe_name *out)
{
	mcpprobe_name n;
	size_t len = 0;
	memset(&n, 0, sizeof n);
	n.kind = MCPPROBE_NAME_FOREIGN;
	while (len <= MCPPROBE_NAME_MAX && name[len] != '\0') {
		len++;
	}
	if (len == 8 && memcmp(name, "boot.txt", 8) == 0) {
		n.kind = MCPPROBE_NAME_BOOT;
	} else if (len == 25 && (has_prefix(name, "req-") || has_prefix(name, "rsp-")) && name[12] == '-' &&
	           hex8(name + 4, &n.session) && hex8(name + 13, &n.seq)) {
		if (name[0] == 'r' && name[1] == 'e' && memcmp(name + 21, ".bin", 4) == 0) {
			n.kind = MCPPROBE_NAME_REQ;
		} else if (name[1] == 's' && memcmp(name + 21, ".bin", 4) == 0) {
			n.kind = MCPPROBE_NAME_RSP;
		} else if (name[1] == 's' && memcmp(name + 21, ".tmp", 4) == 0) {
			n.kind = MCPPROBE_NAME_TMP;
		}
	} else if (len == 25 && (has_prefix(name, "scr-") || has_prefix(name, "rec-") || has_prefix(name, "mic-") ||
	                         has_prefix(name, "cam-")) && name[12] == '-' &&
	           hex8(name + 4, &n.session) && hex8(name + 13, &n.seq) && memcmp(name + 21, ".bin", 4) == 0) {
		n.kind = name[0] == 's' ? MCPPROBE_NAME_SCR : name[0] == 'r' ? MCPPROBE_NAME_REC
		       : name[0] == 'm' ? MCPPROBE_NAME_MIC : MCPPROBE_NAME_CAM;
	} else if (len == 38 && has_prefix(name, "go-") && name[11] == '-' && name[20] == '-' && name[29] == '-' &&
	           hex8(name + 3, &n.session) && hex8(name + 12, &n.seq) && hex8(name + 21, &n.exp) &&
	           hex8(name + 30, &n.crc)) {
		n.kind = MCPPROBE_NAME_GO;
	}
	if (n.kind == MCPPROBE_NAME_FOREIGN) {
		memset(&n, 0, sizeof n);
	}
	*out = n;
	return n.kind;
}

static void put_hex8(char *p, uint32_t v)
{
	static const char digits[] = "0123456789abcdef";
	int i;
	for (i = 7; i >= 0; i--) {
		p[i] = digits[v & 0xFu];
		v >>= 4;
	}
}

int mcpprobe_name_format(char *out, size_t cap, int kind, uint32_t session, uint32_t seq, uint32_t exp, uint32_t crc)
{
	size_t len;
	switch (kind) {
	case MCPPROBE_NAME_REQ:
	case MCPPROBE_NAME_RSP:
	case MCPPROBE_NAME_TMP:
		len = 25;
		if (cap < len + 1) {
			return -1;
		}
		memcpy(out, kind == MCPPROBE_NAME_REQ ? "req-" : "rsp-", 4);
		put_hex8(out + 4, session);
		out[12] = '-';
		put_hex8(out + 13, seq);
		memcpy(out + 21, kind == MCPPROBE_NAME_TMP ? ".tmp" : ".bin", 4);
		break;
	case MCPPROBE_NAME_SCR:
	case MCPPROBE_NAME_REC:
	case MCPPROBE_NAME_MIC:
	case MCPPROBE_NAME_CAM:
		len = 25;
		if (cap < len + 1) {
			return -1;
		}
		memcpy(out, kind == MCPPROBE_NAME_SCR ? "scr-" : kind == MCPPROBE_NAME_REC ? "rec-" : kind == MCPPROBE_NAME_MIC ? "mic-" : "cam-", 4);
		put_hex8(out + 4, session);
		out[12] = '-';
		put_hex8(out + 13, seq);
		memcpy(out + 21, ".bin", 4);
		break;
	case MCPPROBE_NAME_GO:
		len = 38;
		if (cap < len + 1) {
			return -1;
		}
		memcpy(out, "go-", 3);
		put_hex8(out + 3, session);
		out[11] = '-';
		put_hex8(out + 12, seq);
		out[20] = '-';
		put_hex8(out + 21, exp);
		out[29] = '-';
		put_hex8(out + 30, crc);
		break;
	case MCPPROBE_NAME_BOOT:
		len = 8;
		if (cap < len + 1) {
			return -1;
		}
		memcpy(out, "boot.txt", 8);
		break;
	default:
		return -1;
	}
	out[len] = '\0';
	return (int)len;
}

/* ---- the request ---- */

int mcpprobe_req_parse(const uint8_t *buf, size_t len, mcpprobe_req *out)
{
	mcpprobe_req r;
	size_t i;
	if (len != MCPPROBE_REQ_BYTES) {
		return MCPPROBE_REQ_E_SIZE;
	}
	if (memcmp(buf, "MCPQ", 4) != 0) {
		return MCPPROBE_REQ_E_MAGIC;
	}
	if (buf[4] != 1) {
		return MCPPROBE_REQ_E_VERSION;
	}
	if (buf[5] > MCPPROBE_CMD_FEED) { /* cmd 5 is ABI 1.1, cmds 6 to 9 ABI 1.2, 10 to 12 ABI 1.3, 13 ABI 1.4, 14 ABI 1.5; an older app (and a server that checks the hello's minor) never sees them */
		return MCPPROBE_REQ_E_CMD;
	}
	for (i = 0x18; i < 0x3C; i++) {
		if (buf[i] != 0 && (buf[5] != MCPPROBE_CMD_OVERRIDE || i >= 0x34)) { /* only an override carries field bytes */
			return MCPPROBE_REQ_E_PAD;
		}
	}
	r.crc = mcpprobe_get_u32(buf + 0x3C);
	if (mcpprobe_crc32(0, buf, 0x3C) != r.crc) {
		return MCPPROBE_REQ_E_CRC;
	}
	r.cmd = buf[5];
	r.screen = buf[6];
	r.eye = buf[7];
	r.nonce = mcpprobe_get_u32(buf + 0x08);
	r.session = mcpprobe_get_u32(buf + 0x0C);
	r.seq = mcpprobe_get_u32(buf + 0x10);
	r.arg = mcpprobe_get_u32(buf + 0x14);
	memcpy(r.fields, buf + 0x18, sizeof r.fields);
	if (r.session == 0 || r.seq == 0) {
		return MCPPROBE_REQ_E_FIELD;
	}
	if (r.cmd == MCPPROBE_CMD_HELLO && r.nonce != 0) { /* the nonce of a hello is 0: the server does not know it yet */
		return MCPPROBE_REQ_E_FIELD;
	}
	if (r.cmd != MCPPROBE_CMD_FRAME && (r.screen != 0 || r.eye != 0)) {
		return MCPPROBE_REQ_E_FIELD;
	}
	if (r.cmd == MCPPROBE_CMD_HUSH) {
		if (r.arg < 1 || r.arg > MCPPROBE_HUSH_MAX_S) {
			return MCPPROBE_REQ_E_FIELD;
		}
	} else if (r.cmd == MCPPROBE_CMD_IDLE) {
		if (r.arg > 1) {
			return MCPPROBE_REQ_E_FIELD;
		}
	} else if (r.cmd == MCPPROBE_CMD_SCRIPT || r.cmd == MCPPROBE_CMD_RECORD) {
		if (r.arg < 1 || r.arg > MCPPROBE_SCR_MAX_FRAMES) {
			return MCPPROBE_REQ_E_FIELD;
		}
	} else if (r.cmd == MCPPROBE_CMD_DUMP_FRAMES || r.cmd == MCPPROBE_CMD_DUMP_TOUCHES) {
		if (r.arg > MCPPROBE_DUMP_MAX_ARG) { /* 0 is the whole ring; a bigger n than the ring holds is clamped by the helper */
			return MCPPROBE_REQ_E_FIELD;
		}
	} else if (r.cmd == MCPPROBE_CMD_HASH_SCREENS) {
		if (r.arg > 1) {
			return MCPPROBE_REQ_E_FIELD;
		}
	} else if (r.cmd == MCPPROBE_CMD_SENSE) {
		if (!mcpprobe_sense_arg_ok(r.arg)) {
			return MCPPROBE_REQ_E_FIELD;
		}
	} else if (r.cmd == MCPPROBE_CMD_FEED) { /* a known kind; a size that does not fit is answered by its status */
		if ((r.arg >> MCPPROBE_FEED_KIND_SHIFT) != MCPPROBE_FEED_MIC && (r.arg >> MCPPROBE_FEED_KIND_SHIFT) != MCPPROBE_FEED_CAM) {
			return MCPPROBE_REQ_E_FIELD;
		}
	} else if (r.cmd == MCPPROBE_CMD_SOUND) {
		if ((r.arg & 0xFFFFu) > MCPPROBE_SND_SECONDS_MAX || (r.arg >> 16) > 2u) { /* seconds 0..600, mode 0..2, no other bit */
			return MCPPROBE_REQ_E_FIELD;
		}
	} else if (r.arg != 0) {
		return MCPPROBE_REQ_E_FIELD;
	}
	*out = r;
	return MCPPROBE_REQ_OK;
}

void mcpprobe_req_build(uint8_t out[64], mcpprobe_req *r)
{
	memset(out, 0, MCPPROBE_REQ_BYTES);
	memcpy(out, "MCPQ", 4);
	out[4] = 1;
	out[5] = r->cmd;
	out[6] = r->screen;
	out[7] = r->eye;
	mcpprobe_put_u32(out + 0x08, r->nonce);
	mcpprobe_put_u32(out + 0x0C, r->session);
	mcpprobe_put_u32(out + 0x10, r->seq);
	mcpprobe_put_u32(out + 0x14, r->arg);
	if (r->cmd == MCPPROBE_CMD_OVERRIDE) { /* the only command with field bytes */
		memcpy(out + 0x18, r->fields, sizeof r->fields);
	}
	r->crc = mcpprobe_crc32(0, out, 0x3C);
	mcpprobe_put_u32(out + 0x3C, r->crc);
}

/* ---- the response ---- */

void mcpprobe_resp_hdr_put(uint8_t out[32], const mcpprobe_resp_hdr *h)
{
	memcpy(out, "MCPR", 4);
	out[4] = h->version;
	out[5] = h->cmd;
	mcpprobe_put_u16(out + 6, h->result);
	mcpprobe_put_u32(out + 0x08, h->nonce);
	mcpprobe_put_u32(out + 0x0C, h->session);
	mcpprobe_put_u32(out + 0x10, h->seq);
	mcpprobe_put_u32(out + 0x14, h->payload_bytes);
	mcpprobe_put_u32(out + 0x18, h->payload_crc);
	mcpprobe_put_u32(out + 0x1C, h->app_ms);
}

int mcpprobe_resp_check(const uint8_t *file, size_t len, mcpprobe_resp_hdr *h)
{
	mcpprobe_resp_hdr r;
	if (len < MCPPROBE_RESP_HDR_BYTES || memcmp(file, "MCPR", 4) != 0 || file[4] != 1) {
		return -1;
	}
	r.version = file[4];
	r.cmd = file[5];
	r.result = mcpprobe_get_u16(file + 6);
	r.nonce = mcpprobe_get_u32(file + 0x08);
	r.session = mcpprobe_get_u32(file + 0x0C);
	r.seq = mcpprobe_get_u32(file + 0x10);
	r.payload_bytes = mcpprobe_get_u32(file + 0x14);
	r.payload_crc = mcpprobe_get_u32(file + 0x18);
	r.app_ms = mcpprobe_get_u32(file + 0x1C);
	if (r.payload_bytes != len - MCPPROBE_RESP_HDR_BYTES ||
	    mcpprobe_crc32(0, file + MCPPROBE_RESP_HDR_BYTES, len - MCPPROBE_RESP_HDR_BYTES) != r.payload_crc) {
		return -1;
	}
	*h = r;
	return 0;
}

/* ---- paths ---- */

int mcpprobe_proc8_valid(const char *s)
{
	size_t i;
	for (i = 0; i < 9; i++) {
		char c = s[i];
		if (c == '\0') {
			return i >= 1;
		}
		if (i == 8) {
			return 0;
		}
		if (!((c >= '0' && c <= '9') || (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || c == '_' || c == '-')) {
			return 0;
		}
	}
	return 0;
}

int mcpprobe_proc8_from(const char *proc_name, char out[9])
{
	size_t i;
	if (proc_name == NULL) {
		return -1;
	}
	for (i = 0; i < 8 && proc_name[i] != '\0'; i++) {
		out[i] = proc_name[i];
	}
	out[i] = '\0';
	return mcpprobe_proc8_valid(out) ? 0 : -1;
}

int mcpprobe_path_dir(char *out, size_t cap, const char *proc8)
{
	size_t root = strlen(MCPPROBE_ROOT), n;
	if (!mcpprobe_proc8_valid(proc8)) {
		return -1;
	}
	n = strlen(proc8);
	if (cap < root + n + 1) {
		return -1;
	}
	memcpy(out, MCPPROBE_ROOT, root);
	memcpy(out + root, proc8, n + 1);
	return (int)(root + n);
}

int mcpprobe_path_file(char *out, size_t cap, const char *proc8, const char *name)
{
	mcpprobe_name parsed;
	int dir, n;
	if (mcpprobe_name_parse(name, &parsed) == MCPPROBE_NAME_FOREIGN) {
		return -1;
	}
	dir = mcpprobe_path_dir(out, cap, proc8);
	if (dir < 0) {
		return -1;
	}
	n = (int)strlen(name);
	if (cap < (size_t)dir + 1 + (size_t)n + 1) {
		return -1;
	}
	out[dir] = '/';
	memcpy(out + dir + 1, name, (size_t)n + 1);
	return dir + 1 + n;
}

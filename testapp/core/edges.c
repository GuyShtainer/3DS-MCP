#include "edges.h"

#include <string.h>

/* ---- input mask ---- */

static uint32_t bit_if(int cond, uint32_t in) {
	return cond ? (1u << in) : 0u;
}

uint32_t mcp_mask_from_hid(uint32_t k, int cp_x, int cp_y, int cs_x, int cs_y) {
	uint32_t m = 0;
	/* table order: A B X Y L R ZL ZR START SELECT UP DOWN LEFT RIGHT */
	m |= bit_if((k & MCP_HID_A) != 0, 0);
	m |= bit_if((k & MCP_HID_B) != 0, 1);
	m |= bit_if((k & MCP_HID_X) != 0, 2);
	m |= bit_if((k & MCP_HID_Y) != 0, 3);
	m |= bit_if((k & MCP_HID_L) != 0, 4);
	m |= bit_if((k & MCP_HID_R) != 0, 5);
	m |= bit_if((k & MCP_HID_ZL) != 0, 6);
	m |= bit_if((k & MCP_HID_ZR) != 0, 7);
	m |= bit_if((k & MCP_HID_START) != 0, 8);
	m |= bit_if((k & MCP_HID_SELECT) != 0, 9);
	m |= bit_if((k & MCP_HID_DUP) != 0, 10);
	m |= bit_if((k & MCP_HID_DDOWN) != 0, 11);
	m |= bit_if((k & MCP_HID_DLEFT) != 0, 12);
	m |= bit_if((k & MCP_HID_DRIGHT) != 0, 13);
	/* CS_UP CS_DOWN CS_LEFT CS_RIGHT */
	m |= bit_if(cs_y >= MCP_PAD_THRESHOLD, 14);
	m |= bit_if(cs_y <= -MCP_PAD_THRESHOLD, 15);
	m |= bit_if(cs_x <= -MCP_PAD_THRESHOLD, 16);
	m |= bit_if(cs_x >= MCP_PAD_THRESHOLD, 17);
	/* CP_UP CP_DOWN CP_LEFT CP_RIGHT */
	m |= bit_if(cp_y >= MCP_PAD_THRESHOLD, 18);
	m |= bit_if(cp_y <= -MCP_PAD_THRESHOLD, 19);
	m |= bit_if(cp_x <= -MCP_PAD_THRESHOLD, 20);
	m |= bit_if(cp_x >= MCP_PAD_THRESHOLD, 21);
	m |= bit_if((k & MCP_HID_TOUCH) != 0, 22);
	return m;   /* bit 23 (HOME) is never set */
}

/* ---- edges ---- */

void mcp_edge_init(mcp_edge_state *st) {
	if (st == NULL) {
		return;
	}
	memset(st, 0, sizeof(*st));
}

int mcp_edge_update(mcp_edge_state *st, uint32_t mask, mcp_edge *out, size_t max) {
	uint32_t changed;
	uint32_t i;
	size_t n = 0;

	if (st == NULL || (out == NULL && max > 0)) {
		return -1;
	}
	mask &= (1u << MCP_N_INPUTS) - 1u;
	changed = mask ^ st->prev;
	for (i = 0; i < MCP_N_INPUTS; i++) {
		uint32_t down;
		if ((changed & (1u << i)) == 0) {
			continue;
		}
		down = (mask >> i) & 1u;
		if (down) {
			st->presses[i]++;
		} else {
			st->releases[i]++;
		}
		if (n < max) {
			out[n].input = (uint8_t)i;
			out[n].down = (uint8_t)down;
			n++;
		}
	}
	st->prev = mask;
	return (int)n;
}

/* ---- text formatting (no printf: exact, allocation-free) ---- */

typedef struct {
	char *buf;
	size_t cap;
	size_t len;
	int bad;
} out_t;

static void put_ch(out_t *o, char c) {
	if (o->len + 1 >= o->cap) {   /* keep room for the NUL */
		o->bad = 1;
		return;
	}
	o->buf[o->len++] = c;
}

static void put_str(out_t *o, const char *s) {
	size_t i;
	for (i = 0; s[i] != '\0'; i++) {
		put_ch(o, s[i]);
	}
}

static void put_u64(out_t *o, uint64_t v) {
	char tmp[20];
	size_t n = 0;
	do {
		tmp[n++] = (char)('0' + (v % 10u));
		v /= 10u;
	} while (v != 0 && n < sizeof(tmp));
	while (n > 0) {
		put_ch(o, tmp[--n]);
	}
}

static int finish(out_t *o) {
	if (o->bad) {
		return -1;
	}
	o->buf[o->len] = '\0';
	return (int)o->len;
}

static int begin(out_t *o, char *buf, size_t cap) {
	if (buf == NULL || cap < 2) {
		return -1;
	}
	o->buf = buf;
	o->cap = cap;
	o->len = 0;
	o->bad = 0;
	return 0;
}

/* Input names in button-table order; the host test checks them against source/buttons.h. */
static const char *const kNames[MCP_N_INPUTS] = {
	"A", "B", "X", "Y", "L", "R", "ZL", "ZR",
	"START", "SELECT", "UP", "DOWN", "LEFT", "RIGHT",
	"CS_UP", "CS_DOWN", "CS_LEFT", "CS_RIGHT",
	"CP_UP", "CP_DOWN", "CP_LEFT", "CP_RIGHT",
	"TOUCH", "HOME"
};

const char *mcp_input_name(uint32_t input) {
	return input < MCP_N_INPUTS ? kNames[input] : "?";
}

int mcp_fmt_edge(char *buf, size_t cap, uint64_t ms, uint32_t frame, uint32_t input, uint32_t down) {
	out_t o;
	if (begin(&o, buf, cap) != 0 || input >= MCP_N_INPUTS) {
		return -1;
	}
	put_u64(&o, ms);
	put_ch(&o, ',');
	put_u64(&o, frame);
	put_ch(&o, ',');
	put_str(&o, kNames[input]);
	put_ch(&o, ',');
	put_str(&o, down ? "down" : "up");
	put_ch(&o, '\n');
	return finish(&o);
}

/* ---- histogram ---- */

static const uint32_t kEdgesUs[MCP_HIST_BUCKETS - 1u] = {15000u, 17500u, 20000u, 25000u, 33500u, 50000u};

void mcp_hist_init(mcp_hist *h) {
	if (h == NULL) {
		return;
	}
	memset(h, 0, sizeof(*h));
}

void mcp_hist_add(mcp_hist *h, uint32_t dt_us) {
	uint32_t i = 0;
	if (h == NULL) {
		return;
	}
	while (i < MCP_HIST_BUCKETS - 1u && dt_us >= kEdgesUs[i]) {
		i++;
	}
	h->bucket[i]++;
	h->frames++;
	if (dt_us > h->max_us) {
		h->max_us = dt_us;
	}
}

int mcp_fmt_hist(char *buf, size_t cap, uint64_t ms, const mcp_hist *h, const mcp_loss *loss, const char *event) {
	out_t o;
	uint32_t i;
	if (begin(&o, buf, cap) != 0 || h == NULL || loss == NULL) {
		return -1;
	}
	put_u64(&o, ms);
	put_ch(&o, ',');
	put_u64(&o, h->frames);
	for (i = 0; i < MCP_HIST_BUCKETS; i++) {
		put_ch(&o, ',');
		put_u64(&o, h->bucket[i]);
	}
	put_ch(&o, ',');
	put_u64(&o, h->max_us);
	put_ch(&o, ',');
	put_u64(&o, loss->ring_dropped);
	put_ch(&o, ',');
	put_u64(&o, loss->hist_dropped);
	put_ch(&o, ',');
	put_u64(&o, loss->io_errors);
	put_ch(&o, ',');
	put_u64(&o, loss->scan_truncated);
	put_ch(&o, ',');
	put_u64(&o, loss->resumes);
	put_ch(&o, ',');
	put_str(&o, event != NULL ? event : "tick");
	put_ch(&o, '\n');
	return finish(&o);
}

/* ---- ring ---- */

/* The ring index mask needs a power-of-two capacity (compile-time check, valid C99). */
typedef char mcp_ring_cap_is_pow2[((MCP_RING_CAP & (MCP_RING_CAP - 1u)) == 0u) ? 1 : -1];
typedef char mcp_name_fits_buffer[(MCP_SHOT_NAME_LEN < MCP_SHOT_NAME_MAX) ? 1 : -1];

void mcp_ring_init(mcp_ring *r) {
	if (r == NULL) {
		return;
	}
	memset(r, 0, sizeof(*r));
}

uint32_t mcp_ring_count(const mcp_ring *r) {
	return r == NULL ? 0u : (uint32_t)(r->head - r->tail);
}

int mcp_ring_push(mcp_ring *r, const mcp_edge_rec *rec) {
	if (r == NULL || rec == NULL) {
		return -1;
	}
	if (mcp_ring_count(r) >= MCP_RING_CAP) {   /* a count above CAP would be corruption; treat as full */
		r->dropped++;
		return -1;
	}
	r->rec[r->head & (MCP_RING_CAP - 1u)] = *rec;
	r->head++;
	return 0;
}

int mcp_ring_pop(mcp_ring *r, mcp_edge_rec *rec) {
	if (r == NULL || rec == NULL || mcp_ring_count(r) == 0) {
		return -1;
	}
	*rec = r->rec[r->tail & (MCP_RING_CAP - 1u)];
	r->tail++;
	return 0;
}

/* ---- screenshot names ---- */

/* Shape: dddd-dd-dd_dd-dd-dd.ddd_top.bmp. 'd' = ASCII digit; every other character exact. */
static const char kShotShape[] = "dddd-dd-dd_dd-dd-dd.ddd_top.bmp";

int mcp_shot_is_top(const char *name) {
	size_t i;
	if (name == NULL) {
		return 0;
	}
	for (i = 0; i < MCP_SHOT_NAME_LEN; i++) {
		char c = name[i];
		if (c == '\0') {
			return 0;   /* too short */
		}
		if (kShotShape[i] == 'd' ? (c < '0' || c > '9') : c != kShotShape[i]) {
			return 0;
		}
	}
	return name[MCP_SHOT_NAME_LEN] == '\0';   /* and not longer */
}

int mcp_shot_cmp(const char *a, const char *b) {
	if (a == NULL || b == NULL) {
		return (a != NULL) - (b != NULL);
	}
	return strcmp(a, b);
}

int mcp_shot_copy(char *dst, size_t cap, const char *src) {
	size_t n;
	if (dst == NULL || src == NULL || cap == 0) {
		return -1;
	}
	n = strlen(src);
	if (n + 1 > cap) {
		dst[0] = '\0';
		return -1;
	}
	memcpy(dst, src, n + 1);
	return 0;
}

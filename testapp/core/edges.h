/* Pure-C core of 0MCPTEST: input edges, CSV lines, the edge ring, screenshot-name
 * helpers. No libctru; only <stdint.h>, <stddef.h>, <string.h>, so it builds on the host. */
#ifndef MCP_EDGES_H
#define MCP_EDGES_H

#include <stddef.h>
#include <stdint.h>

#define MCP_N_INPUTS 24u          /* size of the button table, see source/buttons.h */
#define MCP_IN_HOME_BIT 23u       /* HOME is never visible to an app; its bit stays 0 */
#define MCP_PAD_RANGE 156         /* circle pad / C-stick full range per axis */
#define MCP_PAD_THRESHOLD 78      /* 50 % of MCP_PAD_RANGE */

/* libctru KEY_* bit positions (hid.h), repeated here so the core needs no libctru. */
#define MCP_HID_A (1u << 0)
#define MCP_HID_B (1u << 1)
#define MCP_HID_SELECT (1u << 2)
#define MCP_HID_START (1u << 3)
#define MCP_HID_DRIGHT (1u << 4)
#define MCP_HID_DLEFT (1u << 5)
#define MCP_HID_DUP (1u << 6)
#define MCP_HID_DDOWN (1u << 7)
#define MCP_HID_R (1u << 8)
#define MCP_HID_L (1u << 9)
#define MCP_HID_X (1u << 10)
#define MCP_HID_Y (1u << 11)
#define MCP_HID_ZL (1u << 14)
#define MCP_HID_ZR (1u << 15)
#define MCP_HID_TOUCH (1u << 20)

/* Build the 24-bit input mask (bit i = input i of the button table). The d-pad comes from
 * the digital bits only; CP_* and CS_* come from the stick positions at the 50 % threshold
 * (y positive = up). */
uint32_t mcp_mask_from_hid(uint32_t hid_keys, int cp_x, int cp_y, int cs_x, int cs_y);

/* ---- edge detection ---- */
typedef struct {
	uint32_t prev;
	uint32_t presses[MCP_N_INPUTS];
	uint32_t releases[MCP_N_INPUTS];
} mcp_edge_state;

typedef struct {
	uint8_t input;   /* index into the button table */
	uint8_t down;    /* 1 = pressed, 0 = released */
} mcp_edge;

void mcp_edge_init(mcp_edge_state *st);
/* Compare `mask` with the previous one, update counters, write up to `max` edges in
 * input order (releases and presses). Returns the number written, or -1 on bad arguments.
 * Edges beyond `max` are still counted. */
int mcp_edge_update(mcp_edge_state *st, uint32_t mask, mcp_edge *out, size_t max);

/* ---- CSV lines (all end in "\n"); return length, or -1 if the buffer is too small ---- */
#define MCP_EDGES_HEADER "ms,frame,input,edge\n"
#define MCP_FRAMES_HEADER \
	"ms,frames,lt15ms,lt17_5ms,lt20ms,lt25ms,lt33_5ms,lt50ms,ge50ms,max_us," \
	"ring_dropped,hist_dropped,io_errors,scan_truncated,resumes,event\n"
const char *mcp_input_name(uint32_t input);   /* "?" if out of range */
int mcp_fmt_edge(char *buf, size_t cap, uint64_t ms, uint32_t frame, uint32_t input, uint32_t down);

/* ---- frame-time histogram ---- */
#define MCP_HIST_BUCKETS 7u
typedef struct {
	uint32_t frames;
	uint32_t bucket[MCP_HIST_BUCKETS];
	uint32_t max_us;
} mcp_hist;

void mcp_hist_init(mcp_hist *h);
void mcp_hist_add(mcp_hist *h, uint32_t dt_us);

/* App-side loss counters, written to every frames.csv row so app-side loss is never booked as IR loss. */
typedef struct {
	uint32_t ring_dropped;    /* edge records refused by a full ring */
	uint32_t hist_dropped;    /* histogram rows refused by a full queue */
	uint32_t io_errors;       /* fwrite / fflush / ferror failures */
	uint32_t scan_truncated;  /* 1 once a screenshot-folder scan hit its entry bound */
	uint32_t resumes;         /* HOME suspend / resume gaps seen */
} mcp_loss;

/* One frames.csv row. `event` is "tick" (NULL means "tick") or "resume" (a marker row after a
 * suspend gap; its histogram is empty) or "shots_missed=<total>" (empty histogram; screenshot names a
 * scan found beyond the one g_shot can hold). It must be a short token without commas or newlines. */
int mcp_fmt_hist(char *buf, size_t cap, uint64_t ms, const mcp_hist *h, const mcp_loss *loss, const char *event);

/* ---- single-producer single-consumer ring of edge records ----
 * Not thread-safe by itself: the caller serialises push/pop (the app uses a LightLock). */
#define MCP_RING_CAP 1024u   /* power of two */
typedef struct {
	uint64_t ms;
	uint32_t frame;
	uint8_t input;
	uint8_t down;
} mcp_edge_rec;

typedef struct {
	mcp_edge_rec rec[MCP_RING_CAP];
	uint32_t head;      /* next write, free-running */
	uint32_t tail;      /* next read, free-running */
	uint32_t dropped;   /* pushes refused because the ring was full */
} mcp_ring;

void mcp_ring_init(mcp_ring *r);
uint32_t mcp_ring_count(const mcp_ring *r);
int mcp_ring_push(mcp_ring *r, const mcp_edge_rec *rec);   /* 0 ok, -1 full or bad arg */
int mcp_ring_pop(mcp_ring *r, mcp_edge_rec *rec);          /* 0 ok, -1 empty or bad arg */

/* ---- screenshot names: YYYY-MM-DD_HH-MM-SS.mmm_top.bmp (31 characters, digits and separators exact) ---- */
#define MCP_SHOT_NAME_MAX 40u   /* size of the destination buffer, NUL included */
#define MCP_SHOT_NAME_LEN 31u
int mcp_shot_is_top(const char *name);                  /* 1 only for that exact shape */
int mcp_shot_cmp(const char *a, const char *b);         /* <0, 0, >0 as strcmp (names sort by time) */
int mcp_shot_copy(char *dst, size_t cap, const char *src); /* 0 ok, -1 if it does not fit */

#endif

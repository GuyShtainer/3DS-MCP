/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe core: the files' wire formats (plan v3 3.2, 4.7, 4.8): file names, the 64-byte request record, the
   32-byte response header, and the path builder. Pure; never reads outside its arguments. */
#ifndef MCPPROBE_WIRE_H
#define MCPPROBE_WIRE_H

#include <stddef.h>
#include <stdint.h>

#define MCPPROBE_ROOT "sdmc:/3ds-mcp/probe/"
#define MCPPROBE_NAME_MAX 40 /* the longest known name (a marker) is 38 characters; buffers hold this + NUL */

/* ---- little-endian helpers ---- */
uint32_t mcpprobe_get_u32(const uint8_t *p);
uint16_t mcpprobe_get_u16(const uint8_t *p);
void mcpprobe_put_u32(uint8_t *p, uint32_t v);
void mcpprobe_put_u16(uint8_t *p, uint16_t v);

/* ---- file names (3.2): req-<s>-<q>.bin, go-<s>-<q>-<exp>-<crc>, rsp-<s>-<q>.bin / .tmp, boot.txt ----
   Every number is 8 lower-case hex digits. */
enum { MCPPROBE_NAME_FOREIGN = 0, MCPPROBE_NAME_REQ, MCPPROBE_NAME_GO, MCPPROBE_NAME_RSP, MCPPROBE_NAME_TMP, MCPPROBE_NAME_BOOT,
       MCPPROBE_NAME_SCR, MCPPROBE_NAME_REC /* ABI 1.2: scr-<s>-<q>.bin (an input script), rec-<s>-<q>.bin (a recording) */,
       MCPPROBE_NAME_MIC, MCPPROBE_NAME_CAM /* ABI 1.6: mic-<s>-<q>.bin and cam-<s>-<q>.bin, a feed's file */ };
typedef struct {
	int kind;
	uint32_t session, seq, exp, crc; /* exp and crc only for GO */
} mcpprobe_name;

/* Classify a NUL-terminated name; fills *out and returns the kind (FOREIGN for anything not exact). */
int mcpprobe_name_parse(const char *name, mcpprobe_name *out);
/* Format a name of `kind` into out; returns its length, or -1 if cap is too small or the kind has no number form. */
int mcpprobe_name_format(char *out, size_t cap, int kind, uint32_t session, uint32_t seq, uint32_t exp, uint32_t crc);

/* ---- the request record (4.7) ---- */
typedef struct {
	uint8_t cmd, screen, eye;
	uint32_t nonce, session, seq, arg, crc;
	uint8_t fields[28]; /* ABI 1.2: bytes 0x18..0x33, only cmd 6 (override) may set them; 0x34..0x3B are always zero */
} mcpprobe_req;

enum {
	MCPPROBE_REQ_OK = 0,
	MCPPROBE_REQ_E_SIZE = -1,
	MCPPROBE_REQ_E_MAGIC = -2,
	MCPPROBE_REQ_E_VERSION = -3,
	MCPPROBE_REQ_E_CMD = -4,
	MCPPROBE_REQ_E_PAD = -5,
	MCPPROBE_REQ_E_CRC = -6,
	MCPPROBE_REQ_E_FIELD = -7
};

/* Parse exactly MCPPROBE_REQ_BYTES bytes. Accepts only: magic, version 1, cmd 0..9, bytes 0x34..0x3B zero (0x18..0x33 zero
   unless cmd 6), a good
   CRC, session != 0, seq != 0, nonce 0 for a hello, screen and eye 0 unless cmd is frame, arg 0 unless cmd is hush, idle (0 or 1), script or record (1..36000), arg 1..600 for hush.
   (screen/eye of a frame request may be any byte: BAD_SCREEN is an answer, not a parse error.) */
int mcpprobe_req_parse(const uint8_t *buf, size_t len, mcpprobe_req *out);
/* Build the 64 bytes (the CRC is computed) and store the CRC in r->crc. */
void mcpprobe_req_build(uint8_t out[64], mcpprobe_req *r);

/* ---- the response file (4.8) ---- */
typedef struct {
	uint8_t version, cmd;
	uint16_t result;
	uint32_t nonce, session, seq, payload_bytes, payload_crc, app_ms;
} mcpprobe_resp_hdr;

void mcpprobe_resp_hdr_put(uint8_t out[32], const mcpprobe_resp_hdr *h);
/* Check a whole answer file: magic, version 1, payload_bytes == len - 32, payload CRC. Returns 0 and fills *h. */
int mcpprobe_resp_check(const uint8_t *file, size_t len, mcpprobe_resp_hdr *h);

/* ---- paths: never outside sdmc:/3ds-mcp/probe/<proc8>/ ---- */
/* 1 when s is exactly 1..8 characters of [0-9A-Za-z_-] */
int mcpprobe_proc8_valid(const char *s);
/* The first 8 characters of proc_name (the manifest's process8). 0 ok; -1 when empty or not valid. */
int mcpprobe_proc8_from(const char *proc_name, char out[9]);
/* "sdmc:/3ds-mcp/probe/<proc8>" (no trailing slash); returns the length or -1 */
int mcpprobe_path_dir(char *out, size_t cap, const char *proc8);
/* "<dir>/<name>" for a name of a known kind only (no '/', no '..'); returns the length or -1 */
int mcpprobe_path_file(char *out, size_t cap, const char *proc8, const char *name);

#endif

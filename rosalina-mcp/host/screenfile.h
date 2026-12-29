/* SPDX-License-Identifier: GPL-3.0-or-later
 * The shared picture file of an emulated console (docs/rosalina-mcp/plans/EMU-PLAN.md section 10): the bridge writes it,
 * fakeconsole --screen-file reads it. Little-endian, zero at the start. Host tools only. The bridge's Python layout module
 * equals these numbers, so every one is a plain literal.
 *
 * A buffer holds the top screen (400x240), the bottom screen (320x240) and the right eye (400x240) as RGBA, 4 bytes a pixel,
 * upright, first row on top. The shown buffer is the lowest bit of the sequence number; 0 means no picture yet. The writer
 * fills the other buffer and writes the sequence number last, with release order.
 */
#ifndef MCP_HOST_SCREENFILE_H
#define MCP_HOST_SCREENFILE_H

#define SF_FILE_BYTES 2621440
#define SF_MAGIC "EMU1"
#define SF_VERSION 1

/* header fields: unsigned 32-bit unless said */
#define SF_OFF_MAGIC 0      /* 4 bytes */
#define SF_OFF_VERSION 4
#define SF_OFF_SEQ 8
#define SF_OFF_HEARTBEAT 12 /* + 1 every tick of the writer, new picture or not */
#define SF_OFF_STATE 16
#define SF_OFF_MODEL 20
#define SF_OFF_TITLE 24     /* 64-bit */
#define SF_OFF_FRAME 32     /* 64-bit: emulated frame of the shown picture */
#define SF_OFF_PACKETS 40   /* input packets taken */
#define SF_OFF_RIGHT_EYE 44 /* 1: the right eye is filled */

#define SF_STATE_STARTING 0
#define SF_STATE_RUNNING 1
#define SF_STATE_ENDED 2
#define SF_STATE_CRASHED 3
#define SF_STATE_LID_CLOSED 4
#define SF_STATE_FROZEN 5

#define SF_MODEL_NEW 0
#define SF_MODEL_OLD 1

#define SF_OFF_BUF0 16384
#define SF_OFF_BUF1 1097728

/* offsets inside a buffer */
#define SF_BUF_TOP 0
#define SF_BUF_BOTTOM 384000
#define SF_BUF_RIGHT 691200
#define SF_BUF_BYTES 1075200

#define SF_TOP_W 400
#define SF_BOTTOM_W 320
#define SF_H 240
#define SF_BPP 4

/* the reader's rule: a heartbeat that has not moved for this long (or never moved) ends the picture service */
#define SF_HEARTBEAT_MS 1000

#endif

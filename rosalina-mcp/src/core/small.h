/* SPDX-License-Identifier: GPL-3.0-or-later
 * Smaller code for the slow paths: a source that includes this first is compiled for size at the cost of speed. It is a
 * header because the Makefile's flags (patch P1) are part of the frozen key.
 * Never include it from a frozen file (frozen.list) or from a path where time counts: cmd_stream, mcp_stream, jpeg,
 * pixfmt, mcp_capture, lossless, arm_filter, mcp_net, session, proto, hmac, crc32, mcp_arm, shot_timing.
 * The flags were chosen by measurement for the pinned gcc (pins.env): a new gcc needs a new measurement. The list of
 * sources that include it is pinned by tests/rosalina/test_frozen_rules.py. */
#ifndef MCP_SMALL_H
#define MCP_SMALL_H
#if defined(__arm__) && !defined(__clang__)
#pragma GCC optimize ("no-schedule-insns2", "no-cse-follow-jumps", "no-inline-small-functions", "no-tree-dominator-opts", "no-shrink-wrap", "no-tree-coalesce-vars", "ira-algorithm=priority")
#endif
#endif

/* SPDX-License-Identifier: GPL-3.0-or-later
 * The peer filter of ARM (PLAN 4.3, M5-1): which sender a link-armed service listens to. Pure C, no OS, no heap. Written
 * from the layout of upstream input_redirection.c (the 20-byte packet: 12 bytes of HID, 4 of IR, 4 of specialButtons).
 * Addresses are IPv4 in host byte order. A filter of 0 means no filter: the stock behavior, a hand start.
 */
#ifndef MCP_ARM_FILTER_H
#define MCP_ARM_FILTER_H

#include <stddef.h>
#include <stdint.h>

#define ARM_IR_SPECIAL_OFF 16u    /* the specialButtons word: 4 bytes little-endian at this offset of the packet */
#define ARM_IR_PACKET_MIN 20u     /* a packet that carries it */
#define ARM_SPECIAL_POWER 0x02u   /* specialButtons bit 1 value: POWER (srvPublishToSubscriber 0x202) */
#define ARM_SPECIAL_POWER_LONG 0x04u /* long POWER (0x203). HOME (0x01) is never touched */

/* 1 to accept a connection from peer_addr: any peer with no filter, else only an equal address. */
int arm_accept(uint32_t filter_addr, uint32_t peer_addr);
/* 1 to keep the packet, 0 to drop it. No filter: kept, buf untouched. With a filter: a packet from another address is
 * dropped, as is one shorter than the specialButtons word; a kept one has the POWER and long POWER bits cleared in place. */
int arm_ir_packet(uint32_t filter_addr, uint32_t from_addr, uint8_t *buf, size_t len);

#endif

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


/* The reply state of one service (STATUS bytes 110 and 111, PROTOCOL 8.1): 0 off, 1 on by hand (no filter), 2 on by the link. */
unsigned arm_state_word(int on, uint32_t filter_addr);
/* Point a by-the-link filter at a new peer: one compare-exchange from the value read to peer, so a service that ended in
 * between (its filter cleared) is not given a filter back (N3). 1 = re-pointed, 0 = the slot is 0 (by hand or off) or changed. */
int arm_repoint(uint32_t *slot, uint32_t peer_addr);

/* The Tick's address rule (S3). Addresses are what socGethostid returns (one byte order, used as is). 0 and 0xFFFFFFFF are no
 * address (a failed call). A change counts only when the same new address is seen on two calls in a row. */
#define ARM_ADDR_ERR 0xFFFFFFFFu
typedef struct {
    uint32_t cand; /* the new address seen once; 0 = none */
} ArmTick;
void arm_tick_reset(ArmTick *t);
/* 1 = restart now: ip is a real address, differs from bound, and was the candidate on the call before. */
int arm_tick(ArmTick *t, uint32_t bound_ip, uint32_t ip);

#endif

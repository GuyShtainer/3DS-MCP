/* SPDX-License-Identifier: GPL-3.0-or-later
 * The peer filter of ARM, see arm_filter.h. Written from the packet layout of upstream input_redirection.c.
 */
#include "arm_filter.h"

#ifdef MCP_ARM
int arm_accept(uint32_t filter_addr, uint32_t peer_addr)
{
    if (filter_addr == 0u) {
        return 1;
    }
    return (filter_addr == peer_addr) ? 1 : 0;
}

int arm_ir_packet(uint32_t filter_addr, uint32_t from_addr, uint8_t *buf, size_t len)
{
    if (filter_addr == 0u) {
        return 1; /* stock: untouched */
    }
    if (buf == NULL || len < (size_t)ARM_IR_PACKET_MIN || arm_accept(filter_addr, from_addr) == 0) {
        return 0;
    }
    /* the word is little-endian: bits 1 and 2 are in its first byte; HOME (bit 0) and every other bit stay */
    buf[ARM_IR_SPECIAL_OFF] = (uint8_t)(buf[ARM_IR_SPECIAL_OFF] & ~(uint8_t)(ARM_SPECIAL_POWER | ARM_SPECIAL_POWER_LONG));
    return 1;
}
#endif /* MCP_ARM */

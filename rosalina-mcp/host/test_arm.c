/* SPDX-License-Identifier: GPL-3.0-or-later
 * M5-1: the peer filter of ARM (arm_filter.c). Pure C, no fake console. Addresses are made-up private ones.
 */
#include <stdio.h>
#include <string.h>

#include "../src/core/arm_filter.h"

#ifndef MCP_ARM
#error "test_arm is built with MCP_ARM"
#endif

static unsigned long g_checks;
static int g_failed;

static void expect(int cond, const char *what)
{
    g_checks++;
    if (!cond) {
        printf("FAIL %s\n", what);
        g_failed++;
    }
}

static void fill(uint8_t *b, size_t n, uint8_t v)
{
    memset(b, v, n);
}

int main(void)
{
    const uint32_t a = 0x0A00002Au;
    const uint32_t b = 0x0A00002Bu;
    uint8_t buf[24];
    uint8_t ref[24];

    /* accept */
    expect(arm_accept(0u, a) == 1 && arm_accept(0u, 0u) == 1 && arm_accept(0u, 0xFFFFFFFFu) == 1, "no filter: every peer");
    expect(arm_accept(a, a) == 1, "filter: the same address");
    expect(arm_accept(a, b) == 0 && arm_accept(a, 0u) == 0 && arm_accept(a, 0xFFFFFFFFu) == 0, "filter: another address");
    /* packets, no filter: untouched, any length, any buffer */
    fill(buf, sizeof buf, 0xFFu);
    memcpy(ref, buf, sizeof buf);
    expect(arm_ir_packet(0u, b, buf, 20u) == 1 && memcmp(buf, ref, sizeof buf) == 0, "no filter: kept, POWER bits stay");
    expect(arm_ir_packet(0u, b, buf, 3u) == 1 && memcmp(buf, ref, sizeof buf) == 0, "no filter: a short packet is kept untouched");
    expect(arm_ir_packet(0u, b, NULL, 0u) == 1, "no filter: NULL kept (stock behavior decides)");
    /* with a filter */
    fill(buf, sizeof buf, 0u);
    buf[16] = 0xFFu;
    buf[17] = 0x55u;
    expect(arm_ir_packet(a, a, buf, 20u) == 1, "filter: a match is kept");
    expect(buf[16] == 0xF9u, "POWER (0x02) and long POWER (0x04) cleared, the rest kept");
    expect(buf[17] == 0x55u && buf[0] == 0u && buf[19] == 0u, "no other byte changes");
    fill(buf, sizeof buf, 0u);
    buf[16] = 0x01u; /* HOME */
    expect(arm_ir_packet(a, a, buf, 20u) == 1 && buf[16] == 0x01u, "HOME is never touched");
    fill(buf, sizeof buf, 0u);
    buf[16] = 0x06u;
    expect(arm_ir_packet(a, a, buf, 24u) == 1 && buf[16] == 0u, "a longer packet: cleared as well");
    fill(buf, sizeof buf, 0xFFu);
    memcpy(ref, buf, sizeof buf);
    expect(arm_ir_packet(a, b, buf, 20u) == 0 && memcmp(buf, ref, sizeof buf) == 0, "another sender: dropped, untouched");
    expect(arm_ir_packet(a, a, buf, 19u) == 0 && arm_ir_packet(a, a, buf, 0u) == 0 && memcmp(buf, ref, sizeof buf) == 0, "shorter than 20: dropped, untouched");
    expect(arm_ir_packet(a, a, NULL, 20u) == 0, "NULL buffer: dropped");
    printf("test_arm: %lu checks, %d failed\n", g_checks, g_failed);
    return g_failed != 0;
}

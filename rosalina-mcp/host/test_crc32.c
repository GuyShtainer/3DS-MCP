/* SPDX-License-Identifier: GPL-3.0-or-later
 * CRC-32 (IEEE): the check value of "123456789", a second known value, the empty input, every split of the
 * input, and the NULL rule.
 */
#include <stdio.h>
#include <string.h>

#include "../src/core/crc32.h"

static int g_failed;
static int g_checks;

static void expect_u32(const char *what, uint32_t got, uint32_t want)
{
    g_checks++;
    if (got != want) {
        printf("FAIL %s: got %08lx want %08lx\n", what, (unsigned long)got, (unsigned long)want);
        g_failed++;
    } else {
        printf("ok   %s\n", what);
    }
}

int main(void)
{
    const char *a = "123456789";
    const char *fox = "The quick brown fox jumps over the lazy dog";
    size_t fl = strlen(fox);
    uint32_t want = crc32_of((const uint8_t *)fox, fl);

    expect_u32("check value", crc32_of((const uint8_t *)a, 9), 0xCBF43926u);
    expect_u32("fox", want, 0x414FA339u);
    expect_u32("empty", crc32_of((const uint8_t *)"", 0), 0u);
    expect_u32("NULL with length leaves the crc", crc32_update(0x12345678u, NULL, 5), 0x12345678u);
    expect_u32("NULL, no length", crc32_of(NULL, 0), 0u);
    for (size_t cut = 0; cut <= fl; cut++) {
        uint32_t c = crc32_update(CRC32_START, (const uint8_t *)fox, cut);
        c = crc32_update(c, (const uint8_t *)fox + cut, fl - cut);
        g_checks++;
        if (c != want) {
            printf("FAIL split at %lu\n", (unsigned long)cut);
            g_failed++;
        }
    }
    if (g_failed != 0) {
        printf("FAIL: %d of %d checks\n", g_failed, g_checks);
        return 1;
    }
    printf("OK: %d checks\n", g_checks);
    return 0;
}

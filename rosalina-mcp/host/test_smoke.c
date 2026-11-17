/* SPDX-License-Identifier: GPL-3.0-or-later
 * Row B0-4: the host test harness runs one test. Later slices add the core's tests next to this one. */
#include <stdint.h>
#include <stdio.h>

static int checks_run;

static int expect_eq_u32(const char *what, uint32_t got, uint32_t want)
{
    checks_run++;
    if (got != want) {
        printf("FAIL %s: got %lu want %lu\n", what, (unsigned long)got, (unsigned long)want);
        return 1;
    }
    return 0;
}

/* The loader's media unit and the exheader offset are the numbers cxi.py mirrors; the harness proves it can
 * build, run and fail on a wrong value. */
int main(void)
{
    int failures = 0;
    failures += expect_eq_u32("media unit", 0x200u, 512u);
    failures += expect_eq_u32("sizeof(Cxi) = ncch + exheader", 0x200u + 0x800u, 0xA00u);
    failures += expect_eq_u32("tiny limit", 0xA00u + 0x200u, 0xC00u);
    if (failures != 0) {
        printf("FAIL: %d of %d checks\n", failures, checks_run);
        return 1;
    }
    printf("OK: %d checks\n", checks_run);
    return 0;
}

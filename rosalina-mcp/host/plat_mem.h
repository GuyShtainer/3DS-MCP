/* SPDX-License-Identifier: GPL-3.0-or-later
 * Test-side controls of the in-memory file system (plat_mem.c) that implements src/core/plat.h on the host.
 *
 * Model of the card: file contents are durable only after flush or close of the handle that wrote them; folder
 * changes (create, delete, rename, mkdir) are durable at once. A "power cut" is plat_mem_fail_after(n): the first n
 * calls behave, every later call fails with PLAT_E_IO and has no effect. plat_mem_power_back() is the next boot:
 * open handles die and their unflushed bytes are lost. Names compare with ASCII case folded (FAT). A rename onto an
 * existing name fails with PLAT_E_EXIST, like the real call is not known to replace.
 */
#ifndef MCP_HOST_PLAT_MEM_H
#define MCP_HOST_PLAT_MEM_H

#include <stddef.h>
#include <stdint.h>

void plat_mem_reset(void); /* empty card, no handles, no failure armed, call counter 0 */
/* Test setup, not counted and never failing: durable file with parents made. */
void plat_mem_put(const char *path, const void *data, size_t len);
void plat_mem_mkdirs(const char *path);
/* 1 and *len set when path is a file whose bytes (up to cap) were copied; 0 otherwise. */
int plat_mem_get(const char *path, uint8_t *buf, size_t cap, size_t *len);
int plat_mem_exists(const char *path);
size_t plat_mem_node_count(void); /* files and folders, for "nothing changed" checks */

void plat_mem_set_stop(int on); /* what fsseq_stop_now answers (m2) */
void plat_mem_fail_after(long n); /* calls number n+1, n+2, ... fail (sticky). n < 0 disarms */
void plat_mem_fail_once(long n);  /* only call number n+1 fails */
void plat_mem_tear_next_write(long k); /* the next plat_fs_write longer than k bytes keeps k bytes on the card (durable), then fails */
void plat_mem_set_space(uint64_t free_bytes, uint64_t total_bytes);
int plat_mem_set_mtime(const char *path, uint64_t t); /* 1 when path exists */
long plat_mem_calls(void);        /* plat_fs_* calls made since the last reset or power_back */
void plat_mem_power_back(void);   /* the next boot: handles dead, unflushed data lost, failure disarmed, counter 0 */
int plat_mem_open_handles(void);
/* Write log (M6a): every successful plat_fs_write since the last clear or reset, as path (the node's) and length. */
void plat_mem_wlog_clear(void);
long plat_mem_wlog_count(void);
size_t plat_mem_wlog_len(long i);
const char *plat_mem_wlog_path(long i);
uint64_t plat_mem_wlog_off(long i); /* the offset the write went to */
/* The plat_fs_write call to a *.mcp-part file that crosses part-file byte `byte` (counted over the part-file bytes written since this call; other writes, journal lines included, neither count nor fail) fails with IO and has no
 * effect. byte < 0 disarms; plat_mem_reset disarms. */
void plat_mem_fail_write_at(long long byte);

/* B1 test hooks. The hook runs callback cb(arg) inside the nth plat_fs_write from now (n = 1: the next one), once, with
 * no lock held: the moment the worker is blocked on the card and mcp_net runs. plat_mem_reset clears it. */
typedef void (*PlatMemHook)(void *arg);
void plat_mem_on_write(long n, PlatMemHook cb, void *arg);
/* R-S3: like plat_mem_on_write, but at the nth plat_unlock from now (n = 1: the next one): cb(arg) runs once, right after the
 * lock was released (the moment another thread can take it). plat_mem_reset clears it. */
void plat_mem_on_unlock(long n, PlatMemHook cb, void *arg);
/* The lock of plat.h (plat_lock): 1 while this thread holds it; how often it was taken; the contract check other host
 * files call at the top of a plat_* function (aborts when the lock is held). */
int plat_mem_lock_held(void);
long plat_mem_lock_takes(void);
void plat_mem_nolock(const char *what);

#endif

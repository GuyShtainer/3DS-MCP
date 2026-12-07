/* SPDX-License-Identifier: GPL-3.0-or-later
 * LF-2B: the few libctru names rosalina-mcp/src/glue/mcp_app.c uses, so the host can compile that file against a model
 * (test_app_glue.c). Not libctru: only what the file touches. */
#ifndef GLUE_STUB_3DS_H
#define GLUE_STUB_3DS_H
#include <stdbool.h>
#include <stdint.h>
typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef uint64_t u64;
typedef int32_t s32;
typedef int64_t s64;
typedef u32 Handle;
typedef s32 Result;
#define R_FAILED(r) ((r) < 0)
#define R_SUCCEEDED(r) ((r) >= 0)
typedef struct {
    u64 programId;
    u8 mediaType;
    u8 padding[7];
} FS_ProgramInfo;
#define IPC_MakeHeader(cmd, norm, trans) (((u32)(cmd) << 16) | (((u32)(norm) & 0x3Fu) << 6) | ((u32)(trans) & 0x3Fu))
typedef struct {
    u32 type;
} DebugEventInfo; /* LF-7a: only what the release loop passes through */
typedef u32 DebugFlags;
u32 *getThreadCommandBuffer(void);
Result svcSendSyncRequest(Handle h);
Result svcCloseHandle(Handle h);
Result svcGetProcessDebugEvent(DebugEventInfo *info, Handle debug);
Result svcContinueDebugEvent(Handle debug, DebugFlags flags);
Result svcWaitSynchronization(Handle handle, s64 nanoseconds);
void svcSleepThread(s64 ns);
void srvSetBlockingPolicy(bool block);
Result srvGetServiceHandle(Handle *h, const char *name);
Result PMAPP_TerminateTitle(u64 titleId, s64 timeout);
#endif

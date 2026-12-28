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
u32 *getThreadStaticBuffers(void);
#define IPC_Desc_StaticBuffer(size, id) (((u32)(size) << 14) | (((u32)(id) & 0xFu) << 10) | 0x2u)
Result svcSendSyncRequest(Handle h);
Result svcCloseHandle(Handle h);
Result svcGetProcessDebugEvent(DebugEventInfo *info, Handle debug);
Result svcContinueDebugEvent(Handle debug, DebugFlags flags);
Result svcWaitSynchronization(Handle handle, s64 nanoseconds);
void svcSleepThread(s64 ns);
void srvSetBlockingPolicy(bool block);
Result srvGetServiceHandle(Handle *h, const char *name);
Result PMAPP_TerminateTitle(u64 titleId, s64 timeout);
/* AU3a: what src/glue/mcp_trial.c touches (the card, the lock, the tick, the reset) */
#define R_SUMMARY(r) (((r) >> 21) & 0x3F)
#define RS_NOTFOUND 4
typedef enum { PATH_INVALID = 0, PATH_EMPTY = 1, PATH_BINARY = 2, PATH_ASCII = 3 } FS_PathType;
typedef struct {
    FS_PathType type;
    u32 size;
    const void *data;
} FS_Path;
typedef u64 FS_Archive;
typedef enum { ARCHIVE_SDMC = 9 } FS_ArchiveID;
#define FS_OPEN_READ 1u
#define FS_OPEN_WRITE 2u
#define FS_OPEN_CREATE 4u
#define FS_WRITE_FLUSH 1u
FS_Path fsMakePath(FS_PathType type, const void *path);
Result FSUSER_OpenFileDirectly(Handle *out, FS_ArchiveID archiveId, FS_Path archivePath, FS_Path filePath, u32 openFlags, u32 attributes);
Result FSUSER_OpenArchive(FS_Archive *archive, FS_ArchiveID id, FS_Path path);
Result FSUSER_CloseArchive(FS_Archive archive);
Result FSUSER_RenameFile(FS_Archive srcArchive, FS_Path srcPath, FS_Archive dstArchive, FS_Path dstPath);
Result FSUSER_DeleteFile(FS_Archive archive, FS_Path path);
Result FSFILE_Read(Handle handle, u32 *bytesRead, u64 offset, void *buffer, u32 size);
Result FSFILE_Write(Handle handle, u32 *bytesWritten, u64 offset, const void *buffer, u32 size, u32 flags);
Result FSFILE_GetSize(Handle handle, u64 *size);
Result FSFILE_Flush(Handle handle);
Result FSFILE_Close(Handle handle);
typedef s32 LightLock;
void LightLock_Init(LightLock *lock);
void LightLock_Lock(LightLock *lock);
void LightLock_Unlock(LightLock *lock);
u64 svcGetSystemTick(void);
#define SYSCLOCK_ARM11 268111856ull
Result APT_HardwareResetAsync(void);
/* AU3b: what src/glue/mcp_early.c touches (the self-check, the event, the result of the PM call, the thread attribute) */
#define CTR_ALIGN(m) __attribute__((aligned(m)))
#define MAKERESULT(level, summary, module, desc) \
    ((Result)((((u32)(level) & 0x1Fu) << 27) | (((u32)(summary) & 0x3Fu) << 21) | (((u32)(module) & 0xFFu) << 10) | ((u32)(desc) & 0x3FFu)))
#define RL_TEMPORARY 26
#define RM_PM 15
typedef enum { RESET_ONESHOT = 0, RESET_STICKY = 1, RESET_PULSE = 2 } ResetType;
Result svcCreateEvent(Handle *event, ResetType reset_type);
Result svcGetSystemInfo(s64 *out, u32 type, s32 param);
#endif

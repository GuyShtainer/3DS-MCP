/* A hand-written stand-in for the parts of <3ds.h> that testapp/fsmatrix/ctr uses, so the cloud can at least compile
 * (-fsyntax-only) the libctru side. It is NOT libctru: the signatures are written from memory of libctru 2.x and the
 * [Mac] gate (testapp built against the real headers with -Werror) is the proof. Keep it to what the code calls. */
#ifndef CTR_STUB_3DS_H
#define CTR_STUB_3DS_H

#include <stddef.h>
#include <stdint.h>

typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef uint64_t u64;
typedef int32_t Result;
typedef u32 Handle;
typedef u64 FS_Archive;

#define R_FAILED(res) ((res) < 0)
#define R_SUCCEEDED(res) ((res) >= 0)

typedef enum { PATH_INVALID = 0, PATH_EMPTY = 1, PATH_BINARY = 2, PATH_ASCII = 3, PATH_UTF16 = 4 } FS_PathType;
typedef struct {
	FS_PathType type;
	u32 size;
	const void *data;
} FS_Path;
typedef enum { ARCHIVE_SDMC = 0x00000009 } FS_ArchiveID;
typedef struct {
	u16 name[0x106];
	char shortName[10];
	char shortExt[4];
	u8 valid;
	u8 reserved[3];
	u32 attributes;
	u64 fileSize;
} FS_DirectoryEntry;

enum { FS_OPEN_READ = 1, FS_OPEN_WRITE = 2, FS_OPEN_CREATE = 4 };
enum { FS_WRITE_FLUSH = 1 };
#define KEY_START (1u << 3)

FS_Path fsMakePath(FS_PathType type, const void *path);
Result FSUSER_Initialize(Handle session);
Result FSUSER_OpenArchive(FS_Archive *archive, FS_ArchiveID id, FS_Path path);
Result FSUSER_CloseArchive(FS_Archive archive);
Result FSUSER_OpenFile(Handle *out, FS_Archive archive, FS_Path path, u32 openFlags, u32 attributes);
Result FSUSER_CreateFile(FS_Archive archive, FS_Path path, u32 attributes, u64 fileSize);
Result FSUSER_DeleteFile(FS_Archive archive, FS_Path path);
Result FSUSER_RenameFile(FS_Archive srcArchive, FS_Path srcPath, FS_Archive dstArchive, FS_Path dstPath);
Result FSUSER_OpenDirectory(Handle *out, FS_Archive archive, FS_Path path);
Result FSFILE_Read(Handle handle, u32 *bytesRead, u64 offset, void *buffer, u32 size);
Result FSFILE_Write(Handle handle, u32 *bytesWritten, u64 offset, const void *buffer, u32 size, u32 flags);
Result FSFILE_GetSize(Handle handle, u64 *size);
Result FSFILE_Close(Handle handle);
Result FSDIR_Read(Handle handle, u32 *entriesRead, u32 entryCount, FS_DirectoryEntry *buffer);
Result FSDIR_Close(Handle handle);
void fsUseSession(Handle session);
void fsEndUseSession(void);
Result srvGetServiceHandle(Handle *out, const char *name);
Result svcCloseHandle(Handle handle);
void gfxFlushBuffers(void);
void gfxSwapBuffers(void);
void gspWaitForVBlank(void);
int aptMainLoop(void);
void hidScanInput(void);
u32 hidKeysDown(void);

#endif

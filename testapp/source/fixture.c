// The fixture title 0MCPFIX (K11-FIXTURE-FIX B1, M1): a save that can be formatted, an ExtData that can be created, and one romfs
// file whose last line is shown. Nothing here runs at boot but the romfs read: the save is first touched when Guy presses
// FIXTURE_KEY_SAVE, so a copy taken "before it ever saved" really is of an unformatted archive. No secure-value calls.
#include <3ds.h>
#include <stdio.h>
#include <string.h>

#include "fixture.h"

#define SAVE_FILE "/state.bin"
#define EXT_FILE "/counter.bin"
#define EXT_SAVE_ID 0xF3DE9ULL            // equals the unique id, as app.rsf says
#define SAVE_BLOCKS 256u                  // 128 KiB in 512-byte blocks (app.rsf SaveDataSize)
#define SAVE_DIRS 10u
#define SAVE_FILES 10u
#define SAVE_BUCKETS 11u
#define EXT_DIRS 4u
#define EXT_FILES 4u
#define EXT_SIZE_LIMIT 0x20000ULL
#define ROMFS_PATH "romfs:/data/hello.txt"
#define ROMFS_BUF 256u
#define LINE_MAX_SHOWN 38u                // the top screen is 50 columns; the label takes the rest
#define STATUS_MAX 48u

typedef struct {
	uint32_t save_counter;
	uint32_t ext_counter;
	int save_known;                       // 1 once the save counter has been read or written
	int ext_known;
	int romfs_ok;
	char romfs_line[ROMFS_BUF];
	char save_status[STATUS_MAX];         // what the save half did last, with the hex result code of a failure
	char ext_status[STATUS_MAX];          // the same for the ExtData half: each half writes only its own line
} fixture_t;

static fixture_t g_fix;

static void set_status(char *line, const char *what, Result rc) {
	if (R_SUCCEEDED(rc)) {
		(void)snprintf(line, STATUS_MAX, "%s ok", what);
	} else {
		(void)snprintf(line, STATUS_MAX, "%s FAIL 0x%08lX", what, (unsigned long)rc);
	}
}

// The last line of the romfs file (the test mod's "# title" line is line 1, so the last line is the one that differs).
static void read_romfs_line(void) {
	char buf[ROMFS_BUF];
	size_t n, start;
	FILE *fp;

	Result rc = romfsInit();
	if (R_FAILED(rc)) {
		set_status(g_fix.save_status, "romfs", rc);
		return;
	}
	fp = fopen(ROMFS_PATH, "rb");
	if (fp == NULL) {
		(void)snprintf(g_fix.save_status, sizeof(g_fix.save_status), "romfs: no hello.txt");
		(void)romfsExit();
		return;
	}
	n = fread(buf, 1, sizeof(buf) - 1, fp);
	(void)fclose(fp);
	while (n > 0 && (buf[n - 1] == '\n' || buf[n - 1] == '\r')) {
		n--;
	}
	buf[n] = '\0';
	start = n;
	while (start > 0 && buf[start - 1] != '\n') {
		start--;
	}
	(void)snprintf(g_fix.romfs_line, sizeof(g_fix.romfs_line), "%s", buf + start);
	g_fix.romfs_ok = 1;
}

// Reads the u32 at `path` in `ar` (0 and rc != 0 when the file is not there).
static Result read_counter(FS_Archive ar, const char *path, uint32_t *out) {
	Handle fh;
	u32 got = 0;
	uint32_t value = 0;
	Result rc = FSUSER_OpenFile(&fh, ar, fsMakePath(PATH_ASCII, path), FS_OPEN_READ, 0);
	if (R_FAILED(rc)) {
		return rc;
	}
	rc = FSFILE_Read(fh, &got, 0, &value, sizeof(value));
	(void)FSFILE_Close(fh);
	if (R_SUCCEEDED(rc) && got == sizeof(value)) {
		*out = value;
		return 0;
	}
	return R_FAILED(rc) ? rc : MAKERESULT(RL_PERMANENT, RS_INVALIDSTATE, RM_APPLICATION, 1001);
}

// Writes the u32 to `path`, creating the 4-byte file first (an existing file is fine: its create error is not an error here).
static Result write_counter(FS_Archive ar, const char *path, uint32_t value) {
	Handle fh;
	u32 put = 0;
	Result rc;
	(void)FSUSER_CreateFile(ar, fsMakePath(PATH_ASCII, path), 0, sizeof(value));
	rc = FSUSER_OpenFile(&fh, ar, fsMakePath(PATH_ASCII, path), FS_OPEN_WRITE, 0);
	if (R_FAILED(rc)) {
		return rc;
	}
	rc = FSFILE_Write(fh, &put, 0, &value, sizeof(value), FS_WRITE_FLUSH);
	(void)FSFILE_Close(fh);
	if (R_SUCCEEDED(rc) && put != sizeof(value)) {
		rc = MAKERESULT(RL_PERMANENT, RS_INVALIDSTATE, RM_APPLICATION, 1002);
	}
	return rc;
}

// "Not formatted" is FS module (libctru RM_FS = 17, 3ds/result.h) with description 340. Sources: Azahar
// src/core/file_sys/errors.h (NotFormatted = 340, ResultNotFormatted, full code 0xC8A04554) and mikage-dev
// source/processes/fs.cpp (answers 0xc8a04554 "Not formatted" for a created, unformatted save).
// libctru has no name for it, so the module and description are matched and the level/summary bits are ignored.
#define FIXTURE_FS_NOT_FORMATTED_DESC 340
// "File not found" in the FS module (description 100..120 family: 112 is the one a missing file answers).
#define FIXTURE_FS_NOT_FOUND_DESC 112

// A missing counter file is a fresh counter; any other read failure is an error that stays on screen (never a fresh 1).
static int counter_missing(Result rc) {
	return R_MODULE(rc) == RM_FS && R_DESCRIPTION(rc) == FIXTURE_FS_NOT_FOUND_DESC;
}

// Opens the save; only the not-formatted result is followed by one format, then one more open. Any other failure goes on
// screen in hex and nothing is formatted (an archive that opens is never formatted).
static Result open_save(FS_Archive *ar) {
	Result rc = FSUSER_OpenArchive(ar, ARCHIVE_SAVEDATA, fsMakePath(PATH_EMPTY, NULL));
	if (R_SUCCEEDED(rc)) {
		return rc;
	}
	if (R_MODULE(rc) != RM_FS || R_DESCRIPTION(rc) != FIXTURE_FS_NOT_FORMATTED_DESC) {
		set_status(g_fix.save_status, "save open", rc);
		return rc;
	}
	rc = FSUSER_FormatSaveData(ARCHIVE_SAVEDATA, fsMakePath(PATH_EMPTY, NULL), SAVE_BLOCKS, SAVE_DIRS, SAVE_FILES,
				   SAVE_BUCKETS, SAVE_BUCKETS, true);
	if (R_FAILED(rc)) {
		set_status(g_fix.save_status, "format", rc);
		return rc;
	}
	rc = FSUSER_OpenArchive(ar, ARCHIVE_SAVEDATA, fsMakePath(PATH_EMPTY, NULL));
	if (R_FAILED(rc)) {
		set_status(g_fix.save_status, "save reopen", rc);
	}
	return rc;
}

// The save half: read the counter; `bump` adds one, otherwise a missing counter starts at 1; write, commit.
static void save_step(int bump) {
	FS_Archive ar;
	uint32_t value = 0;
	Result rc = open_save(&ar);
	if (R_FAILED(rc)) {
		return;   // open_save already put its own result on the save line
	}
	rc = read_counter(ar, SAVE_FILE, &value);
	if (R_FAILED(rc)) {
		if (!counter_missing(rc)) {
			(void)FSUSER_CloseArchive(ar);
			set_status(g_fix.save_status, "save read", rc);
			return;
		}
		value = 0;
		bump = 1;   // no counter yet: it starts at 1 whichever key was pressed
	}
	value += (uint32_t)bump;
	rc = write_counter(ar, SAVE_FILE, value);
	if (R_SUCCEEDED(rc)) {
		rc = FSUSER_ControlArchive(ar, ARCHIVE_ACTION_COMMIT_SAVE_DATA, NULL, 0, NULL, 0);
	}
	(void)FSUSER_CloseArchive(ar);
	if (R_SUCCEEDED(rc)) {
		g_fix.save_counter = value;
		g_fix.save_known = 1;
	}
	set_status(g_fix.save_status, "save", rc);
}

static Result open_ext(FS_Archive *ar) {
	uint32_t pathdata[3] = {MEDIATYPE_SD, (uint32_t)(EXT_SAVE_ID & 0xFFFFFFFFu), (uint32_t)(EXT_SAVE_ID >> 32)};
	FS_Path path = {PATH_BINARY, sizeof(pathdata), pathdata};
	FS_ExtSaveDataInfo info;
	Result rc = FSUSER_OpenArchive(ar, ARCHIVE_EXTDATA, path);
	if (R_SUCCEEDED(rc)) {
		return rc;
	}
	memset(&info, 0, sizeof(info));
	info.mediaType = MEDIATYPE_SD;
	info.saveId = EXT_SAVE_ID;
	rc = FSUSER_CreateExtSaveData(info, EXT_DIRS, EXT_FILES, EXT_SIZE_LIMIT, 0, NULL);
	if (R_FAILED(rc)) {
		set_status(g_fix.ext_status, "ext create", rc);
		return rc;
	}
	return FSUSER_OpenArchive(ar, ARCHIVE_EXTDATA, path);
}

static void ext_step(int bump) {
	FS_Archive ar;
	uint32_t value = 0;
	Result rc = open_ext(&ar);
	if (R_FAILED(rc)) {
		set_status(g_fix.ext_status, "ext open", rc);
		return;
	}
	rc = read_counter(ar, EXT_FILE, &value);
	if (R_FAILED(rc)) {
		if (!counter_missing(rc)) {
			(void)FSUSER_CloseArchive(ar);
			set_status(g_fix.ext_status, "ext read", rc);
			return;
		}
		value = 0;
		bump = 1;   // no counter yet: it starts at 1 whichever key was pressed
	}
	value += (uint32_t)bump;
	rc = write_counter(ar, EXT_FILE, value);
	(void)FSUSER_CloseArchive(ar);   // ExtData has no commit: a write is final once the file is closed
	if (R_SUCCEEDED(rc)) {
		g_fix.ext_counter = value;
		g_fix.ext_known = 1;
	}
	set_status(g_fix.ext_status, "ext", rc);
}

void fixture_init(void) {
	memset(&g_fix, 0, sizeof(g_fix));
	read_romfs_line();
}

void fixture_frame(uint32_t held, uint32_t down, int fixture_active) {
	if ((held & (KEY_L | KEY_R)) == (KEY_L | KEY_R)) {
		return;   // the test app's mode chord
	}
	if (!fixture_active) {
		return;   // A and X do nothing on the still card
	}
	if (down & (FIXTURE_KEY_SAVE | FIXTURE_KEY_BUMP)) {
		int bump = (down & FIXTURE_KEY_BUMP) != 0;
		save_step(bump);
		ext_step(bump);
	}
}

void fixture_draw(void) {
	char shown[LINE_MAX_SHOWN + 1];
	(void)snprintf(shown, sizeof(shown), "%.*s", (int)LINE_MAX_SHOWN, g_fix.romfs_ok ? g_fix.romfs_line : "(none)");
	printf("\nA: make save+ExtData  X: both +1\x1b[K\n");
	if (g_fix.save_known) {
		printf("save counter: %lu\x1b[K\n", (unsigned long)g_fix.save_counter);
	} else {
		printf("save counter: not read yet\x1b[K\n");
	}
	if (g_fix.ext_known) {
		printf("ExtData counter: %lu\x1b[K\n", (unsigned long)g_fix.ext_counter);
	} else {
		printf("ExtData counter: none\x1b[K\n");
	}
	printf("romfs: %s\x1b[K\n", shown);
	printf("save: %s\x1b[K\n", g_fix.save_status);
	printf("ext: %s\x1b[K\n", g_fix.ext_status);
}

void fixture_exit(void) {
	if (g_fix.romfs_ok) {
		(void)romfsExit();
	}
}

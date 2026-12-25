#include "kitcmd.h"

#include <stddef.h>
#include <string.h>

#include "edges.h"

static const struct {
	uint32_t key;
	mcp_kit_cmd cmd;
} chords[] = {
	{MCP_HID_A, MCP_KIT_CRASH},
	{MCP_HID_B, MCP_KIT_HANG},
	{MCP_HID_X, MCP_KIT_ERRF},
	{MCP_HID_Y, MCP_KIT_PRINT},
	{MCP_HID_DUP, MCP_KIT_LISTEN},
	{MCP_HID_DDOWN, MCP_KIT_TONE},
	{MCP_HID_DLEFT, MCP_KIT_STARVE},
	{MCP_HID_DRIGHT, MCP_KIT_SVCBREAK},
	{MCP_HID_START, MCP_KIT_ARGS},
	{MCP_HID_SELECT, MCP_KIT_PLANT},
};

static const char *const names[MCP_KIT_COUNT] = {
	"", "crash", "hang", "errf", "print", "listen", "tone", "starve", "svcbreak", "args", "plant",
};

mcp_kit_cmd mcp_kit_from_chord(uint32_t held, uint32_t down) {
	const uint32_t zlzr = MCP_HID_ZL | MCP_HID_ZR;
	mcp_kit_cmd found = MCP_KIT_NONE;
	size_t i;

	if ((held & zlzr) != zlzr || (held & (MCP_HID_L | MCP_HID_R)) == (MCP_HID_L | MCP_HID_R)) {
		return MCP_KIT_NONE;
	}
	for (i = 0; i < sizeof(chords) / sizeof(chords[0]); i++) {
		if ((down & chords[i].key) != 0u) {
			if (found != MCP_KIT_NONE) {
				return MCP_KIT_NONE;   /* two chord buttons at once: ambiguous, so nothing */
			}
			found = chords[i].cmd;
		}
	}
	return found;
}

int mcp_kit_tone_seconds(const char *arg) {
	const char *p;
	int n = 0;

	if (arg == NULL || strncmp(arg, "tone_s=", 7) != 0) {
		return 0;
	}
	p = arg + 7;
	if (*p < '1' || *p > '9') {
		return 0;   /* empty, a sign, a space, a leading zero or junk */
	}
	for (; *p >= '0' && *p <= '9'; p++) {
		n = n * 10 + (*p - '0');
		if (n > MCP_KIT_TONE_S_MAX) {
			return 0;
		}
	}
	return *p == '\0' ? n : 0;
}

mcp_kit_cmd mcp_kit_from_arg(const char *arg) {
	int i;

	if (arg == NULL) {
		return MCP_KIT_NONE;
	}
	if (mcp_kit_tone_seconds(arg) != 0) {
		return MCP_KIT_TONE;
	}
	if (strcmp(arg, "plant=1") == 0) {
		return MCP_KIT_PLANT;
	}
	for (i = 1; i < (int)MCP_KIT_COUNT; i++) {
		if (strcmp(arg, names[i]) == 0) {
			return (mcp_kit_cmd)i;
		}
	}
	return MCP_KIT_NONE;
}

int mcp_kit_sense_arg(const char *arg) {
	if (arg == NULL) {
		return 0;
	}
	if (strcmp(arg, "mic=1") == 0) {
		return MCP_KIT_SENSE_MIC;
	}
	return strcmp(arg, "qr=1") == 0 ? MCP_KIT_SENSE_QR : 0;
}

const char *mcp_kit_name(mcp_kit_cmd cmd) {
	return ((int)cmd > 0 && (int)cmd < (int)MCP_KIT_COUNT) ? names[cmd] : "";
}

uint32_t mcp_kit_slot0(uint32_t held, int plant) {
	return held ^ (plant ? 0xA5A5A5A5u : 0u);
}

int mcp_kit_script_due(int have_flag, int loaded, int plant, uint32_t frame) {
	if (!have_flag || loaded) {
		return 0;
	}
	return plant != 0 || frame >= KIT_SCRIPT_WAIT_FRAMES;
}

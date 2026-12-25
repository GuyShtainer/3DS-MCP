/* Host test of the kit command tables: make -C testapp/core test */
#include <stdio.h>
#include <string.h>

#include "edges.h"
#include "kitcmd.h"

static int fails;

#define CHECK(cond) do { if (!(cond)) { printf("FAIL %s:%d %s\n", __FILE__, __LINE__, #cond); fails++; } } while (0)

static const uint32_t CH = MCP_HID_ZL | MCP_HID_ZR;

int main(void) {
	static const struct { uint32_t key; mcp_kit_cmd cmd; const char *name; } table[] = {
		{MCP_HID_A, MCP_KIT_CRASH, "crash"}, {MCP_HID_B, MCP_KIT_HANG, "hang"}, {MCP_HID_X, MCP_KIT_ERRF, "errf"},
		{MCP_HID_Y, MCP_KIT_PRINT, "print"}, {MCP_HID_DUP, MCP_KIT_LISTEN, "listen"},
		{MCP_HID_DDOWN, MCP_KIT_TONE, "tone"}, {MCP_HID_DLEFT, MCP_KIT_STARVE, "starve"},
		{MCP_HID_DRIGHT, MCP_KIT_SVCBREAK, "svcbreak"}, {MCP_HID_START, MCP_KIT_ARGS, "args"},
		{MCP_HID_SELECT, MCP_KIT_PLANT, "plant"},
	};
	size_t i;

	for (i = 0; i < sizeof(table) / sizeof(table[0]); i++) {
		CHECK(mcp_kit_from_chord(CH | table[i].key, table[i].key) == table[i].cmd);
		CHECK(mcp_kit_from_chord(CH | table[i].key, 0u) == MCP_KIT_NONE);             /* held, not newly down */
		CHECK(mcp_kit_from_chord(MCP_HID_ZL | table[i].key, table[i].key) == MCP_KIT_NONE);   /* ZR missing */
		CHECK(mcp_kit_from_chord(MCP_HID_ZR | table[i].key, table[i].key) == MCP_KIT_NONE);   /* ZL missing */
		CHECK(mcp_kit_from_chord(table[i].key, table[i].key) == MCP_KIT_NONE);
		CHECK(mcp_kit_from_chord(CH | MCP_HID_L | MCP_HID_R | table[i].key, table[i].key) == MCP_KIT_NONE); /* picture modes */
		CHECK(mcp_kit_from_chord(CH | MCP_HID_L | table[i].key, table[i].key) == table[i].cmd);   /* L alone is fine */
		CHECK(mcp_kit_from_arg(table[i].name) == table[i].cmd);
		CHECK(strcmp(mcp_kit_name(table[i].cmd), table[i].name) == 0);
	}
	CHECK(mcp_kit_from_chord(CH | MCP_HID_A | MCP_HID_B, MCP_HID_A | MCP_HID_B) == MCP_KIT_NONE);  /* two at once */
	CHECK(mcp_kit_from_chord(CH, 0u) == MCP_KIT_NONE);
	CHECK(mcp_kit_from_chord(CH | MCP_HID_TOUCH, MCP_HID_TOUCH) == MCP_KIT_NONE);
	CHECK(mcp_kit_from_arg("plant=1") == MCP_KIT_PLANT && mcp_kit_from_arg("plant=0") == MCP_KIT_NONE);
	CHECK(mcp_kit_from_arg(NULL) == MCP_KIT_NONE && mcp_kit_from_arg("") == MCP_KIT_NONE);
	CHECK(mcp_kit_from_arg("Crash") == MCP_KIT_NONE && mcp_kit_from_arg("crashx") == MCP_KIT_NONE);
	/* SW-1b: tone_s=<1..300> is the looping tone; the chord and the plain "tone" keep the 3 s tone (0 seconds) */
	{
		static const struct { const char *arg; int secs; } ts[] = {
			{"tone_s=1", 1}, {"tone_s=5", 5}, {"tone_s=30", 30}, {"tone_s=299", 299}, {"tone_s=300", 300},
			{"tone_s=0", 0}, {"tone_s=301", 0}, {"tone_s=", 0}, {"tone_s=x", 0}, {"tone_s=5x", 0}, {"tone_s=-1", 0},
			{"tone_s=+5", 0}, {"tone_s= 5", 0}, {"tone_s=05", 0}, {"tone_s=99999999999", 0}, {"tone_s", 0}, {"tone_x=5", 0},
			{"Tone_s=5", 0}, {"tone", 0}, {"crash", 0}, {"plant=1", 0},
		};
		for (i = 0; i < sizeof(ts) / sizeof(ts[0]); i++) {
			CHECK(mcp_kit_tone_seconds(ts[i].arg) == ts[i].secs);
			CHECK(mcp_kit_from_arg(ts[i].arg) == (ts[i].secs != 0 ? MCP_KIT_TONE : (strcmp(ts[i].arg, "tone") == 0 ? MCP_KIT_TONE : strcmp(ts[i].arg, "crash") == 0 ? MCP_KIT_CRASH : strcmp(ts[i].arg, "plant=1") == 0 ? MCP_KIT_PLANT : MCP_KIT_NONE)));
		}
		CHECK(mcp_kit_tone_seconds(NULL) == 0);
	}
	/* NH-A3: mic=1 and qr=1 are switches, not commands; every other value is refused */
	{
		static const struct { const char *arg; int bit; } ss[] = {
			{"mic=1", MCP_KIT_SENSE_MIC}, {"qr=1", MCP_KIT_SENSE_QR}, {"mic=2", 0}, {"qr=2", 0}, {"mic=0", 0}, {"qr=0", 0},
			{"mic=", 0}, {"qr=", 0}, {"mic", 0}, {"qr", 0}, {"mic=1x", 0}, {"mic=01", 0}, {"qr=11", 0}, {"mic= 1", 0},
			{"Mic=1", 0}, {"QR=1", 0}, {"", 0}, {"tone_s=1", 0}, {"crash", 0}, {"plant=1", 0},
		};
		for (i = 0; i < sizeof(ss) / sizeof(ss[0]); i++) {
			CHECK(mcp_kit_sense_arg(ss[i].arg) == ss[i].bit);
		}
		CHECK(mcp_kit_sense_arg(NULL) == 0);
		CHECK(mcp_kit_from_arg("mic=1") == MCP_KIT_NONE && mcp_kit_from_arg("qr=1") == MCP_KIT_NONE);
	}
	CHECK(strcmp(mcp_kit_name(MCP_KIT_NONE), "") == 0 && strcmp(mcp_kit_name(MCP_KIT_COUNT), "") == 0);
	/* F2: slot 0 follows the scripted input only, and the plant flips it */
	CHECK(mcp_kit_slot0(0x123u, 0) == 0x123u && mcp_kit_slot0(0x123u, 1) == (0x123u ^ 0xA5A5A5A5u));
	CHECK(mcp_kit_slot0(0u, 0) != mcp_kit_slot0(0u, 1) && mcp_kit_slot0(7u, 1) != mcp_kit_slot0(8u, 1));
	CHECK(mcp_kit_script_due(0, 0, 1, 5u) == 0 && mcp_kit_script_due(0, 0, 0, 9999u) == 0);   /* no flag file: never */
	CHECK(mcp_kit_script_due(1, 0, 1, 3u) == 1);                                              /* plant seen: load now */
	CHECK(mcp_kit_script_due(1, 0, 0, KIT_SCRIPT_WAIT_FRAMES - 1u) == 0);                      /* still waiting */
	CHECK(mcp_kit_script_due(1, 0, 0, KIT_SCRIPT_WAIT_FRAMES) == 1);                           /* no plant: after the wait */
	CHECK(mcp_kit_script_due(1, 1, 1, 9999u) == 0);                                            /* once */
	if (fails == 0) {
		printf("kitcmd: all checks passed\n");
	}
	return fails != 0;
}

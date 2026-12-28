/* Kit commands of 0MCPTEST (KIT-PLAN section 2.0, S0). Pure C: the chord and argv tables only, so a host test covers
 * them. The commands themselves (crash, hang, ...) live in source/kitrun.c and are compiled only with KITCMDS=1. */
#ifndef MCP_KITCMD_H
#define MCP_KITCMD_H

#include <stdint.h>

typedef enum {
	MCP_KIT_NONE = 0,
	MCP_KIT_CRASH,      /* ZL+ZR+A      "crash"    */
	MCP_KIT_HANG,       /* ZL+ZR+B      "hang"     */
	MCP_KIT_ERRF,       /* ZL+ZR+X      "errf"     */
	MCP_KIT_PRINT,      /* ZL+ZR+Y      "print"    */
	MCP_KIT_LISTEN,     /* ZL+ZR+Up     "listen"   */
	MCP_KIT_TONE,       /* ZL+ZR+Down   "tone"     */
	MCP_KIT_STARVE,     /* ZL+ZR+Left   "starve"   */
	MCP_KIT_SVCBREAK,   /* ZL+ZR+Right  "svcbreak" */
	MCP_KIT_ARGS,       /* ZL+ZR+Start  "args"     */
	MCP_KIT_PLANT,      /* ZL+ZR+Select "plant" (also "plant=1") */
	MCP_KIT_COUNT
} mcp_kit_cmd;

/* The command a frame asks for: ZL and ZR held, L and R not both held (L+R is the picture modes), and exactly one
 * chord button newly pressed this frame (`down`). Anything else is MCP_KIT_NONE. */
mcp_kit_cmd mcp_kit_from_chord(uint32_t held, uint32_t down);

/* SW-1b: "tone_s=<1..300>" is the looping tone (the sound tap's sitting source). The seconds, or 0 for anything else (0, 301,
 * a sign, a leading zero, junk, NULL). mcp_kit_from_arg maps a valid one to MCP_KIT_TONE. */
#define MCP_KIT_TONE_S_MAX 300
int mcp_kit_tone_seconds(const char *arg);

/* The command an argv[1] names ("crash", ..., "plant", "plant=1"); anything else is MCP_KIT_NONE. */
mcp_kit_cmd mcp_kit_from_arg(const char *arg);

/* NH-A3: the launch words "mic=1" (the microphone level line) and "qr=1" (the camera's QR line). The word's bit, or 0 for
 * anything else ("mic=2", "mic=01", "mic", NULL). Not commands: both may be on at once, and no button chord starts them.
 * Only MCPPROBE builds act on them. */
#define MCP_KIT_SENSE_MIC 1
#define MCP_KIT_SENSE_QR  2
int mcp_kit_sense_arg(const char *arg);

/* The argv[1] name of a command ("" for NONE and out of range). */
const char *mcp_kit_name(mcp_kit_cmd cmd);

/* K13 follow-up F2 (review B3): the emulator half plays the same K9b script from a seed file. Slot 0 of the frame ring hashes
 * the frame's scripted `held` (never the app's frame counter: the load time differs between console and emulator), XOR the
 * plant. */
uint32_t mcp_kit_slot0(uint32_t held, int plant);

/* When the seed script loads: on the first frame a plant was seen (the plant chord is held right after the launch and must be
 * read before the script's input replaces it), or at KIT_SCRIPT_WAIT_FRAMES when no plant came. Never twice, never without
 * the flag file. Returns 1 on the frame to load. */
#define KIT_SCRIPT_WAIT_FRAMES 600u
int mcp_kit_script_due(int have_flag, int loaded, int plant, uint32_t frame);

#endif

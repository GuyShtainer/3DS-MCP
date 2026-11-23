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

/* The command an argv[1] names ("crash", ..., "plant", "plant=1"); anything else is MCP_KIT_NONE. */
mcp_kit_cmd mcp_kit_from_arg(const char *arg);

/* The argv[1] name of a command ("" for NONE and out of range). */
const char *mcp_kit_name(mcp_kit_cmd cmd);

#endif

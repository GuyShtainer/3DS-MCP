// Kit commands of 0MCPTEST (KIT-PLAN section 2.0). Force-included only with KITCMDS=1 (and so MCPPROBE=1); the release
// build defines KITCMD(...) as nothing, so main.c's hooks vanish and the release test app is unchanged.
#ifndef MCP_KITRUN_H
#define MCP_KITRUN_H

#include <3ds.h>
#include <stdint.h>

#define KITCMD(...) __VA_ARGS__

extern volatile uint32_t g_kit_counter;   // .bss; bumped each frame (K6's variable)

void kit_init(int argc, char **argv);     // once: runs the first command any argv[i] (i >= 1) names, notes plant=1
void kit_frame(uint32_t held, uint32_t down);   // each frame: the chord, the counter, kit_target_fn once a second
void kit_draw_bottom(void);               // after the bottom screen is drawn: the plant square
void kit_exit(void);                      // at shutdown
void kit_target_fn(void);                 // called once a second (K6's breakpoint)

#endif

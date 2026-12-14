// The fixture title's own behaviour (K11-FIXTURE-FIX B1, M1). Force-included only with FIXTURE=1; the release build defines
// FIXTURE(...) as nothing, so main.c's hooks vanish and the release test app is unchanged.
#ifndef MCP_FIXTURE_H
#define MCP_FIXTURE_H

#include <stdint.h>

#define FIXTURE(...) __VA_ARGS__

// The two keys, named on the screen. Neither is part of a L+R chord (the test app's mode keys need both shoulders held).
#define FIXTURE_KEY_SAVE KEY_A      // open (formatting on failure) the save, create the ExtData, make both counters (1 when new), commit
#define FIXTURE_KEY_BUMP KEY_X      // the same, and add one to both counters

void fixture_init(void);                                // once, after the screens: reads the romfs line. Touches no save.
void fixture_frame(uint32_t held, uint32_t down, int fixture_active);   // each frame: the two keys; inactive on the still card
void fixture_draw(void);                                // after the test app's top screen text
void fixture_exit(void);                                // at shutdown

#endif

// SPDX-License-Identifier: GPL-3.0-or-later
/* The hooks of the dark screens (MODULE-NEXT-PLAN 6, 7), called from patch P16. EMPTY ON PURPOSE: the patch is what moves the
 * frozen key, so it goes in now; the bodies are our own C and can come in a later build with the same key.
 * ShellOpen also runs at system start, before the trial check: a body put here may only set a flag (as Button may), and must
 * do nothing while the screens were never turned dark. MenuFirst and MenuLast bracket every menuEnter. */
#include <3ds/types.h>

void McpLights_MenuFirst(void);
void McpLights_MenuLast(void);
void McpLights_Button(u32 notificationId);
void McpLights_ShellOpen(void);

void McpLights_MenuFirst(void)
{
}

void McpLights_MenuLast(void)
{
}

void McpLights_Button(u32 notificationId)
{
    (void)notificationId;
}

void McpLights_ShellOpen(void)
{
}

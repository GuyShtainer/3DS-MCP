/* host stub (AU3b): the two names of Luma's menu.h that mcp_early.c reads: the pad register and the pre-termination flag */
#ifndef GLUE_STUB_MENU_H
#define GLUE_STUB_MENU_H
#include "3ds.h"
u32 test_pad(void); /* the test says which keys are held now */
#define HID_PAD (test_pad())
extern bool preTerminationRequested;
#endif

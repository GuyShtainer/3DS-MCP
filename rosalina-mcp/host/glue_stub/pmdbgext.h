/* host stub (LF-2B): the PM debug calls mcp_app.c makes, modelled in test_app_glue.c */
#include "3ds.h"
Result PMDBG_GetCurrentAppInfo(FS_ProgramInfo *outProgramInfo, u32 *outPid, u32 *outLaunchFlags);
Result PMDBG_DebugNextApplicationByForce(bool debug);
Result PMDBG_RunQueuedProcess(Handle *outDebug);

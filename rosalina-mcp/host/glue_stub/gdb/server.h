/* host stub (LF-2B): the debugger server's context table as Luma 13.4 lays it out for the fields mcp_app.c reads
 * (sysmodules/rosalina/include/gdb.h and gdb/server.h). The flag values and the port search are Luma's. */
#ifndef GLUE_STUB_GDB_SERVER_H
#define GLUE_STUB_GDB_SERVER_H
#include "3ds.h"
#define MAX_DEBUG 3
#define GDB_PORT_BASE 4000
enum {
    GDB_FLAG_SELECTED = 1,
    GDB_FLAG_USED = 2,
    GDB_FLAG_ALLOCATED_MASK = GDB_FLAG_SELECTED | GDB_FLAG_USED,
    GDB_FLAG_ATTACHED_AT_START = 64
};
typedef struct GDBContext {
    u16 localPort;
    u32 flags;
    u32 pid;
    Handle debug;
} GDBContext;
typedef struct {
    bool running; /* Luma's sock_server: the debugger is on */
} sock_server;
typedef struct GDBServer {
    sock_server super;
    s32 referenceCount;
    GDBContext ctxs[MAX_DEBUG];
} GDBServer;
void GDB_LockAllContexts(GDBServer *server);
void GDB_UnlockAllContexts(GDBServer *server);
GDBContext *GDB_SelectAvailableContext(GDBServer *server, u16 minPort, u16 maxPort);
#endif

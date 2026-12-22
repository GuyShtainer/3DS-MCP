/* host stub (LF-2B, AU3b): the thread record of Luma's MyThread.h; mcp_early.c creates two threads with it, the test records the calls */
#ifndef GLUE_STUB_MYTHREAD_H
#define GLUE_STUB_MYTHREAD_H
#include "3ds.h"
typedef struct MyThread {
    void (*ep)(void);
    u8 *stacktop;
    Handle handle;
} MyThread;
Result MyThread_Create(MyThread *t, void (*entrypoint)(void), void *stack, u32 stackSize, int prio, int affinity);
#endif

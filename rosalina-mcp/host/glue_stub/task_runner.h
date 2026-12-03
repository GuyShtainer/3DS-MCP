/* host stub (LF-2B): the model runs a task at once, on the calling thread (test_app_glue.c) */
#include <stddef.h>
void TaskRunner_RunTask(void (*task)(void *argdata), void *argdata, size_t argsize);

/* host stub (AU3b): the two calls of Luma's utils.h the boot wait makes (the real isServiceUsable is a static inline over srv) */
#ifndef GLUE_STUB_UTILS_H
#define GLUE_STUB_UTILS_H
#include "3ds.h"
bool isServiceUsable(const char *name);
Result OpenProcessByName(const char *name, Handle *h);
#endif

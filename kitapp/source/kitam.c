/* SPDX-License-Identifier: GPL-3.0-or-later
 * The kit's two AM commands (see kitsys.h), alone in this file so the one rule "a file that talks to AM sends only the two
 * allowed words" (tests/test_kit_rules.py) is checkable on it. Sources: libctru am.c:88-100 and :139-153. */
#include "kitsys.h"

#include <3ds.h>
#include <string.h>

#define MEDIA_SD 1u

/* The result of one call on a handle: the send failure, else the reply's result word. */
static uint32_t finish(Result sent, const u32 *cmdbuf)
{
	if (R_FAILED(sent)) return (uint32_t)sent;
	return (uint32_t)cmdbuf[1];
}

static void hex16(uint64_t v, char out[17])
{
	static const char digits[] = "0123456789abcdef";
	int i;
	for (i = 15; i >= 0; i--) {
		out[i] = digits[v & 0xFu];
		v >>= 4;
	}
	out[16] = '\0';
}

uint32_t kitsys_am_extdata_id(uint64_t title, char out[17])
{
	Handle h = 0;
	u32 *cmdbuf;
	uint32_t rc;
	uint64_t id;
	if (out == NULL) return 0xFFFFFFFFu;
	out[0] = '\0';
	rc = (uint32_t)srvGetServiceHandle(&h, "am:u");
	if (rc != 0u) return rc;
	cmdbuf = getThreadCommandBuffer();
	cmdbuf[0] = IPC_MakeHeader(0x6, 3, 0); /* 0x000600C0 */
	cmdbuf[1] = MEDIA_SD;
	cmdbuf[2] = (u32)(title & 0xFFFFFFFFu);
	cmdbuf[3] = (u32)(title >> 32);
	rc = finish(svcSendSyncRequest(h), cmdbuf);
	id = (uint64_t)cmdbuf[2] | ((uint64_t)cmdbuf[3] << 32);
	(void)svcCloseHandle(h);
	if (rc == 0u && id != 0u) hex16(id, out);
	return rc;
}

uint32_t kitsys_am_title_info(uint64_t title, uint16_t *version, uint64_t *size)
{
	Handle h = 0;
	u32 *cmdbuf;
	uint32_t rc;
	static u64 ids[1];
	static AM_TitleInfo info[1];
	if (version == NULL || size == NULL) return 0xFFFFFFFFu;
	rc = (uint32_t)srvGetServiceHandle(&h, "am:u");
	if (rc != 0u) return rc;
	ids[0] = title;
	memset(info, 0, sizeof info);
	cmdbuf = getThreadCommandBuffer();
	cmdbuf[0] = IPC_MakeHeader(0x3, 2, 4); /* 0x00030084 */
	cmdbuf[1] = MEDIA_SD;
	cmdbuf[2] = 1u;
	cmdbuf[3] = IPC_Desc_Buffer(sizeof ids, IPC_BUFFER_R);
	cmdbuf[4] = (u32)ids;
	cmdbuf[5] = IPC_Desc_Buffer(sizeof info, IPC_BUFFER_W);
	cmdbuf[6] = (u32)info;
	rc = finish(svcSendSyncRequest(h), cmdbuf);
	(void)svcCloseHandle(h);
	if (rc == 0u) {
		*version = info[0].version;
		*size = info[0].size;
	}
	return rc;
}

/* SPDX-License-Identifier: GPL-3.0-or-later
 * See kitsys.h. Sources (all read this lane, see the K10-2b report): libctru am.c:88-100 and :139-153, cfgu.c:50-60,
 * svc.h:698-730 and :1181; Luma GetProcessInfo.c:30-100 (type 0x10001 is the title id), GetSystemInfo.c:61 and :218-222,
 * plgloader.c:136-250, hbldr.c:368-415. */
#include "kitsys.h"
#include "kitrules.h"

#include <3ds.h>
#include <string.h>

#define KIT_TAG_SALT 0x4B49543Au /* "KIT:": the kit's fixed salt (KIT-PLAN section 6 Q25) */
#define MEDIA_SD 1u
#define PROC_INFO_TITLE_ID 0x10001u
#define SYSINFO_CONFIG 0x10000u
#define SYSINFO_KEXT 0x20000u
#define CONFIG_BIT_PATCHGAMES 2u
#define PLG_PATH_BUF 256u
#define PLG_CFG_WORDS 32u
#define HB_PATH_BUF 256u
#define HB_ARGV_BUF 0x400u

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

uint32_t kitsys_console_tag(char out[17])
{
	Handle h = 0;
	u32 *cmdbuf;
	uint32_t rc;
	if (out == NULL) return 0xFFFFFFFFu;
	rc = (uint32_t)srvGetServiceHandle(&h, "cfg:u");
	if (rc != 0u) return rc;
	cmdbuf = getThreadCommandBuffer();
	cmdbuf[0] = IPC_MakeHeader(0x3, 1, 0); /* 0x00030040: GenHashConsoleUnique */
	cmdbuf[1] = KIT_TAG_SALT;
	rc = finish(svcSendSyncRequest(h), cmdbuf);
	if (rc == 0u) hex16((uint64_t)cmdbuf[2] | ((uint64_t)cmdbuf[3] << 32), out);
	(void)svcCloseHandle(h);
	return rc;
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

/* Fails closed (K10-FIX M2): a process that cannot be opened or read, a list bigger than the room given, or a list
 * that lacks this app's own title id (the self-check that the list is real) is a failure word, never a short list.
 * The decision itself is kitrules_process_list_ok (host-tested). */
uint32_t kitsys_running(uint64_t *ids, unsigned cap, unsigned *n)
{
	u32 pids[KITSYS_MAX_PROCS];
	s32 count = 0;
	s32 i;
	Result rc;
	s64 self = 0;
	unsigned failed = 0;
	if (ids == NULL || n == NULL) return 0xFFFFFFFFu;
	*n = 0;
	if (R_FAILED(svcGetProcessInfo(&self, CUR_PROCESS_HANDLE, PROC_INFO_TITLE_ID))) return 0xFFFFFFFCu;
	rc = svcGetProcessList(&count, pids, (s32)KITSYS_MAX_PROCS);
	if (R_FAILED(rc)) return (uint32_t)rc;
	if (count < 0 || count > (s32)KITSYS_MAX_PROCS) return 0xFFFFFFFEu;
	if ((unsigned)count > cap) return 0xFFFFFFFBu;
	for (i = 0; i < count; i++) {
		Handle proc = 0;
		s64 title = 0;
		if (R_FAILED(svcOpenProcess(&proc, pids[i]))) { failed++; continue; }
		if (R_SUCCEEDED(svcGetProcessInfo(&title, proc, PROC_INFO_TITLE_ID))) ids[(*n)++] = (uint64_t)title;
		else failed++;
		(void)svcCloseHandle(proc);
	}
	return kitrules_process_list_ok(ids, *n, failed, (uint64_t)self) ? 0u : 0xFFFFFFFDu;
}

int kitsys_game_patching(void)
{
	s64 out = 0;
	if (R_FAILED(svcGetSystemInfo(&out, SYSINFO_KEXT, 0)) || out != 1) return 0;
	out = 0;
	if (R_FAILED(svcGetSystemInfo(&out, SYSINFO_CONFIG, 3))) return 0;
	return ((out >> CONFIG_BIT_PATCHGAMES) & 1) != 0 ? 1 : 0;
}

uint32_t kitsys_plg_enabled(int *on)
{
	Handle h = 0;
	u32 *cmdbuf;
	uint32_t rc;
	if (on == NULL) return 0xFFFFFFFFu;
	*on = 0;
	rc = (uint32_t)svcConnectToPort(&h, "plg:ldr");
	if (rc != 0u) return rc;
	cmdbuf = getThreadCommandBuffer();
	cmdbuf[0] = IPC_MakeHeader(2, 0, 0);
	rc = finish(svcSendSyncRequest(h), cmdbuf);
	if (rc == 0u) *on = cmdbuf[2] != 0u ? 1 : 0;
	(void)svcCloseHandle(h);
	return rc;
}

uint32_t kitsys_plg_next(uint32_t low_title, const char *path)
{
	static char pbuf[PLG_PATH_BUF];
	static u32 cfg[PLG_CFG_WORDS];
	Handle h = 0;
	u32 *cmdbuf;
	uint32_t rc;
	if (path == NULL || strlen(path) >= PLG_PATH_BUF) return 0xFFFFFFFFu;
	memset(pbuf, 0, sizeof pbuf);
	memset(cfg, 0, sizeof cfg);
	strncpy(pbuf, path, PLG_PATH_BUF - 1u);
	rc = (uint32_t)svcConnectToPort(&h, "plg:ldr");
	if (rc != 0u) return rc;
	cmdbuf = getThreadCommandBuffer();
	cmdbuf[0] = IPC_MakeHeader(4, 2, 4);
	cmdbuf[1] = 0u; /* noFlash 0, strategy 0, persistent 0 (never 1: kitrules_plg_ok) */
	cmdbuf[2] = low_title;
	cmdbuf[3] = IPC_Desc_Buffer(sizeof pbuf, IPC_BUFFER_R);
	cmdbuf[4] = (u32)pbuf;
	cmdbuf[5] = IPC_Desc_Buffer(sizeof cfg, IPC_BUFFER_R);
	cmdbuf[6] = (u32)cfg;
	rc = finish(svcSendSyncRequest(h), cmdbuf);
	(void)svcCloseHandle(h);
	return rc;
}

/* One hb:ldr call carrying a static buffer: header word, the descriptor (id 0 for the target, id 1 for argv) and the pointer. */
static uint32_t hb_send(Handle h, u32 header, const void *buf, size_t size, unsigned buffer_id)
{
	u32 *cmdbuf = getThreadCommandBuffer();
	cmdbuf[0] = header;
	cmdbuf[1] = IPC_Desc_StaticBuffer(size, buffer_id);
	cmdbuf[2] = (u32)buf;
	return finish(svcSendSyncRequest(h), cmdbuf);
}

/* argv as the 3dsx loader reads it: a u32 count, then the NUL-terminated strings (argv[0] is "sdmc:" and the target). */
static int hb_argv(u8 *buf, size_t cap, const char *path, const char *argv)
{
	size_t at = 4u;
	u32 argc = 0;
	const char *p = argv;
	char first[HB_PATH_BUF + 8u];
	size_t n;
	memset(buf, 0, cap);
	n = strlen(path);
	if (n + 6u > sizeof first) return 0;
	memcpy(first, "sdmc:", 5u);
	memcpy(first + 5u, path, n + 1u);
	n = strlen(first) + 1u;
	if (at + n > cap) return 0;
	memcpy(buf + at, first, n);
	at += n;
	argc = 1u;
	while (*p != '\0') {
		size_t len = 0;
		while (*p == ' ') p++;
		while (p[len] != '\0' && p[len] != ' ') len++;
		if (len == 0u) break;
		if (at + len + 1u > cap) return 0;
		memcpy(buf + at, p, len);
		at += len + 1u; /* the buffer was zeroed: the NUL is there */
		argc++;
		p += len;
	}
	memcpy(buf, &argc, sizeof argc);
	return 1;
}

uint32_t kitsys_hb_target(const char *path, const char *argv)
{
	static u8 tbuf[HB_PATH_BUF];
	static u8 abuf[HB_ARGV_BUF];
	Handle h = 0;
	uint32_t rc;
	if (path == NULL || argv == NULL || strlen(path) >= HB_PATH_BUF) return 0xFFFFFFFFu;
	memset(tbuf, 0, sizeof tbuf);
	memcpy(tbuf, path, strlen(path));
	if (!hb_argv(abuf, sizeof abuf, path, argv)) return 0xFFFFFFFDu;
	rc = (uint32_t)svcConnectToPort(&h, "hb:ldr");
	if (rc != 0u) return rc;
	rc = hb_send(h, IPC_MakeHeader(2, 0, 2), tbuf, sizeof tbuf, 0);
	if (rc == 0u) rc = hb_send(h, IPC_MakeHeader(3, 0, 2), abuf, sizeof abuf, 1);
	(void)svcCloseHandle(h);
	return rc;
}

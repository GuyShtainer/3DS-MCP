#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Worst stack path per thread entry, from GCC's call-graph files (PLAN section 12, glue rule; N-13).

The build compiles Rosalina with `-fstack-usage -fcallgraph-info=su`; GCC writes one `<object>.ci` file (VCG text) per
object. Each node is a function with its frame size (`N bytes (static)`) and each edge is a call. This tool adds the
frames along every path from a thread's entry function and fails when:

  * a thread's worst path is over `--percent` (default 60) of its stack;
  * the graph reachable from an entry has a cycle (recursion is banned, C golden rule 1);
  * a frame is not static, or the function has dynamic objects (alloca, VLA);
  * a callee has no frame figure (a library function: no `.ci`) and is not in ALLOW_EXTERNAL;
  * a call is indirect (shown as `__indirect_call`) and the caller is not in ALLOW_INDIRECT;
  * an entry named in the entries file is not in the graph.

LTO (WO-2 bytes lane, review S1): the cold files are built with `-flto -flto-partition=one`, so their frames are in one
`rosalina.elf.ltrans0.ltrans.ci` instead of per-object files. Its local functions are titled `<tmp>\\ccX.ltrans0.o:name.suffix`.
The tool maps that to `lto:name.suffix` (every suffix kept, so two `put_dec` copies stay two nodes), treats a
`shape : triangle` node (an ICF alias) with exactly one edge as a frame-0 hop to its target, resolves an entry or an
allow-list name from the exact name, else `lto:`+name, else a unique `lto:`+name+`.suffix`, and matches ALLOW_INDIRECT
and ALLOW_EXTERNAL on an LTO node's base name only when that base is unique in the graph. It fails on two ltrans `.ci`
files or any `ltrans1`..`ltransN` (the link must use `-flto-partition=one`), on an LTO node with no frame that is not
an alias, and on a dynamic frame, as for any node.

Entries file: one line per thread, `entry_function stack_bytes [debug [optional | MCP_SWITCH]]`, `entry_function stack_bytes optional` or `entry_function stack_bytes MCP_SWITCH`
(every mode, skipped when its function is not built: a thread of a switch the release build may or may not hold); `#` starts a comment.
A line with `debug` is checked only with `--mode debug`. `debug optional` is skipped when its function is not built.
`debug MCP_SWITCH` (SZ-1) belongs to one build switch of a debug set: with `--switches` it is required when the set
holds the switch, skipped when the function is absent and the set lacks it, and an error when the function is built
although the set lacks the switch. Without `--switches` every such line is required.
`entry_function stack_bytes MCP_SWITCH` (LF-6b) is the same tie in every mode: a release build that holds the switch (release +
MCP_LAUNCH) must carry and check the function too, a build without the switch must not carry it.

Usage: stack_sum.py --ci-dir DIR --entries FILE [--mode release|debug] [--switches "MCP_A MCP_B"] [--percent 60]
Pure Python, standard library only (the build host runs it under Python 3.10).
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

INDIRECT = "__indirect_call"

# A callee with no `.ci` (libctru, newlib, compiler support) has no figure from GCC. Each entry is an upper bound in
# bytes with its reason. Checked against libctru 2.7.1-1 disassembly, 2026-11-18 (the Opus line review of M0b-1: the
# push plus `sub sp` of each wrapper): the figures are upper bounds and none is too low. The build prints every
# external callee that shows up.
_SVC = (16, "libctru SVC stub (assembly, pushes at most the argument registers)")
_IPC = (160, "libctru IPC wrapper: command buffer in TLS plus one SVC; small frame (estimate)")
# The AM wrappers added for the H1a probes (G0 2026-11-18). Read in libctru's source (libctru/source/services/am.c, the
# same 2.7.1 tree as the pins): each body is `u32 *cmdbuf = getThreadCommandBuffer()`, about five stores into it, one
# svcSendSyncRequest on amHandle, and a return of cmdbuf[1]. No array or buffer local; the largest are AM_GetTicketList
# and AM_GetTitleList with four arguments. Such a function pushes at most r4-r8 plus lr (24 B) and one small `sub sp`,
# so 160 B (the _IPC bound) is far above it.
_AM = (160, "libctru am.c wrapper: command-buffer pointer, a few stores, one svcSendSyncRequest, no array local")
_INIT = (320, "libctru service init/exit: srvGetServiceHandle plus a lock (estimate)")
_LIBC = (96, "newlib string/memory routine, leaf (estimate)")
ALLOW_EXTERNAL: dict[str, tuple[int, str]] = {
    "svcSleepThread": _SVC, "svcWaitSynchronization": _SVC, "svcCloseHandle": _SVC, "svcCreateThread": _SVC, "svcDuplicateHandle": _SVC,
    "svcExitThread": _SVC, "svcGetSystemTick": _SVC, "svcGetProcessorID": _SVC, "svcControlMemory": _SVC,
    "svcControlMemoryEx": _SVC, "svcSendSyncRequest": _SVC, "svcCreateMemoryBlock": _SVC, "svcBreak": _SVC,
    "svcGetSystemInfo": _SVC, "svcGetProcessList": _SVC, "svcOpenProcess": _SVC, "svcGetProcessInfo": _SVC, "svcKernelSetState": _SVC, "svcCreateEvent": _SVC, "svcSignalEvent": _SVC, "svcClearEvent": _SVC,
    "svcArbitrateAddress": _SVC, "svcArbitrateAddressNoTimeout": _SVC, "svcGetThreadId": _SVC,
    "svcCreateMutex": _SVC, "svcReleaseMutex": _SVC, "svcOutputDebugString": _SVC,
    "svcGetProcessDebugEvent": _SVC, "svcContinueDebugEvent": _SVC,  # LF-7a: release_debug
    "FSUSER_OpenFileDirectly": _IPC, "FSUSER_OpenArchive": _IPC, "FSUSER_CloseArchive": _IPC,
    "FSUSER_CreateDirectory": _IPC, "FSFILE_Close": _IPC, "FSFILE_GetSize": _IPC, "FSFILE_SetSize": _IPC,
    "FSFILE_Read": _IPC, "FSFILE_Write": _IPC, "FSFILE_Flush": _IPC,
    "LightEvent_Wait": (64, "libctru synchronization.c, atomics plus svcArbitrateAddress, no array local (estimate); reached from Luma TaskRunner"),
    "LightEvent_Signal": (64, "libctru synchronization.c: an atomic update plus svcArbitrateAddress, no array local (estimate); reached from Luma's TaskRunner_RunTask"),
    "fsMakePath": (64, "libctru path builder, leaf (estimate)"),
    "psInit": _INIT, "psExit": _INIT, "PS_GenerateRandomBytes": _IPC,
    "ptmuInit": _INIT, "ptmuExit": _INIT, "PTMU_GetBatteryLevel": _IPC, "PTMU_GetBatteryChargeState": _IPC,
    "mcuHwcInit": _INIT, "mcuHwcExit": _INIT, "MCUHWC_GetBatteryLevel": _IPC, "MCUHWC_ReadRegister": _IPC,
    "amInit": _INIT, "amExit": _INIT, "AM_GetTitleCount": _IPC, "AM_StartCiaInstall": _IPC,
    "AM_CancelCIAInstall": _IPC, "AM_GetPendingTitleList": _IPC,
    "AM_DeletePendingTitle": _AM, "AM_DeleteTicket": _AM, "AM_DeleteTitle": _AM, "AM_FinishCiaInstall": _AM,
    "AM_GetTicketCount": _AM, "AM_GetTicketList": _AM, "AM_GetTitleList": _AM,
    "AM_QueryAvailableExternalTitleDatabase": _AM,
    # M7-1 (mcp_am.c): same libctru am.c shape, one command buffer plus one svcSendSyncRequest, no array local.
    "AM_DeleteUserTitle": _AM, "AM_GetTitleInfo": _AM, "AM_GetTitleProductCode": _AM,
    "srvSetBlockingPolicy": (32, "libctru, sets one flag"),
    "memcpy": _LIBC, "memset": _LIBC, "memmove": _LIBC, "memcmp": _LIBC, "strlen": _LIBC, "strcmp": _LIBC,
    "strncpy": _LIBC, "strncmp": _LIBC, "strcpy": _LIBC, "strnlen": _LIBC, "strchr": _LIBC, "memchr": _LIBC, "strrchr": _LIBC,
    "__aeabi_memcpy": _LIBC, "__aeabi_memset": _LIBC, "__aeabi_memclr": _LIBC, "__aeabi_memcpy4": _LIBC,
    "__aeabi_memclr4": _LIBC, "__aeabi_uidiv": (16, "libgcc division helper, leaf"),
    "__aeabi_uidivmod": (16, "libgcc division helper, leaf"), "__aeabi_uldivmod": (64, "libgcc 64-bit division helper"),
    "__aeabi_idiv": (16, "libgcc division helper, leaf"), "__aeabi_idivmod": (16, "libgcc division helper, leaf"),
    "__aeabi_ldivmod": (64, "libgcc 64-bit division helper"),
    "svcFlushProcessDataCache": _SVC, "NDMU_EnterExclusiveState": _IPC, "NDMU_LockState": _IPC,
    "NDMU_UnlockState": _IPC, "NDMU_LeaveExclusiveState": _IPC, "ndmuExit": _INIT, "ndmuInit": _INIT, "srvGetServiceHandle": _INIT, "srvIsServiceRegistered": _IPC,
    "RecursiveLock_Lock": (64, "libctru, loop around SVC stubs (estimate)"),
    "RecursiveLock_Unlock": (64, "libctru, loop around SVC stubs (estimate)"),
    "_net_convert_error": (16, "minisoc/libctru error mapper, leaf (estimate)"),
    "hidScanInput": (64, "Luma hid wrapper, reads shared memory (estimate)"),
    "hidKeysDown": (16, "returns one stored word"), "hidKeysDownRepeat": (16, "returns one stored word"),
    "LightLock_Init": (16, "libctru, one store"), "LightLock_Lock": (48, "libctru, loop around SVC stubs"),
    "LightLock_Unlock": (48, "libctru, loop around SVC stubs"),
    "svcFlushDataCacheRange": _SVC,
    "svcCustomBackdoor": _SVC,
    "FSUSER_RenameFile": _IPC,
    "FSUSER_RenameDirectory": _IPC,
    "utf16_to_utf8": _LIBC,
    "FSDIR_Read": _IPC,
    "FSUSER_DeleteFile": _IPC,
    "FSUSER_DeleteDirectory": _IPC,
    "osGetTime": _IPC,
    "FSUSER_OpenDirectory": _IPC,
    "FSDIR_Close": _IPC,
    "FSUSER_GetSdmcArchiveResource": _IPC,
    "APT_HardwareResetAsync": _IPC,
    # The power off (item 320). libctru srv.o disassembled 2026-12-30: push {r4, lr} (8 B), no sub sp, one svcSendSyncRequest.
    "srvPublishToSubscriber": _IPC,
    "nwmExtInit": _INIT, "nwmExtExit": _INIT, "NWMEXT_ControlWirelessEnabled": _IPC,
    "acInit": _INIT, "acExit": _INIT, "ACU_GetWifiStatus": _IPC, "ACU_GetStatus": _IPC, # WO-2: the association check of the wireless off
    "PMDBG_GetCurrentAppInfo": _IPC, "pmDbgGetSessionHandle": _IPC,
    # SN-1 sensor probes (review S6). Each wrapper below is one command-buffer body plus one svcSendSyncRequest, as read in the
    # pinned libctru 2.7.1 sources (services/cam.c, hid.c, ir.c, ptmu.c; no array local), so the _IPC bound covers it. camInit,
    # iruInit and their exits open or close a service session and a few handles (the _INIT estimate).
    "CAMU_Activate": _IPC, "CAMU_ClearBuffer": _IPC, "CAMU_GetMaxBytes": _IPC, "CAMU_IsBusy": _IPC, "CAMU_SetAutoExposure": _IPC, "CAMU_SetAutoWhiteBalance": _IPC, "CAMU_SetFrameRate": _IPC, "CAMU_SetNoiseFilter": _IPC, "CAMU_SetOutputFormat": _IPC, "CAMU_SetReceiving": _IPC, "CAMU_SetSize": _IPC, "CAMU_SetTransferBytes": _IPC, "CAMU_SetTrimming": _IPC, "CAMU_StartCapture": _IPC, "CAMU_StopCapture": _IPC,
    "IRU_GetRecvFinishedEvent": _IPC, "IRU_SetBitRate": _IPC, "IRU_Shutdown": _IPC, "IRU_StartRecvTransfer": _IPC, "IRU_WaitRecvTransfer": _IPC,
    "HIDUSER_EnableAccelerometer": _IPC, "HIDUSER_DisableAccelerometer": _IPC, "HIDUSER_EnableGyroscope": _IPC,
    "HIDUSER_DisableGyroscope": _IPC, "PTMU_GetStepHistory": _IPC, "PTMU_GetTotalStepCount": _IPC,
    "camInit": _INIT, "camExit": _INIT, "iruInit": _INIT, "iruExit": _INIT,
    # M5-1 arming (Guy 2026-11-23, "Allow, as before"): reached from mcp_work through mcp_arm.c and upstream
    # input_redirection.c (InputRedirection_DoOrUndoPatches) and the debugger start. SVC stubs as above;
    # PMDBG_RunQueuedProcess is one libctru pmdbg command buffer plus one svcSendSyncRequest (the _IPC bound).
    "svcConvertVAToPA": _SVC, "svcMapProcessMemoryEx": _SVC, "svcUnmapProcessMemoryEx": _SVC,
    "svcInvalidateEntireInstructionCache": _SVC, "svcWaitSynchronizationN": _SVC,
    "PMDBG_RunQueuedProcess": _IPC, "PMAPP_TerminateTitle": _IPC, "PMDBG_DebugNextApplicationByForce": _IPC,
    "RecursiveLock_Init": (64, "libctru, a few stores (estimate, as RecursiveLock_Lock)"),
    "svcControlService": _SVC, "svcInvalidateProcessDataCache": _SVC,
    # CLOCK_SET: plat_clock_get and Luma's ntpSetTimeDate. Disassembled from the pinned libctru.a (2026-12-29): each of
    # these pushes at most r4-r6 plus lr and has no `sub sp`, so the _INIT and _IPC bounds are far above them.
    "ptmSysmInit": _INIT, "ptmSysmExit": _INIT, "ptmSetsInit": _INIT, "ptmSetsExit": _INIT, "cfguInit": _INIT, "cfguExit": _INIT,
    "PTMSYSM_GetRtcTime": _IPC, "PTMSYSM_SetRtcTime": _IPC, "PTMSYSM_SetUserTime": _IPC, "PTMSETS_SetSystemTime": _IPC,
    "CFG_SetConfigInfoBlk4": _IPC, "CFG_UpdateConfigSavegame": _IPC,
}

# A caller that makes an indirect call, with why that is accepted. The callee is not a graph edge, so its own stack
# is covered only if it is also an entry in the entries file (thread entry points are, by design).
ALLOW_INDIRECT: dict[str, str] = {
    "cmd_selftest": "debug builds: calls the CmdCtx.selftest_glue hook (McpPlat_RunSelftestGlue: one lock, a few stores, no deep call; M2-2)",
    "fsseq_list_recover": "calls the validate callback it is given (the ini or grants parser, a pure function with a small frame; M2-2)",
    "McpProbe_ThreadMain": "starts a probe through a table of probe functions; each probe is also an entry in the entries file",
    # M8b: the stream arena hooks (StreamCtx.take / give, set by the glue; each is a one-line arena take or give). The glue lane adds the mcp_enc entry and the JPEG sink callers (mj_begin, mj_feed,
    # mj_end call the sink through a pointer) when it builds the thread.
    "stream_hook_take": "calls the stream arena's take hook (cmd_stream.c, kept out of line for this check)",
    "stream_hook_give": "calls the stream arena's give hook (cmd_stream.c, kept out of line for this check)",
    # S1-1: the burst arena hooks (CmdCtx.burst_take / burst_give / held_total, set by the glue; each is a one-line ledger call).
    "bsend_end": "calls the burst arena's give hook (cmd_shot.c)",
    "bsend_begin_burst": "calls the burst arena's take hook (cmd_shot.c)",
    "run_shot": "calls the held_total hook, a one-line ledger read (cmd_shot.c)",
    "cmd_shot": "run_shot inlined: the held_total hook (cmd_shot.c)",
    "selftest_bulk": "the burst start or end inlined: the arena take / give hooks (cmd_sys.c)",
    "bsend_capture": "stops a burst on the floor: the arena give hook (cmd_shot.c)",
    "bulk_send_pump": "ends a burst: the arena give hook (session.c)",
    "session_wipe": "ends a burst with the connection: the arena give hook (session.c)",
    # M8b-2: the JPEG encoder's write callback reaches the sink through a pointer (vendor JPEGENC.c calls pfnWrite from its
    # flush paths; jpeg.c's write_cb calls the sink, a bounded copy into the 64 KB output arena in cmd_shot.c / cmd_stream.c).
    "JPEGEncodeEnd": "flushes through pfnWrite -> write_cb -> the sink (vendor JPEGENC.c, jpeg.c)",
    "JPEGAddMCU": "flushes through pfnWrite -> write_cb -> the sink (vendor JPEGENC.c, jpeg.c)",
    "JPEGEncodeBegin": "writes the headers through pfnWrite -> write_cb -> the sink (vendor JPEGENC.c, jpeg.c)",
    "write_cb": "calls the sink through a pointer (jpeg.c); the sink is a bounded copy",
    "mj_begin": "the sink call, inlined (jpeg.c)",
    "mj_feed": "the sink call, inlined (jpeg.c)",
    "mj_end": "the sink call, inlined (jpeg.c)",
}


class StackError(ValueError):
    """The graph or a path broke a rule; the message names the function."""


@dataclass
class Node:
    """One function: its frame size in bytes (None when GCC gave no figure) and its callees."""

    name: str
    frame: int | None = None
    dynamic_objects: int = 0
    dynamic_frame: bool = False
    alias: bool = False  # an LTO ICF alias (`shape : triangle`): no frame, one edge to the function it was folded into
    callees: set[str] = field(default_factory=set)


Graph = dict[str, Node]

_BLOCK = re.compile(r"\b(node|edge)\s*:\s*\{(.*?)\}", re.S)
_TITLE = re.compile(r'\btitle\s*:\s*"([^"]*)"')
_LABEL = re.compile(r'\blabel\s*:\s*"((?:[^"\\]|\\.)*)"')
_SRC = re.compile(r'\bsourcename\s*:\s*"([^"]*)"')
_DST = re.compile(r'\btargetname\s*:\s*"([^"]*)"')
_FRAME = re.compile(r"(\d+) bytes \((static|dynamic|dynamic,bounded)\)")
_DYNOBJ = re.compile(r"(\d+) dynamic objects")
_SHAPE = re.compile(r"\bshape\s*:\s*(\w+)")
# `<tmp>\ccX.ltrans0.o:Foo`: anchored on `.ltrans<N>.o:`, never on the first colon (the path has a drive colon)
_LTRANS = re.compile(r"^.*?\.ltrans(\d+)\.o:(.+)$", re.S)
LTO = "lto:"


def lto_title(title: str) -> str:
    """The graph key of a title: `lto:<rest>` for an ltrans-local function (suffix kept), else the title unchanged."""
    match = _LTRANS.match(title)
    if match is None:
        return title
    if match.group(1) != "0":
        raise StackError(f"ltrans{match.group(1)} node {title[:60]!r}: the link must use -flto-partition=one")
    return LTO + match.group(2)


def parse_ci(text: str, graph: Graph | None = None) -> Graph:
    """Parse one `.ci` file into `graph` (a new one when None). Functions with the same name in two files are merged
    to the larger frame and the union of callees, which can only over-estimate."""
    graph = {} if graph is None else graph
    for kind, body in _BLOCK.findall(text):
        if kind == "node":
            _add_node(graph, body)
        else:
            src, dst = _SRC.search(body), _DST.search(body)
            if src is None or dst is None:
                raise StackError(f"edge without source or target: {body.strip()[:60]!r}")
            src_name, dst_name = lto_title(src.group(1)), lto_title(dst.group(1))
            graph.setdefault(src_name, Node(src_name)).callees.add(dst_name)
            graph.setdefault(dst_name, Node(dst_name))
    return graph


def _add_node(graph: Graph, body: str) -> None:
    title = _TITLE.search(body)
    if title is None:
        raise StackError(f"node without a title: {body.strip()[:60]!r}")
    name = lto_title(title.group(1))
    node = graph.setdefault(name, Node(name))
    shape = _SHAPE.search(body)
    if shape is not None and shape.group(1) == "triangle":
        node.alias = True
    label = _LABEL.search(body)
    text = label.group(1).replace("\\n", "\n") if label else ""
    frame = _FRAME.search(text)
    if frame is not None:
        size = int(frame.group(1))
        node.frame = size if node.frame is None else max(node.frame, size)
        node.dynamic_frame = node.dynamic_frame or frame.group(2) != "static"
    dyn = _DYNOBJ.search(text)
    if dyn is not None:
        node.dynamic_objects = max(node.dynamic_objects, int(dyn.group(1)))


def load_dir(ci_dir: Path) -> Graph:
    """Parse every `*.ci` under ci_dir. Fails when there are none (a build without the flag must not pass)."""
    files = sorted(ci_dir.rglob("*.ci"))
    if not files:
        raise StackError(f"no .ci files under {ci_dir}: was the build made with -fcallgraph-info=su?")
    ltrans = [f for f in files if ".ltrans" in f.name]
    if len(ltrans) > 1 or any(re.search(r"\.ltrans[1-9]", f.name) for f in ltrans):
        raise StackError(f"{len(ltrans)} ltrans .ci files ({', '.join(f.name for f in ltrans)}): the link must use -flto-partition=one")
    graph: Graph = {}
    for path in files:
        parse_ci(path.read_text(encoding="utf-8", errors="replace"), graph)
    return graph


def _has_figure(node: Node) -> bool:
    return node.frame is not None or node.alias


def find_node(graph: Graph, name: str) -> str | None:
    """The graph key for an entry name: the exact name, else `lto:`+name, else a unique `lto:`+name+`.suffix`. None when
    none of them has a frame figure; StackError when more than one LTO node matches."""
    if name in graph and _has_figure(graph[name]):
        return name
    prefix = LTO + name
    found = [t for t, node in graph.items() if _has_figure(node) and (t == prefix or t.startswith(prefix + "."))]
    if len(found) > 1:
        raise StackError(f"entry {name} matches {len(found)} LTO nodes ({', '.join(sorted(found))}): ambiguous")
    if found:
        return found[0]
    # LF-2B: a static function of a cold-compiled file is titled `<file>.c:name` (the glue's disarm_task)
    local = [t for t, node in graph.items() if _has_figure(node) and t.endswith(".c:" + name)]
    if len(local) > 1:
        raise StackError(f"entry {name} matches {len(local)} file-local nodes ({', '.join(sorted(local))}): ambiguous")
    return local[0] if local else None


def _base(title: str) -> str:
    """The source name of a node: the `lto:` prefix and the `.lto_priv.N` / `.constprop.N` / `.isra.N` suffix removed."""
    return title[len(LTO):].split(".", 1)[0] if title.startswith(LTO) else title


def worst_path(graph: Graph, entry: str) -> tuple[int, list[str]]:
    """The largest sum of frames on any path from `entry`, and that path. Raises StackError on a cycle, a
    non-static frame, dynamic objects, an unknown callee or a bad indirect call."""
    resolved = find_node(graph, entry)
    if resolved is None:
        raise StackError(f"entry {entry} is not in the call graph (or has no frame figure)")
    bases: dict[str, int] = {}
    for title in graph:
        bases[_base(title)] = bases.get(_base(title), 0) + 1
    memo: dict[str, tuple[int, list[str]]] = {}
    return _walk(graph, resolved, memo, [], bases)


def _allowed(table: dict, name: str, bases: dict[str, int]):  # noqa: ANN202 (the table's value type differs)
    """The table's value for `name`: an exact name, or an LTO node whose base name is in the table and unique in the graph."""
    if name in table:
        return table[name]
    if name.startswith(LTO) and _base(name) in table and bases.get(_base(name)) == 1:
        return table[_base(name)]
    return None


def _walk(graph: Graph, name: str, memo: dict[str, tuple[int, list[str]]], active: list[str], bases: dict[str, int]) -> tuple[int, list[str]]:
    if name in active:
        raise StackError("cycle (recursion): " + " -> ".join([*active[active.index(name):], name]))
    if name in memo:
        return memo[name]
    own, kind = _own_cost(graph, name, active, bases)
    best: tuple[int, list[str]] = (0, [])
    if kind == "defined":
        for callee in sorted(graph[name].callees):
            if callee == INDIRECT:
                if _allowed(ALLOW_INDIRECT, name, bases) is None:
                    raise StackError(f"indirect call in {name}, which is not on the allow list")
                continue
            sub = _walk(graph, callee, memo, [*active, name], bases)
            if sub[0] > best[0]:
                best = sub
    memo[name] = (own + best[0], [name, *best[1]])
    return memo[name]


def _own_cost(graph: Graph, name: str, active: list[str], bases: dict[str, int]) -> tuple[int, str]:
    node = graph[name]
    if node.frame is None:
        if node.alias:
            if len(node.callees) != 1:
                raise StackError(f"{name} is an LTO alias with {len(node.callees)} edges, not one")
            return 0, "defined"
        if name.startswith(LTO):
            raise StackError(f"{name} is an LTO node with no frame figure and is not an alias (via {' -> '.join(active) or 'entry'})")
        allowed = _allowed(ALLOW_EXTERNAL, name, bases)
        if allowed is None:
            raise StackError(f"callee {name} has no frame figure and is not on the allow list (via {' -> '.join(active) or 'entry'})")
        return allowed[0], "external"
    if node.dynamic_frame or node.dynamic_objects:
        raise StackError(f"{name} has a dynamic frame or dynamic objects (alloca/VLA)")
    return node.frame, "defined"


# Entries marked `optional` (S1-2): a probe behind its own build switch, off by default. If its function is not in the
# call graph the switch is off and the line is reported as "skip"; a present one is checked like any other.
OPTIONAL: set[str] = set()
# Entries tied to one switch (`name bytes debug MCP_SWITCH`), filled by read_entries (SZ-1, PLAN 3.5).
REQUIRES: dict[str, str] = {}


def read_entries(path: Path, mode: str) -> list[tuple[str, int]]:
    """Entries to check in `mode`: lines `name bytes [debug]`; `debug` lines are skipped in release mode."""
    entries: list[tuple[str, int]] = []
    REQUIRES.clear()
    OPTIONAL.clear()
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.split("#", 1)[0].split()
        if not line:
            continue
        is_switch = len(line) == 4 and re.fullmatch(r"MCP_[A-Z0-9_]+", line[3]) is not None
        both_optional = len(line) == 3 and line[2] == "optional"  # LF-2B: checked in every mode, skipped when not built
        tied_all = len(line) == 3 and re.fullmatch(r"MCP_[A-Z0-9_]+", line[2]) is not None
        if len(line) not in (2, 3, 4) or (len(line) >= 3 and line[2] != "debug" and not both_optional and not tied_all) or (len(line) == 4 and line[3] != "optional" and not is_switch):
            raise StackError(f"{path}:{number}: expected 'name bytes [debug [optional | MCP_SWITCH] | optional]'")
        if tied_all:  # LF-6b: tied to a switch, checked in every mode
            REQUIRES[line[0]] = line[2]
            entries.append((line[0], int(line[1], 0)))
            continue
        if both_optional:
            OPTIONAL.add(line[0])
            entries.append((line[0], int(line[1], 0)))
            continue
        if len(line) >= 3 and mode != "debug":
            continue
        if len(line) == 4 and is_switch:
            REQUIRES[line[0]] = line[3]
        elif len(line) == 4:
            OPTIONAL.add(line[0])
        entries.append((line[0], int(line[1], 0)))
    if not entries:
        raise StackError(f"{path}: no entries for mode {mode}")
    return entries


def _switch_line(graph: Graph, name: str, switch: str, switches: set[str]) -> str | None:
    """The report line for an entry tied to `switch` when the answer needs no walk, else None (walk it)."""
    built = find_node(graph, name) is not None
    if switch in switches:
        return None  # required: the walk fails when it is not in the graph
    if built:
        return f"FAIL {name}: built although the set lacks {switch}"
    return f"skip {name}: not built (the set lacks {switch})"


def check(graph: Graph, entries: list[tuple[str, int]], percent: int, switches: set[str] | None = None) -> list[str]:
    """One report line per entry; a line starting FAIL means the check failed. `switches` is the debug set's list."""
    lines: list[str] = []
    for name, stack in entries:
        limit = stack * percent // 100
        if switches is not None and name in REQUIRES:
            try:
                early = _switch_line(graph, name, REQUIRES[name], switches)
            except StackError as err:
                early = f"FAIL {name}: {err}"
            if early is not None:
                lines.append(early)
                continue
        try:
            optional_absent = name in OPTIONAL and find_node(graph, name) is None
        except StackError as err:
            lines.append(f"FAIL {name}: {err}")
            continue
        if optional_absent:
            lines.append(f"skip {name}: not built (its MCP_PROBE_ switch is off)")
            continue
        try:
            worst, path = worst_path(graph, name)
        except StackError as err:
            lines.append(f"FAIL {name}: {err}")
            continue
        verdict = "ok  " if worst <= limit else "FAIL"
        lines.append(f"{verdict} {name}: worst {worst} B of {limit} B ({percent}% of {stack}) via {' -> '.join(path)}")
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--ci-dir", type=Path, required=True)
    parser.add_argument("--entries", type=Path, required=True)
    parser.add_argument("--mode", choices=("release", "debug"), default="release")
    parser.add_argument("--switches", default=None, help="the debug set's switches, space separated (debug mode only)")
    parser.add_argument("--percent", type=int, default=60)
    args = parser.parse_args(argv)
    switches = None if args.switches is None else set(args.switches.split())
    try:
        report = check(load_dir(args.ci_dir), read_entries(args.entries, args.mode), args.percent, switches)
    except StackError as err:
        print(f"stack_sum: FAIL: {err}", file=sys.stderr)
        return 1
    print("\n".join(report))
    failed = [line for line in report if line.startswith("FAIL")]
    print(f"stack_sum: {len(report) - len(failed)} of {len(report)} entries within {args.percent}%")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

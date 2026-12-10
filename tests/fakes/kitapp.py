"""A fake kit app that runs the kit app's own compiled rules (KIT-PLAN 2.K10, K10-3b).

The rules are the pure C of ``kitapp/core/`` (request parser 1a, rules 1b, journal 1c, save copies 1d, the wired path hook
``kitwire_path_ok``), loaded through ``ctypes`` from ``libkitcore``. Nothing here re-implements a rule in Python: a rule changed
in C changes what this fake does. What is Python is only the console around the rules: an in-memory SD card and an in-memory
save and extdata archive (the two tables the C core calls through), and the request loop of ``kitapp/source/`` (K10-2b, not
built yet), which here reads ``req-<n>.txt`` and writes ``res-<n>.txt`` the way ``threeds_mcp/kit/client.py`` expects.

The shared library is built by ``make -C kitapp/core lib`` (a few C files, ``nice -n 10``; make rebuilds it only when a source
changed). The Mac may build only this library (main-loop ruling, 2026-12-09); if the build fails, ``core()`` raises: the tests
fail, they never skip.

Result words of the fake's own answers (the glue's mapping, K10-2b, may differ): a rule that refuses is REFUSED with 1b's word
or the parser's; a save op that stops is REFUSED for ``bad_argument``, ``save_copy_foreign``, ``seq_taken``, ``journal_full``
(nothing was begun) and FAILED for every other word. The words themselves are always the C tables' (``kitsave_rc_word``,
``kitj_rc_word``, ``kitrules_reason_word``, ``kitreq_reason_word``).
"""

from __future__ import annotations

import ctypes as C
import subprocess
import sys
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
CORE_DIR = ROOT / "kitapp" / "core"
LIB_EXT = "dylib" if sys.platform == "darwin" else "dll" if sys.platform.startswith("win") else "so"

INBOX = "/3ds-mcp/kit"
STATE = "/luma/kit"
NOT_FOUND_SAVE, NOT_FOUND_EXT = 0xC8804478, 0xC92044FA  # the two codes of kitrules.h; written here only to play a console with no save
FS_OK, FS_NOENT, FS_EXISTS, FS_ERR = 0, -1, -2, -3


# ---- the C structs (field order and types as in kitreq.h, kitrules.h, kitjournal.h, kitsave.h) ------------------------------
class KitReq(C.Structure):
    _fields_ = [
        ("op", C.c_int), ("id", C.c_uint32), ("run", C.c_char * 17), ("request_crc", C.c_uint32), ("has_ack_unsure", C.c_int),
        ("ack_unsure", C.c_uint32), ("title", C.c_char * 17), ("path", C.c_char * 256), ("from_", C.c_char * 256),
        ("argv", C.c_char * 201), ("region", C.c_char * 17), ("language", C.c_char * 17), ("clear", C.c_int), ("seq", C.c_uint32),
        ("undo_all", C.c_int), ("copy", C.c_uint32), ("manifest_sha", C.c_char * 65), ("has_extdata", C.c_int),
        ("extdata", C.c_char * 17), ("ips_listed", C.c_int), ("err_line", C.c_uint),
    ]  # fmt: skip


class AllowEntry(C.Structure):
    _fields_ = [("id", C.c_uint64), ("code_ips", C.c_int)]


class KitAllow(C.Structure):
    _fields_ = [("count", C.c_uint), ("e", AllowEntry * 256)]


class OwnedEntry(C.Structure):
    _fields_ = [("id", C.c_uint64), ("version", C.c_uint16), ("size", C.c_uint64)]


class OwnedList(C.Structure):
    _fields_ = [("count", C.c_uint16), ("e", OwnedEntry * 256)]


class KitEnv(C.Structure):
    _fields_ = [
        ("allow", C.POINTER(KitAllow)), ("allow_bad", C.c_int), ("owned", C.POINTER(OwnedList)), ("running", C.POINTER(C.c_uint64)),
        ("n_running", C.c_uint), ("loader_on", C.c_int), ("game_patching_on", C.c_int), ("code_ips_build", C.c_int),
    ]  # fmt: skip


class ModScan(C.Structure):
    _fields_ = [("files", C.c_uint32), ("max_dirs", C.c_uint32), ("max_rel_len", C.c_uint32), ("total_bytes", C.c_uint64),
                ("free_bytes", C.c_uint64), ("has_code_ips", C.c_int)]  # fmt: skip


class Verdict(C.Structure):
    _fields_ = [("reason", C.c_int), ("bound", C.c_char_p)]


LIST_CB = C.CFUNCTYPE(C.c_int, C.c_void_p, C.c_char_p, C.c_int)
ALIST_CB = C.CFUNCTYPE(C.c_int, C.c_void_p, C.c_char_p, C.c_int, C.c_uint32)
U8P = C.POINTER(C.c_uint8)


class KitjFs(C.Structure):
    _fields_ = [
        ("ctx", C.c_void_p),
        ("stat", C.CFUNCTYPE(C.c_int, C.c_void_p, C.c_char_p, C.POINTER(C.c_int), C.POINTER(C.c_uint32))),
        ("read", C.CFUNCTYPE(C.c_int, C.c_void_p, C.c_char_p, C.c_uint32, U8P, C.c_uint32, C.POINTER(C.c_uint32))),
        ("write_new", C.CFUNCTYPE(C.c_int, C.c_void_p, C.c_char_p, U8P, C.c_uint32)),
        ("append", C.CFUNCTYPE(C.c_int, C.c_void_p, C.c_char_p, U8P, C.c_uint32)),
        ("remove", C.CFUNCTYPE(C.c_int, C.c_void_p, C.c_char_p)),
        ("rename", C.CFUNCTYPE(C.c_int, C.c_void_p, C.c_char_p, C.c_char_p)),
        ("mkdir", C.CFUNCTYPE(C.c_int, C.c_void_p, C.c_char_p)),
        ("list", C.CFUNCTYPE(C.c_int, C.c_void_p, C.c_char_p, LIST_CB, C.c_void_p)),
    ]  # fmt: skip


class KitsaveArch(C.Structure):
    _fields_ = [
        ("ctx", C.c_void_p),
        ("extdata_id", C.CFUNCTYPE(C.c_uint32, C.c_void_p, C.c_char_p, C.c_void_p)),
        ("open", C.CFUNCTYPE(C.c_uint32, C.c_void_p, C.c_int, C.c_char_p, C.c_char_p, C.c_int, C.POINTER(C.c_void_p))),
        ("list", C.CFUNCTYPE(C.c_uint32, C.c_void_p, C.c_void_p, C.c_char_p, ALIST_CB, C.c_void_p)),
        ("read", C.CFUNCTYPE(C.c_uint32, C.c_void_p, C.c_void_p, C.c_char_p, C.c_uint32, U8P, C.c_uint32, C.POINTER(C.c_uint32))),
        ("create", C.CFUNCTYPE(C.c_uint32, C.c_void_p, C.c_void_p, C.c_char_p, C.c_uint32)),
        ("write", C.CFUNCTYPE(C.c_uint32, C.c_void_p, C.c_void_p, C.c_char_p, C.c_uint32, U8P, C.c_uint32)),
        ("mkdir", C.CFUNCTYPE(C.c_uint32, C.c_void_p, C.c_void_p, C.c_char_p)),
        ("remove_file", C.CFUNCTYPE(C.c_uint32, C.c_void_p, C.c_void_p, C.c_char_p)),
        ("remove_dir", C.CFUNCTYPE(C.c_uint32, C.c_void_p, C.c_void_p, C.c_char_p)),
        ("commit", C.CFUNCTYPE(C.c_uint32, C.c_void_p, C.c_void_p)),
        ("close", C.CFUNCTYPE(C.c_uint32, C.c_void_p, C.c_void_p)),
    ]  # fmt: skip


class SaveRes(C.Structure):
    _fields_ = [("rc", C.c_int), ("seq", C.c_uint32), ("manifest_sha", C.c_char * 65), ("archive_none", C.c_int), ("fscode", C.c_uint32),
                ("op_seq", C.c_uint32), ("unsure_seq", C.c_uint32), ("unsure_fresh", C.c_uint32), ("unsure_title", C.c_char * 17), ("unsure_kind", C.c_char * 5), ("files", C.c_uint), ("jrc", C.c_int)]  # fmt: skip


class JReport(C.Structure):
    _fields_ = [("undone", C.c_uint), ("unsure_new", C.c_uint), ("skipped", C.c_uint), ("first_unsure", C.c_uint32)]


class JStatus(C.Structure):
    _fields_ = [("n_unsure", C.c_uint), ("unsure", C.c_uint32 * 32), ("n_would", C.c_uint), ("would_undo", C.c_uint32 * 32), ("last_req", C.c_uint32)]


# kitj and kitsave are large (no heap): the fake hands the C code a zeroed buffer far above their size and reads them only through calls
OPAQUE_J, OPAQUE_S = 2 * 1024 * 1024, 1024 * 1024
KITJ_START_STATUS, KITJ_START_WRITE, KITJ_START_UNDO = 0, 1, 2
KITJ_OK = 0
KS_OK = 0
KS_ARCHIVE_UNSURE = 7
NO_TAG = "00000000"  # kitops.c TAG_PLACEHOLDER: the start check of a non-save op
KITOP = ("none", "status", "save_out", "save_in", "save_wipe", "ext_out", "ext_in", "plugin_next", "locale", "mod_write", "undo", "hbldr_target")


class CoreBuildError(RuntimeError):
    """libkitcore could not be built or loaded: every test that needs the kit rules fails with this, none is skipped."""


_core: KitCore | None = None


def core() -> KitCore:
    """The one loaded library. ``make lib`` runs on each first call of a process (make knows when a source changed)."""
    global _core  # noqa: PLW0603
    if _core is None:
        run = subprocess.run(["nice", "-n", "10", "make", "-C", str(CORE_DIR), "lib"], capture_output=True, text=True, check=False, timeout=170)
        lib = CORE_DIR / "build" / f"libkitcore.{LIB_EXT}"
        if run.returncode != 0 or not lib.exists():
            raise CoreBuildError(f"libkitcore did not build (make exit {run.returncode}):\n{run.stdout[-1500:]}\n{run.stderr[-1500:]}")
        _core = KitCore(C.CDLL(str(lib)))
    return _core


class KitCore:
    """Typed calls of ``libkitcore``. Every function is the C one; the words are the C tables' words."""

    def __init__(self, lib: C.CDLL) -> None:
        self.lib = lib

        def sig(name: str, res: Any, *args: Any) -> Any:
            fn = getattr(lib, name)
            fn.restype, fn.argtypes = res, list(args)
            return fn

        cs, vp, u32, u64, ci = C.c_char_p, C.c_void_p, C.c_uint32, C.c_uint64, C.c_int
        pre, prr = C.POINTER(KitReq), C.POINTER(KitEnv)
        self.reason_word = sig("kitreq_reason_word", cs, ci)
        self.op_name = sig("kitreq_op_name", cs, ci)
        self._parse = sig("kitreq_parse", ci, vp, C.c_size_t, u32, pre)
        self.rules_word = sig("kitrules_reason_word", cs, ci)
        self._norm = sig("kitpath_norm", ci, cs, C.c_char_p, C.c_size_t)
        self._allow_parse = sig("kitallow_parse", ci, vp, C.c_size_t, C.POINTER(KitAllow), C.POINTER(C.c_uint))
        self.allow_find = sig("kitallow_find", ci, C.POINTER(KitAllow), u64)
        self._owned_parse = sig("kitowned_parse", ci, vp, C.c_size_t, C.POINTER(OwnedList))
        self.owned_has = sig("kitowned_has", ci, C.POINTER(OwnedList), u64)
        self.title_parse = sig("kittitle_parse", ci, cs, C.POINTER(u64))
        self.read_ok = sig("kitrules_read_ok", ci, prr, cs)
        self.write_ok = sig("kitrules_write_ok", ci, prr, cs)
        self.mkdir_ok = sig("kitrules_mkdir_ok", ci, prr, cs)
        self.rename_ok = sig("kitrules_rename_ok", ci, prr, cs, cs)
        self.mod_target = sig("kitrules_mod_target", ci, cs, cs, C.c_char_p, C.c_size_t)
        self.archive_ok = sig("kitrules_archive_ok", ci, u32, ci, u64, u64)
        self.open_result = sig("kitrules_open_result", ci, u32)
        self.open_reason = sig("kitrules_open_reason", ci, ci)
        self.extdata_decide = sig("kitrules_extdata_decide", ci, pre, ci, u64, C.POINTER(u64))
        self.plg_ok = sig("kitrules_plg_ok", ci, u32, ci)
        self.decide = sig("kitrules_decide", ci, prr, pre, C.POINTER(ModScan), C.POINTER(Verdict))
        self.undo_title_ok = sig("kitrules_undo_title_ok", ci, prr, u64)
        self.op_undoes_at_start = sig("kitrules_op_undoes_at_start", ci, ci)
        self.wire_path_ok = sig("kitwire_path_ok", ci, vp, cs)
        # journal
        pj, pfs = vp, C.POINTER(KitjFs)
        self.j_init = sig("kitj_init", None, pj, pfs, vp, vp)
        self.j_word = sig("kitj_rc_word", cs, ci)
        self.j_start = sig("kitj_start", ci, pj, ci, cs, C.POINTER(JReport))
        self.j_load = sig("kitj_load", ci, pj)
        self.j_status = sig("kitj_status_view", None, pj, cs, C.POINTER(JStatus))
        self.j_tail = sig("kitj_tail", C.c_size_t, pj, C.c_uint, C.c_char_p, C.c_size_t)
        self.j_alloc_seq = sig("kitj_alloc_seq", ci, pj, C.POINTER(u32))
        self.j_write_file = sig("kitj_write_file", ci, pj, u32, cs, cs, cs, cs)
        self.j_undo_seq = sig("kitj_undo_seq", ci, pj, u32)
        self.j_undo_range = sig("kitj_undo_range", ci, pj, u32, u32, C.POINTER(JReport))
        self.j_undo_from = sig("kitj_undo_from", ci, pj, u32, C.POINTER(JReport))
        self.j_undo_all = sig("kitj_undo_all", ci, pj, C.POINTER(JReport))
        self.j_ack_unsure = sig("kitj_ack_unsure", ci, pj, u32)
        self.j_write_allowed = sig("kitj_write_allowed", ci, pj, cs)
        self.j_pick_request = sig("kitj_pick_request", u32, pj, C.POINTER(u32), C.c_size_t)
        self.j_req_begin = sig("kitj_req_begin", ci, pj, u32)
        self.j_req_done = sig("kitj_req_done", ci, pj, u32)
        self.j_answer_replays = sig("kitj_answer_replays", ci, pj, C.POINTER(C.c_uint))
        # save copies
        self.s_word = sig("kitsave_rc_word", cs, ci)
        self.s_init = sig("kitsave_init", ci, vp, pj, pfs, C.POINTER(KitsaveArch), cs)
        self.s_start_check = sig("kitsave_start_check", ci, vp, C.POINTER(SaveRes))
        self.s_out = sig("kitsave_out", ci, vp, cs, ci, cs, C.POINTER(SaveRes))
        self.s_in = sig("kitsave_in", ci, vp, cs, ci, u32, cs, cs, C.POINTER(SaveRes))
        self.s_wipe = sig("kitsave_wipe", ci, vp, cs, C.POINTER(SaveRes))

    # ---- parser and path helpers ----
    def parse(self, data: bytes, file_id: int) -> tuple[str, KitReq]:
        """(reason word, parsed request); ``op`` is 0 unless the word is ``ok``."""
        out = KitReq()
        buf = C.create_string_buffer(data, max(len(data), 1))
        rc = self._parse(C.cast(buf, C.c_void_p), len(data), file_id, C.byref(out))
        return self.reason_word(rc).decode(), out

    def norm(self, path: str) -> tuple[str, str]:
        """(reason word, normalised path)."""
        out = C.create_string_buffer(512)
        rc = self._norm(path.encode(), out, 512)
        return self.rules_word(rc).decode(), out.value.decode()

    def word(self, rc: int) -> str:
        return self.rules_word(rc).decode()


@dataclass
class Lists:
    """The kit's two lists parsed by the C parsers; the structs stay alive as long as this does."""

    allow: KitAllow = field(default_factory=KitAllow)
    owned: OwnedList = field(default_factory=OwnedList)
    allow_word: str = "ok"
    owned_word: str = "ok"
    allow_err_line: int = 0

    @classmethod
    def parse(cls, allow: bytes = b"", owned: bytes = b"end = 1\n") -> Lists:
        k = core()
        lists = cls()
        line = C.c_uint(0)
        lists.allow_word = k.word(k._allow_parse(allow or None, len(allow), C.byref(lists.allow), C.byref(line)))
        lists.allow_err_line = line.value
        lists.owned_word = k.word(k._owned_parse(owned or None, len(owned), C.byref(lists.owned)))
        return lists


@dataclass
class Env:
    """A ``kitenv`` and everything it points at."""

    lists: Lists
    running: list[int] = field(default_factory=list)
    loader_on: bool = True
    game_patching_on: bool = True
    code_ips_build: bool = False
    _run_arr: Any = None
    struct: KitEnv = field(default_factory=KitEnv)

    def __post_init__(self) -> None:
        self._run_arr = (C.c_uint64 * max(len(self.running), 1))(*self.running)
        s = self.struct
        s.allow = C.pointer(self.lists.allow)
        s.allow_bad = int(self.lists.allow_word != "ok")
        s.owned = C.pointer(self.lists.owned)
        s.running = C.cast(self._run_arr, C.POINTER(C.c_uint64))
        s.n_running = len(self.running)
        s.loader_on, s.game_patching_on, s.code_ips_build = int(self.loader_on), int(self.game_patching_on), int(self.code_ips_build)

    @property
    def ptr(self) -> Any:
        return C.byref(self.struct)

    def write_ok(self, path: str) -> str:
        return core().word(core().write_ok(self.ptr, path.encode()))

    def read_ok(self, path: str) -> str:
        return core().word(core().read_ok(self.ptr, path.encode()))

    def mkdir_ok(self, path: str) -> str:
        return core().word(core().mkdir_ok(self.ptr, path.encode()))

    def rename_ok(self, a: str, b: str) -> str:
        return core().word(core().rename_ok(self.ptr, a.encode(), b.encode()))

    def wire_ok(self, path: str | None) -> bool:
        """``kitwire_path_ok``, the one hook the journal and the save copies call for every path they write."""
        return bool(core().wire_path_ok(C.cast(self.ptr, C.c_void_p), None if path is None else path.encode()))

    def decide(self, req: KitReq, scan: ModScan | None = None) -> tuple[str, str]:
        v = Verdict()
        rc = core().decide(self.ptr, C.byref(req), None if scan is None else C.byref(scan), C.byref(v))
        return core().word(rc), (v.bound or b"").decode()


# ---- the card and the archives -----------------------------------------------------------------------------------------
class FakeCard:
    """An in-memory FAT card behind ``kitj_fs``: files are bytes, folders are None. ``fail`` names a call that returns an error."""

    def __init__(self) -> None:
        self.nodes: dict[str, bytes | None] = {"/": None}
        self.fail: dict[str, int] = {}  # call name -> result code, every call of that name fails with it (no effect)
        self.calls: list[tuple[str, str]] = []
        self.on_call: Any = None  # test hook: called as on_call(name, path) before each gated call; a non-None int result makes the call fail
        self.corrupt: set[str] = set()  # paths whose bytes read back with the first byte flipped (a card that lies)
        self.fs = KitjFs()
        self._cbs = [
            KitjFs._fields_[i][1](fn)
            for i, fn in enumerate([self._stat, self._read, self._write_new, self._append, self._remove, self._rename, self._mkdir, self._list], 1)
        ]
        for (name, _), cb in zip(KitjFs._fields_[1:], self._cbs, strict=True):
            setattr(self.fs, name, cb)
        for d in ("/3ds-mcp", INBOX, "/luma", "/luma/mcp", STATE, f"{STATE}/stage", "/luma/titles"):
            self.nodes[d] = None

    # test-side helpers
    def put(self, path: str, data: bytes | str) -> None:
        self.nodes[path] = data.encode() if isinstance(data, str) else data

    def get(self, path: str) -> bytes | None:
        return self.nodes.get(path)

    def exists(self, path: str) -> bool:
        return path in self.nodes

    def files_under(self, prefix: str) -> list[str]:
        return sorted(p for p, v in self.nodes.items() if v is not None and p.startswith(prefix))

    # the table
    def _parent_ok(self, path: str) -> bool:
        parent = path.rsplit("/", 1)[0] or "/"
        return parent in self.nodes and self.nodes[parent] is None

    def _gate(self, name: str, path: str) -> int | None:
        self.calls.append((name, path))
        hooked = self.on_call(name, path) if self.on_call else None
        return hooked if hooked is not None else self.fail.get(name)

    def _stat(self, _c: Any, path: bytes, is_dir: Any, size: Any) -> int:
        node = self.nodes.get(path.decode(), False)
        if node is False:
            return FS_NOENT
        if is_dir:
            is_dir[0] = int(node is None)
        if size:
            size[0] = len(node or b"")
        return FS_OK

    def _read(self, _c: Any, path: bytes, off: int, buf: Any, cap: int, got: Any) -> int:
        node = self.nodes.get(path.decode())
        if node is None:
            return FS_NOENT
        piece = node[off : off + cap]
        if path.decode() in self.corrupt and off == 0 and piece:
            piece = bytes([piece[0] ^ 0xFF]) + piece[1:]
        got[0] = len(piece)
        if piece:
            C.memmove(buf, piece, len(piece))
        return FS_OK

    def _write_new(self, _c: Any, path: bytes, data: Any, n: int) -> int:
        p = path.decode()
        if self._gate("write_new", p) is not None:
            return FS_ERR
        if not self._parent_ok(p) or (p in self.nodes and self.nodes[p] is None):
            return FS_NOENT if not self._parent_ok(p) else FS_ERR
        self.nodes[p] = C.string_at(data, n) if n else b""
        return FS_OK

    def _append(self, _c: Any, path: bytes, data: Any, n: int) -> int:
        p = path.decode()
        if self._gate("append", p) is not None:
            return FS_ERR
        if not self._parent_ok(p) or (p in self.nodes and self.nodes[p] is None):
            return FS_NOENT if not self._parent_ok(p) else FS_ERR
        self.nodes[p] = (self.nodes.get(p) or b"") + (C.string_at(data, n) if n else b"")
        return FS_OK

    def _remove(self, _c: Any, path: bytes) -> int:
        p = path.decode()
        if self._gate("remove", p) is not None:
            return FS_ERR
        if p not in self.nodes:
            return FS_NOENT
        if self.nodes[p] is None and any(q.startswith(p + "/") for q in self.nodes):
            return FS_ERR
        del self.nodes[p]
        return FS_OK

    def _rename(self, _c: Any, a: bytes, b: bytes) -> int:
        src, dst = a.decode(), b.decode()
        if self._gate("rename", src) is not None:
            return FS_ERR
        if src not in self.nodes:
            return FS_NOENT
        if dst in self.nodes:
            return FS_EXISTS
        if not self._parent_ok(dst):
            return FS_NOENT
        self.nodes[dst] = self.nodes.pop(src)
        return FS_OK

    def _mkdir(self, _c: Any, path: bytes) -> int:
        p = path.decode()
        if self._gate("mkdir", p) is not None:
            return FS_ERR
        if p in self.nodes:
            return FS_EXISTS
        if not self._parent_ok(p):
            return FS_NOENT
        self.nodes[p] = None
        return FS_OK

    def _list(self, _c: Any, path: bytes, cb: Any, user: Any) -> int:
        d = path.decode().rstrip("/")
        if self.nodes.get(d or "/", False) is not None:
            return FS_NOENT
        for p in sorted(self.nodes):
            if p.startswith(d + "/") and "/" not in p[len(d) + 1 :] and p != d:
                if cb(user, p[len(d) + 1 :].encode(), int(self.nodes[p] is None)):
                    break
        return FS_OK


class FakeArchive:
    """The console's save (committed copy plus a working copy lost on close) and extdata (changes at once) behind ``kitsave_arch``."""

    def __init__(self) -> None:
        self.save: dict[str, bytes | None] | None = None  # None: the title has no save
        self.ext: dict[str, bytes | None] | None = None
        self.work: dict[str, bytes | None] = {}
        self.am_id = "0004000000000002"  # AM's extdata id for the title ("" is 0)
        self.am_code = 0
        self.open_code: dict[int, int] = {}  # kind -> FS result every open returns
        self.commit_code = 0
        self.write_code = 0  # FS result every archive write returns (0: it works)
        self.opens: list[tuple[int, str, int]] = []  # (kind, title, write)
        self.commits = 0
        self.arch = KitsaveArch()
        fns = [self._extdata_id, self._open, self._list, self._read, self._create, self._write, self._mkdir, self._remove_file, self._remove_dir, self._commit, self._close]
        self._cbs = [t(fn) for (_, t), fn in zip(KitsaveArch._fields_[1:], fns, strict=True)]
        for (name, _), cb in zip(KitsaveArch._fields_[1:], self._cbs, strict=True):
            setattr(self.arch, name, cb)

    @staticmethod
    def blank(files: dict[str, bytes | None]) -> dict[str, bytes | None]:
        return dict(files)

    def _tree(self, h: Any) -> dict[str, bytes | None]:
        return self.work if h == 1 else (self.ext if self.ext is not None else {})

    def _extdata_id(self, _c: Any, _title: bytes, out: Any) -> int:
        if self.am_code:
            return self.am_code
        C.memmove(out, self.am_id.encode() + b"\0", len(self.am_id) + 1)
        return 0

    def _open(self, _c: Any, kind: int, title: bytes, _ext: Any, write: int, handle: Any) -> int:
        self.opens.append((kind, title.decode(), write))
        if self.open_code.get(kind):
            return self.open_code[kind]
        tree = self.save if kind == 0 else self.ext
        if tree is None:
            return NOT_FOUND_SAVE if kind == 0 else NOT_FOUND_EXT
        if kind == 0:
            self.work = dict(tree)
        handle[0] = 1 if kind == 0 else 2
        return 0

    def _list(self, _c: Any, h: Any, path: bytes, cb: Any, user: Any) -> int:
        tree, d = self._tree(h), path.decode().rstrip("/")
        if d and tree.get(d, False) is not None:
            return NOT_FOUND_SAVE
        for p in sorted(tree):
            if p.startswith(d + "/") and "/" not in p[len(d) + 1 :] and cb(user, p[len(d) + 1 :].encode(), int(tree[p] is None), len(tree[p] or b"")):
                break
        return 0

    def _read(self, _c: Any, h: Any, path: bytes, off: int, buf: Any, cap: int, got: Any) -> int:
        node = self._tree(h).get(path.decode())
        if node is None:
            return NOT_FOUND_SAVE
        piece = node[off : off + cap]
        got[0] = len(piece)
        if piece:
            C.memmove(buf, piece, len(piece))
        return 0

    def _create(self, _c: Any, h: Any, path: bytes, size: int) -> int:
        tree = self._tree(h)
        if path.decode() in tree:
            return 0xC82044BE
        tree[path.decode()] = bytes(size)
        return 0

    def _write(self, _c: Any, h: Any, path: bytes, off: int, data: Any, n: int) -> int:
        if self.write_code:
            return self.write_code
        tree, p = self._tree(h), path.decode()
        cur = tree.get(p)
        if cur is None or off + n > len(cur):
            return 0xE0E046BE  # a file keeps the size it was created with
        tree[p] = cur[:off] + C.string_at(data, n) + cur[off + n :]
        return 0

    def _mkdir(self, _c: Any, h: Any, path: bytes) -> int:
        tree = self._tree(h)
        if path.decode() in tree:
            return 0xC82044BE
        tree[path.decode()] = None
        return 0

    def _remove_file(self, _c: Any, h: Any, path: bytes) -> int:
        tree = self._tree(h)
        if tree.get(path.decode(), None) is None:
            return NOT_FOUND_SAVE
        del tree[path.decode()]
        return 0

    def _remove_dir(self, _c: Any, h: Any, path: bytes) -> int:
        tree, p = self._tree(h), path.decode()
        if p not in tree or tree[p] is not None:
            return NOT_FOUND_SAVE
        if any(q.startswith(p + "/") for q in tree):
            return 0xC8E044BE
        del tree[p]
        return 0

    def _commit(self, _c: Any, _h: Any) -> int:
        if self.commit_code:
            return self.commit_code
        self.save = dict(self.work)
        self.commits += 1
        return 0

    def _close(self, _c: Any, _h: Any) -> int:
        return 0


# ---- the kit app: the request loop around the C rules -----------------------------------------------------------------------
def crc_hex(body: bytes) -> str:
    return f"{zlib.crc32(body) & 0xFFFFFFFF:08x}"


SAVE_REFUSED_WORDS = frozenset({"bad_argument", "save_copy_foreign", "seq_taken", "journal_full"})


class FakeKitApp:
    """One start of the kit app per ``run()``: it reads ``/luma/mcp/kit-allow.txt`` and ``owned.txt`` from the card, answers every
    request of the inbox the journal has not seen (replays are answered ``req_replayed``), and writes ``res-<n>.txt``."""

    def __init__(self, tag: str = "0123456789abcdef0123456789abcdef") -> None:
        self.card, self.archive = FakeCard(), FakeArchive()
        self.tag = tag
        self.running: list[int] = []  # title ids of running processes
        self.loader_on = True
        self.game_patching_on = True
        self.loader_unknown = False  # the status answers loader=unknown (kitops.c:545)
        self.plugin_paths: list[str] = []  # every plugin_next the app accepted
        self.mod_writes: list[list[str]] = []  # the target paths of every mod_write that finished
        self.no_hook = False  # start the journal with no path hook (a build that forgot to wire kitwire): every write path is refused
        self.runs = 0
        self.answers: list[tuple[int, str, str]] = []  # (n, result, reason) of every answer written
        self._pins: list[Any] = []

    # ---- the card's two lists ----
    def allow(self, text: str) -> None:
        self.card.put("/luma/mcp/kit-allow.txt", text)

    def owned(self, text: str) -> None:
        self.card.put("/luma/mcp/owned.txt", text)

    def env(self) -> Env:
        lists = Lists.parse(self.card.get("/luma/mcp/kit-allow.txt") or b"", self.card.get("/luma/mcp/owned.txt") or b"end = 1\n")
        return Env(lists, list(self.running), self.loader_on, self.game_patching_on)

    # ---- the run ----
    def run(self) -> int:
        """Start the app once. Returns how many requests it answered."""
        k = core()
        self.runs += 1
        for d in ("/3ds-mcp", INBOX):  # the real app makes its inbox folder at start (an existing one is fine)
            self.card.nodes.setdefault(d, None)
        env = self.env()
        self._pins = [env]
        j = C.create_string_buffer(OPAQUE_J)
        hook = None if self.no_hook else C.cast(k.lib.kitwire_path_ok, C.c_void_p)
        k.j_init(j, C.byref(self.card.fs), hook, C.cast(env.ptr, C.c_void_p))
        rep = JReport()
        if k.j_start(j, KITJ_START_STATUS, b"fake", C.byref(rep)) != KITJ_OK:
            return 0  # a damaged journal: the real app answers journal_damaged; the fake leaves no result at all
        answered = C.c_uint(0)
        k.j_answer_replays(j, C.byref(answered))
        count = int(answered.value)
        names = [n for n in self.card.files_under(f"{INBOX}/req-") if n.endswith(".txt")]
        ns = [int(n.rsplit("req-", 1)[1][:-4]) for n in names if n.rsplit("req-", 1)[1][:-4].isdigit()]
        arr = (C.c_uint32 * max(len(ns), 1))(*ns)
        k.j_load(j)
        while True:
            n = k.j_pick_request(j, arr, len(ns))
            if n == 0:
                break
            self._one(j, env, n)
            count += 1
            k.j_load(j)
            ns = [m for m in ns if m != n]
            arr = (C.c_uint32 * max(len(ns), 1))(*ns)
        return count

    def _write_result(self, n: int, rq_crc: str, result: str, reason: str, last_req: int, fields: dict[str, Any]) -> None:
        lines = ["KIT1", f"id={n}", f"result={result}"]
        if reason:
            lines.append(f"reason={reason}")
        lines += [f"{key}={value}" for key, value in fields.items()]
        lines += [f"last_req={last_req}", f"req_crc={rq_crc}"]
        body = ("\n".join(lines) + "\n").encode()
        self.card.put(f"{STATE}/res-{n}.txt", body + f"crc={crc_hex(body)}\n".encode())
        self.answers.append((n, result, reason))

    def _one(self, j: Any, env: Env, n: int) -> None:
        k = core()
        raw = self.card.get(f"{INBOX}/req-{n}.txt") or b""
        word, rq = k.parse(raw, n)
        crc_line = raw.rsplit(b"crc=", 1)[-1].strip().decode("ascii", "replace")[:8] if b"crc=" in raw else "00000000"
        last_req = lambda: _last_req(k, j)  # noqa: E731
        k.j_req_begin(j, n)
        if word != "ok":
            self._write_result(n, crc_line, "REFUSED", word, last_req(), {})
            k.j_req_done(j, n)
            return
        run = rq.run.decode()
        op = KITOP[rq.op]
        scan = ModScan()
        if op == "mod_write":
            staged = self._staged(rq.from_.decode())
            if any(not (rel.startswith("romfs/") or rel == "code.ips") for rel in staged):  # kitops.c:429, :777: before any write
                self._write_result(n, crc_line, "REFUSED", "path_not_allowed", last_req(), {"detail": "the staged folder holds more than romfs and code.ips"})
                k.j_req_done(j, n)
                return
            scan.files, scan.free_bytes = len(staged), 1 << 40
            scan.total_bytes = sum(len(self.card.nodes[f"{rq.from_.decode()}/{rel}"] or b"") for rel in staged)
            scan.max_rel_len = max((len(rel) for rel in staged), default=0)
            scan.max_dirs = max((rel.count("/") for rel in staged), default=0)
            scan.has_code_ips = int("code.ips" in staged)
        verdict, bound = env.decide(rq, scan if op == "mod_write" else None)
        if verdict != "ok":
            self._write_result(n, crc_line, "REFUSED", verdict, last_req(), {"detail": bound} if bound else {})
            k.j_req_done(j, n)
            return
        if rq.has_ack_unsure:
            arc = k.j_ack_unsure(j, rq.ack_unsure)
            if arc != KITJ_OK:
                self._write_result(n, crc_line, "FAILED", k.j_word(arc).decode(), last_req(), {})  # kitops.c run_op
                k.j_req_done(j, n)
                return
        pre: dict[str, Any] = {"acked": rq.ack_unsure} if rq.has_ack_unsure else {}  # kitops.c run_op: acked=<seq> rides every answer after a good ack
        if k.op_undoes_at_start(rq.op):
            rep = JReport()
            src = k.j_start(j, KITJ_START_UNDO if op == "undo" else KITJ_START_WRITE, run.encode(), C.byref(rep))
            if rep.unsure_new > 0:  # N1 and N1b: kitops.c run_op (after decide and the ack) asks unsure_answer before the rc test: an unsure counted, then an I/O error, still names the seq
                self._write_result(n, crc_line, "FAILED", "journal_unsure", last_req(), {**pre, "journal": rep.first_unsure})
                k.j_req_done(j, n)
                return
            if src != KITJ_OK:
                self._write_result(n, crc_line, "FAILED", k.j_word(src).decode(), last_req(), dict(pre))
                k.j_req_done(j, n)
                return
        result, reason, fields = self._act(j, rq, op, run, n)
        fields = {**pre, **fields}
        self._write_result(n, crc_line, result, reason, last_req(), fields)
        k.j_req_done(j, n)

    def _act(self, j: Any, rq: KitReq, op: str, run: str, n: int) -> tuple[str, str, dict[str, Any]]:
        k = core()
        save_op = op in ("save_out", "ext_out", "save_in", "ext_in", "save_wipe")
        s = C.create_string_buffer(OPAQUE_S)
        if k.s_init(s, j, C.byref(self.card.fs), C.byref(self.archive.arch), (self.tag if save_op else NO_TAG).encode()) != KS_OK:
            return "FAILED", "bad_argument", {}
        chk_res = SaveRes()
        chk = k.s_start_check(s, C.byref(chk_res))  # kitops.c run_op: the archive start check runs for every op, not only the save ops
        if op == "status":
            st = JStatus()
            k.j_status(j, run.encode(), C.byref(st))
            fields: dict[str, Any] = {"unsure": ",".join(str(s) for s in st.unsure[: st.n_unsure]) or "none",
                                      "would_undo": ",".join(str(s) for s in st.would_undo[: st.n_would]) or "none",
                                      "loader": "unknown" if self.loader_unknown else ("on" if self.loader_on else "off"),
                                      "game_patching": "on" if self.game_patching_on else "off"}  # fmt: skip  (kitops.c:554-555)
            if chk == KS_ARCHIVE_UNSURE:  # op_status: an OK answer that names the cut-off op's seq
                fields["archive_unsure"] = chk_res.unsure_seq
            elif chk != KS_OK:  # op_status: a start-check error is not silent
                fields["archive_check"] = k.s_word(chk).decode()
            return "OK", "", fields
        if chk != KS_OK:
            return self._save_fail(k, chk, chk_res, op)
        if op == "undo":
            # kitops.c op_undo (N1c): the unsure count first, whatever rc says, then no_such_seq, then any other rc
            rep = JReport()
            rc = k.j_undo_all(j, C.byref(rep)) if rq.undo_all else k.j_undo_from(j, rq.seq, C.byref(rep))
            if rep.unsure_new > 0:
                return "FAILED", "journal_unsure", {"undone": rep.undone, "journal": rep.first_unsure}
            if rc != KITJ_OK:
                return "FAILED", k.j_word(rc).decode(), {}
            return "OK", "", {"undone": rep.undone}
        if op == "locale":
            return self._locale(j, rq, run, n)
        if op == "plugin_next":
            if not self.card.exists(rq.path.decode()):
                return "FAILED", "fs_error", {"detail": "plugin file absent"}
            self.plugin_paths.append(rq.path.decode())
            return "OK", "", {}
        if op in ("save_out", "ext_out", "save_in", "ext_in", "save_wipe"):
            return self._save(j, rq, op, s)
        if op == "mod_write":
            return self._mod(j, rq, run)
        return "REFUSED", "op_not_built", {"detail": f"the fake does not play {op}"}

    def _staged(self, src: str) -> list[str]:
        """The files under the staged folder, relative, in the kit's order (the card's sorted order)."""
        return [p[len(src) + 1 :] for p in self.card.files_under(src + "/")]

    def _mod(self, j: Any, rq: KitReq, run: str) -> tuple[str, str, dict[str, Any]]:
        """kitops.c op_mod: each staged file is journalled; the first failure undoes the whole range (M1); a rollback that ends unsure answers FAILED journal_unsure (N1)."""
        k = core()
        up = rq.title.decode().upper()
        base = rq.from_.decode()
        files = self._staged(base)
        first = last = 0
        targets: list[str] = []
        seq = C.c_uint32(0)
        for rel in files:
            rc = k.j_alloc_seq(j, C.byref(seq))
            target = C.create_string_buffer(512)
            if rc == KITJ_OK and k.mod_target(up.encode(), rel.encode(), target, 512) != 0:
                rc = 5  # path_refused, whatever the number: only non-zero matters below
            if rc == KITJ_OK:
                rc = k.j_write_file(j, seq.value, b"mod_write", run.encode(), target.value, f"{base}/{rel}".encode())
            first = first or seq.value
            if rc != KITJ_OK:
                rep = JReport()
                if first:
                    k.j_undo_range(j, first, seq.value, C.byref(rep))
                if rep.unsure_new > 0:
                    return "FAILED", "journal_unsure", {"journal": rep.first_unsure}
                return "FAILED", k.j_word(rc).decode(), {"journal": seq.value}
            last = seq.value
            targets.append(target.value.decode())
        self.mod_writes.append(targets)
        return "OK", "", {"seq": first, "last_seq": last, "journal": last, "files": len(files)}

    def _locale(self, j: Any, rq: KitReq, run: str, n: int) -> tuple[str, str, dict[str, Any]]:
        k = core()
        title = rq.title.decode()
        target = f"/luma/titles/{title}/locale.txt"
        src = None
        if not rq.clear:
            src = f"{STATE}/stage/locale-{n}.txt"
            self.card.put(src, f"{rq.region.decode().upper()} {rq.language.decode().upper()}\n")
        seq = C.c_uint32(0)
        if k.j_alloc_seq(j, C.byref(seq)) != KITJ_OK:
            return "FAILED", "journal_error", {}
        rc = k.j_write_file(j, seq.value, b"locale", run.encode(), target.encode(), src.encode() if src else None)
        if rc != KITJ_OK:
            word = k.j_word(rc).decode()
            if word == "journal_unsure":  # kitops.c from_jrc: a write on an open unsure is REFUSED, nothing ran
                st = JStatus()
                k.j_status(j, run.encode(), C.byref(st))
                return ("REFUSED", word, {"journal": st.unsure[0] if st.n_unsure else 0})
            return ("FAILED", word, {"journal": seq.value})
        return "OK", "", {"journal": seq.value}

    def _save(self, j: Any, rq: KitReq, op: str, s: Any) -> tuple[str, str, dict[str, Any]]:
        """``s`` is the kitsave object ``_act`` already ran the start check on."""
        k = core()
        title = rq.title.decode()
        res = SaveRes()
        ext = rq.extdata.decode() if rq.has_extdata else None
        if op in ("save_out", "ext_out"):
            rc = k.s_out(s, title.encode(), 0 if op == "save_out" else 1, ext.encode() if ext else None, C.byref(res))
        elif op in ("save_in", "ext_in"):
            rc = k.s_in(s, title.encode(), 0 if op == "save_in" else 1, rq.copy, rq.manifest_sha, ext.encode() if ext else None, C.byref(res))
        else:
            rc = k.s_wipe(s, title.encode(), C.byref(res))
        if rc != KS_OK:
            return self._save_fail(k, rc, res, op)
        out: dict[str, Any] = {}
        kind_key = "extdata" if op.startswith("ext") else "archive"
        if res.archive_none:
            out[kind_key] = "none"
        elif op in ("save_out", "ext_out"):
            out.update({"seq": res.seq, "manifest_sha": res.manifest_sha.decode(), "files": res.files})
        else:  # in or wipe: the copy taken first
            out.update({"fresh": res.seq, "fresh_manifest_sha": res.manifest_sha.decode(), "files": res.files})
        return "OK", "", out

    @staticmethod
    def _save_fail(k: KitCore, rc: int, res: SaveRes, op: str) -> tuple[str, str, dict[str, Any]]:
        word = k.s_word(rc).decode()
        fields: dict[str, Any] = {}
        if res.fscode:
            fields["detail"] = f"fs code {res.fscode:08x}"
        if word in ("restore_refused", "restore_partial", "archive_unsure") or (op in ("save_in", "ext_in", "save_wipe") and res.seq):
            fresh = res.unsure_fresh if word == "archive_unsure" else res.seq
            if fresh or word == "archive_unsure":  # kitops.c sends fresh= for archive_unsure even when 0
                fields["fresh"] = fresh
            if fresh and res.manifest_sha:  # kitops.c ks_outcome / run_op (m-a): the fresh copy's sha goes with all three words
                fields["fresh_manifest_sha"] = res.manifest_sha.decode()
        if word == "archive_unsure":
            fields["unsure"] = res.unsure_seq  # kitops.c: unsure=<the cut-off op's seq>, never journal=
            if res.unsure_title:  # kitops.c run_op (m-c (1)): the open line's own title and kind
                fields["unsure_title"] = res.unsure_title.decode()
            if res.unsure_kind:
                fields["unsure_kind"] = res.unsure_kind.decode()
        return ("REFUSED" if word in SAVE_REFUSED_WORDS else "FAILED"), word, fields


def _last_req(k: KitCore, j: Any) -> int:
    st = JStatus()
    k.j_status(j, b"fake", C.byref(st))
    return int(st.last_req)


# ---- the seams of ``KitClient`` on top of the fake -------------------------------------------------------------------------------
class KitAppRig:
    """``KitFiles``, the process list and the launch arming of ``KitClient``, backed by a ``FakeKitApp``: launching runs the app."""

    def __init__(self, app: FakeKitApp | None = None) -> None:
        self.app = app or FakeKitApp()
        self.writes: list[int] = []
        self.puts: list[str] = []  # every put_file path (the plugin and mod files; a request is a put_request)
        self.launches = 0
        self.disarms: list[str] = []
        self.on_launch: Callable[[FakeKitApp], None] | None = None

    async def put_file(self, session: Any, path: str, data: bytes) -> None:
        self.puts.append(path)
        self.app.card.put(path, data)

    async def put_request(self, n: int, data: bytes) -> None:
        self.writes.append(n)
        self.app.card.put(f"{INBOX}/req-{n}.txt", data)

    async def read_result(self, name: str) -> bytes | None:
        return self.app.card.get(f"{STATE}/{name}")

    async def read_journal_tail(self) -> bytes | None:
        return self.app.card.get(f"{STATE}/journal.txt")

    async def processes(self) -> list[Any]:
        return []

    async def launch(self, session: object, manifest: Any, *, catch: bool = False) -> Any:
        self.launches += 1
        if self.on_launch is not None:
            self.on_launch(self.app)
        self.app.run()
        from threeds_mcp.server.facade import ProcessInfo  # noqa: PLC0415

        return ProcessInfo(5, "kit")

    async def owe_disarm(self, session: object, name: str) -> str | None:
        self.disarms.append(name)
        return ""


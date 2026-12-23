"""Who is on the other end of the keeper's socket, as the kernel tells it (UNATTENDED-PLAN revision 4, 3.1).

Nothing the program says about itself is used here. Nothing here raises.
"""

from __future__ import annotations

import ctypes
import os
import socket
import struct
import sys

from threeds_mcp.guard import peer_pid
from threeds_mcp.unattended.rules import Peer

_SOL_LOCAL, _LOCAL_PEERCRED = 0, 1  # macOS <sys/un.h>
_XUCRED_BYTES = 76  # sizeof(struct xucred): version, uid, group count, 16 groups
_XUCRED_VERSION = 0
_LIBPROC = "/usr/lib/libproc.dylib"
_PROC_PIDVNODEPATHINFO = 9
_VNODEPATHINFO_BYTES = 2352  # sizeof(struct proc_vnodepathinfo)
_CWD_OFFSET = 152  # pvi_cdir.vip_path inside it
_PATH_BYTES = 1024  # MAXPATHLEN


def _peer_uid(sock: socket.socket) -> int | None:
    """The user id the kernel holds for the other end, or None."""
    try:
        if sys.platform == "darwin":
            version, uid = struct.unpack_from("II", sock.getsockopt(_SOL_LOCAL, _LOCAL_PEERCRED, _XUCRED_BYTES))
            return uid if version == _XUCRED_VERSION else None
        size = struct.calcsize("3i")
        _pid, uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size))
        return uid
    except (OSError, AttributeError, struct.error):
        return None


def _cwd_of(pid: int) -> str | None:
    """The working folder of ``pid``, or None (another user's process, a gone one, an unknown system)."""
    try:
        if sys.platform != "darwin":
            return os.readlink(f"/proc/{pid}/cwd")
        info = ctypes.create_string_buffer(_VNODEPATHINFO_BYTES)
        got = ctypes.CDLL(_LIBPROC).proc_pidinfo(ctypes.c_int(pid), _PROC_PIDVNODEPATHINFO, ctypes.c_uint64(0), info,
                                                 _VNODEPATHINFO_BYTES)  # fmt: skip
        if got != _VNODEPATHINFO_BYTES:
            return None
        path = info.raw[_CWD_OFFSET:_CWD_OFFSET + _PATH_BYTES].split(b"\0", 1)[0]
        return os.fsdecode(path) or None
    except (OSError, AttributeError, ValueError, ctypes.ArgumentError):
        return None


def read_peer(sock: socket.socket) -> Peer | None:
    """The pid, user and working folder of the program connected to ``sock``.

    None when there is no pid, or when the pid changed while the rest was read (the user and folder would then belong to
    another program). ``uid`` or ``cwd`` None: that one could not be read, and the rules refuse such a peer.
    """
    pid = peer_pid(sock)
    if pid is None or pid <= 0:
        return None
    uid, cwd = _peer_uid(sock), _cwd_of(pid)
    if peer_pid(sock) != pid:
        return None
    return Peer(pid, uid, cwd)

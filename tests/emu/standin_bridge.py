"""A stand-in for the bridge: it keeps a shared file alive as a running console and notes the input packets.

It takes the bridge's command line, so ``desk.py start --bridge "<python> <this file>"`` runs the desk with no emulator.
``--state-word`` (before the desk's own options) makes it report another state, for the refusal test.
"""

from __future__ import annotations

import argparse
import mmap
import os
import select
import socket
import struct
import sys


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--app")
    parser.add_argument("--state")
    parser.add_argument("--shared", required=True)
    parser.add_argument("--udp-port", type=int, required=True)
    parser.add_argument("--title", required=True)
    parser.add_argument("--alive-fd", type=int, required=True)
    parser.add_argument("--state-word", type=int, default=1)
    args = parser.parse_args()
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("127.0.0.1", args.udp_port))
    with open(args.shared, "r+b") as handle:
        shared = mmap.mmap(handle.fileno(), 0)
    shared[0:8] = struct.pack("<4sI", b"EMU1", 1)
    shared[24:32] = struct.pack("<Q", int(args.title, 16))
    beat = packets = 0
    ready = False
    while True:
        beat += 1
        shared[12:20] = struct.pack("<II", beat, args.state_word)
        if not ready:
            print("READY", flush=True)
            ready = True
        readable, _, _ = select.select([udp, args.alive_fd], [], [], 1 / 60)
        if args.alive_fd in readable and not os.read(args.alive_fd, 64):
            return 0
        if udp in readable:
            print("packet", udp.recv(64).hex(), flush=True)
            packets += 1
            shared[40:44] = struct.pack("<I", packets)


if __name__ == "__main__":
    sys.exit(main())

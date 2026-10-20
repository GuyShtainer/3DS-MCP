"""A tiny loopback FTP server: just enough of the ftpd homebrew FTP server (mtheall/ftpd) for ``ftplib`` (anonymous login, PASV, NLST).

``listing`` maps a directory to the names NLST returns (any other directory lists nothing). ``commands`` is
every command line received, for assertions.
"""

from __future__ import annotations

import socket
import threading


class FakeFtpd:
    """One thread accepts control connections; each is served on its own thread."""

    def __init__(self, listing: dict[str, list[str]] | None = None) -> None:
        self.listing = listing or {}
        self.commands: list[str] = []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port: int = self.listener.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self.listener.close()

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        data: socket.socket | None = None
        with conn, conn.makefile("rb") as reader:
            conn.sendall(b"220 fake ftpd\r\n")
            for raw in reader:
                line = raw.decode("ascii", "replace").strip()
                self.commands.append(line)
                verb, _, arg = line.partition(" ")
                verb = verb.upper()
                if verb in ("USER", "PASS"):
                    conn.sendall(b"230 logged in\r\n")
                elif verb == "TYPE":
                    conn.sendall(b"200 ok\r\n")
                elif verb == "PASV":
                    data = socket.create_server(("127.0.0.1", 0))
                    port = data.getsockname()[1]
                    conn.sendall(f"227 Entering Passive Mode (127,0,0,1,{port >> 8},{port & 255})\r\n".encode())
                elif verb == "NLST" and data is not None:
                    conn.sendall(b"150 here it comes\r\n")
                    peer, _ = data.accept()
                    with peer:
                        names = self.listing.get(arg.rstrip("/"), [])
                        peer.sendall("".join(f"{name}\r\n" for name in names).encode())
                    data.close()
                    data = None
                    conn.sendall(b"226 done\r\n")
                elif verb == "QUIT":
                    conn.sendall(b"221 bye\r\n")
                    return
                else:
                    conn.sendall(b"502 not here\r\n")

#!/usr/bin/env python3
"""The Azahar functional gate of the debug probe (docs/phase3/PLAN.md section 9 "After the merges" 1; review M3).

``debugprobe/ctr/`` (the thread, the FS port, the tick, the APT hook, the default getter) has never run anywhere. Azahar is its
first run before the console. This script is the "server" of that run: it uses ``threeds_mcp.appprobe``'s own builders to place
request and marker files in the probe folder of the app's SD card, reads the answers and decodes them with H1's decoders, and
prints PASS or FAIL per step. It talks to NO console: only to a folder on this computer (Azahar's emulated SD card), so it is
cloud-buildable and is tested against the host build of the real C core (``tests/test_azahar_probe.py``).

Run it on the Mac while the ``MCPPROBE=1`` build runs in Azahar:

    .venv/bin/python -m tools.azahar_probe --sd <Azahar's sdmc folder> [--proc8 0MCPTEST]

The steps, in order: hello, state, a bottom frame, a top frame, the right eye of the top screen (3D off: NO_EYE is a PASS),
a 5 s hush, the proof after it (hush counted once; polls and FS calls frozen; the flag cleared), a reset (the max epoch moves).
Exit code 0 only when every step passed. Nothing is sent to any file outside ``<sd>/3ds-mcp/probe/<proc8>/``, and nothing
there is ever deleted (the app's own clean-up removes old names).
"""
from __future__ import annotations

import argparse
import os
import secrets
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from threeds_mcp.appprobe import abi
from threeds_mcp.appprobe import frame as frames
from threeds_mcp.appprobe import request as rq

U32 = 1 << 32
REQUEST_LIFE_MS = 60_000                 # the expiry is the app clock plus this
MARKER_BODY = b"\0\0\0\0"
HUSH_S = 5
FRAME_WAIT_S = 20.0                      # a frame waits for the next frame end of the render thread, then a chunked SD write
DEFAULT_WAIT_S = 15.0


class Clock(Protocol):
    def mono(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...


class RealClock:
    def mono(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class NoAnswer(Exception):
    """No answer file appeared in time."""


class BadAnswer(Exception):
    """An answer appeared and could not be used (the text says why)."""


@dataclass
class Step:
    name: str
    ok: bool
    detail: str


@dataclass
class Report:
    steps: list[Step] = field(default_factory=list)

    def add(self, name: str, ok: bool, detail: str) -> bool:
        self.steps.append(Step(name, ok, detail))
        return ok

    @property
    def passed(self) -> bool:
        return bool(self.steps) and all(s.ok for s in self.steps)

    def lines(self) -> list[str]:
        out = [f"{'PASS' if s.ok else 'FAIL'}  {s.name}: {s.detail}" for s in self.steps]
        out.append(f"{'ALL PASS' if self.passed else 'FAILED'}: {sum(s.ok for s in self.steps)} of {len(self.steps)} steps")
        return out


class Client:
    """Requests and answers in one probe folder, as a server session: a random session id, a counter for seq, and the app clock
    taken from the hello (``offset = app_ms - host_ms`` when the answer was seen)."""

    def __init__(self, folder: Path, proc8: str, clock: Clock, *, session: int | None = None, say: Callable[[str], None] = print,
                 wait_s: float = DEFAULT_WAIT_S) -> None:
        self.folder, self.proc8, self.clock, self.say, self.wait_s = folder, proc8, clock, say, wait_s
        self.session = session or secrets.randbelow(0xFFFFFFFE) + 1
        self.seq = 0
        self.nonce: int | None = None
        self.offset_ms: float | None = None       # app clock minus this computer's monotonic clock, in ms

    # ---- the app's clock ------------------------------------------------------------------------------------
    def app_now_ms(self) -> int:
        if self.offset_ms is None:
            raise BadAnswer("no hello was answered yet: the app's clock is unknown")
        return int(self.clock.mono() * 1000.0 + self.offset_ms) % U32

    def _note_clock(self, response: rq.Response, seen: float) -> None:
        self.offset_ms = response.app_ms - seen * 1000.0

    # ---- one exchange ---------------------------------------------------------------------------------------
    def submit(self, cmd: int, *, arg: int = 0, screen: int = 0, eye: int = 0, wait_s: float | None = None) -> rq.Response:
        """req- first, then the marker (the pair is inert until the marker exists), then poll for rsp-. Returns the checked response."""
        self.seq += 1
        nonce = 0 if cmd == rq.CMD_HELLO else self.nonce
        if nonce is None:
            raise BadAnswer("no boot nonce: the hello comes first")
        record = rq.encode_request(cmd, nonce=nonce, session=self.session, seq=self.seq, arg=arg, screen=screen, eye=eye)
        exp = 0 if cmd == rq.CMD_HELLO else (self.app_now_ms() + REQUEST_LIFE_MS) % U32 or 1
        marker = rq.marker_name(record, exp)
        self._create(self.folder / rq.request_name(self.session, self.seq), record)
        self._create(self.folder / marker, MARKER_BODY)
        answer = self.folder / rq.response_name(self.session, self.seq)
        wait_s = self.wait_s if wait_s is None else wait_s
        deadline = self.clock.mono() + wait_s
        while True:
            if answer.is_file():
                seen = self.clock.mono()
                try:
                    response = rq.decode_response(answer.read_bytes(), cmd=cmd, session=self.session, seq=self.seq,
                                                  nonce=None if cmd == rq.CMD_HELLO else self.nonce)
                except abi.ProbeDecodeError as exc:
                    raise BadAnswer(f"the {rq.CMD_NAMES[cmd]} answer is unusable: {exc.text}") from exc
                self._note_clock(response, seen)
                return response
            if self.clock.mono() >= deadline:
                raise NoAnswer(f"no answer to the {rq.CMD_NAMES[cmd]} (seq {self.seq}) within {wait_s:g} s")
            self.clock.sleep(0.1)

    @staticmethod
    def _create(path: Path, data: bytes) -> None:
        """Exclusive create: a name is never reused, so a clash is a bug of this script, not something to overwrite."""
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)

    # ---- the commands ----------------------------------------------------------------------------------------
    def hello(self) -> abi.Pub:
        response = self.submit(rq.CMD_HELLO)
        pub = abi.parse_hello_payload(response)
        self.nonce = pub.header.boot_nonce
        return pub

    def state(self) -> abi.StatePayload:
        return abi.parse_state_payload(self.submit(rq.CMD_STATE))

    def frame(self, screen: int, eye: int) -> tuple[rq.Response, frames.Frame | None]:
        response = self.submit(rq.CMD_FRAME, screen=screen, eye=eye, wait_s=max(self.wait_s, FRAME_WAIT_S))
        if response.result != rq.RESULT_OK:
            return response, None
        return response, frames.decode_frame(response.payload, session=self.session, seq=response.seq, screen=screen, eye=eye)

    def hush(self, seconds: int) -> rq.Response:
        return self.submit(rq.CMD_HUSH, arg=seconds)

    def reset(self) -> int:
        return rq.parse_reset_payload(self.submit(rq.CMD_RESET).payload)


def run(client: Client, report: Report | None = None, *, say: Callable[[str], None] = print) -> Report:
    """All the steps. A step that raises is a FAIL with its message; the steps that need an earlier one stop the run."""
    report = report or Report()

    def step(name: str, body: Callable[[], str]) -> bool:
        try:
            detail = body()
        except (NoAnswer, BadAnswer, abi.ProbeDecodeError, ValueError, OSError) as exc:
            detail = f"{type(exc).__name__}: {getattr(exc, 'text', None) or exc}"
            report.add(name, False, detail)
            say(f"FAIL  {name}: {detail}")
            return False
        report.add(name, True, detail)
        say(f"PASS  {name}: {detail}")
        return True

    held: dict[str, Any] = {}

    def hello() -> str:
        pub = client.hello()
        head = pub.header
        problems = []
        if head.abi_major != 1:
            problems.append(f"ABI {head.abi_major}.{head.abi_minor}, expected 1.x")
        if head.proc8.rstrip("\0") != client.proc8:
            problems.append(f"proc8 {head.proc8!r}, expected {client.proc8!r}")
        if not head.state & 1:
            problems.append("the ready bit is not set")
        if not head.state >> 3 & 1:
            problems.append("files_ok is not set")
        if problems:
            raise BadAnswer("; ".join(problems))
        held["header"] = head
        return f"ABI {head.abi_major}.{head.abi_minor}, build {head.build_id}, boot nonce {head.boot_nonce:08x}, poll {head.poll_ms} ms, frame section {head.frame_bytes} B"

    if not step("hello", hello):
        return report                                                 # nothing else can work without the nonce and the clock

    def state() -> str:
        payload = client.state()
        head = payload.pub.header
        if head.req_session != client.session:
            raise BadAnswer(f"the header's last request is session {head.req_session:08x}, not ours")
        return f"polls {head.polls}, frames {payload.pub.counters.frames}, last request seq {head.req_seq}, {payload.lines} log line(s)"

    step("state", state)

    def frame_step(label: str, screen: int, eye: int, shape: tuple[int, ...], *, no_eye_ok: bool = False) -> Callable[[], str]:
        def body() -> str:
            response, got = client.frame(screen, eye)
            if got is None:
                if no_eye_ok and response.result == rq.RESULT_NO_EYE:
                    return "NO_EYE (3D is off)"
                raise BadAnswer(f"the frame answer is {response.result_name}"
                                + (f" (the frame needs {frames.parse_too_big_payload(response.payload, session=client.session, seq=response.seq, screen=screen, eye=eye)} B)"
                                   if response.result == rq.RESULT_TOO_BIG else ""))
            head = got.header
            if head.width not in shape or head.height != 240:
                raise BadAnswer(f"{head.width}x{head.height}, expected {' or '.join(map(str, shape))} x 240")
            rgb = got.to_rgb()
            distinct = len({rgb[i : i + 3] for i in range(0, len(rgb), 3 * 97)})
            return f"{head.width}x{head.height} {frames.FORMAT_NAMES[head.format]}, app frame {head.app_frame}, {distinct} distinct colour(s) sampled"
        return body

    step("frame bottom", frame_step("bottom", 1, 0, (320,)))
    step("frame top", frame_step("top", 0, 0, (400, 800)))
    step("frame top right eye", frame_step("top right", 0, 1, (400, 800), no_eye_ok=True))

    def hush() -> str:
        before = client.state().pub.header
        held["hush_before"] = before
        response = client.hush(HUSH_S)
        payload = rq.parse_hush_payload(response.payload)
        span = (payload.hush_until_ms - response.app_ms) % U32
        if not (HUSH_S * 1000 - 2500) <= span <= HUSH_S * 1000 + REQUEST_LIFE_MS:
            raise BadAnswer(f"the hush ends {span} ms after the app's sample, for a {HUSH_S} s hush")
        held["hush_end_app"] = payload.hush_until_ms
        return f"set for {HUSH_S} s, ends {span} ms after the app's sample (clock epoch {payload.clock_epoch})"

    if step("hush", hush):
        def after_hush() -> str:
            end_app = held["hush_end_app"]
            while ((end_app - client.app_now_ms()) % U32) < (1 << 31) and (end_app - client.app_now_ms()) % U32 > 0:
                client.clock.sleep(0.25)
            client.clock.sleep(1.0)                                   # the app's first poll after the hush
            head = client.state().pub.header
            before = held["hush_before"]
            problems = []
            if head.hush_count != before.hush_count + 1:
                problems.append(f"hush_count {before.hush_count} -> {head.hush_count}, expected +1")
            if head.state >> 1 & 1:
                problems.append("the hushed bit is still set")
            if head.hush_polls_at_start != head.hush_polls_at_end:
                problems.append(f"polls were not frozen ({head.hush_polls_at_start} -> {head.hush_polls_at_end})")
            if head.hush_fs_calls_at_start != head.hush_fs_calls_at_end:
                problems.append(f"FS calls were not frozen ({head.hush_fs_calls_at_start} -> {head.hush_fs_calls_at_end})")
            if problems:
                raise BadAnswer("; ".join(problems))
            return f"hush counted once, polls frozen at {head.hush_polls_at_start}, FS calls frozen at {head.hush_fs_calls_at_start}"

        step("hush proof", after_hush)

    def reset() -> str:
        before = client.state().pub.counters.max_epoch
        epoch = client.reset()
        after = client.state().pub.counters
        if epoch != before + 1 or after.max_epoch != epoch:
            raise BadAnswer(f"max_epoch {before} -> answer {epoch} -> state {after.max_epoch}")
        return f"max epoch {before} -> {epoch}, frame_us_max restarted at {after.frame_us_max} us"

    step("reset", reset)
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Azahar functional gate of the debug probe (tools/azahar_probe.py)")
    parser.add_argument("--sd", required=True, help="the emulated SD card's root folder (its 3ds-mcp/ folder is inside)")
    parser.add_argument("--proc8", default="0MCPTEST", help="the app's 8-character process name (the probe folder's name)")
    parser.add_argument("--wait", type=float, default=DEFAULT_WAIT_S, help="seconds to wait for an answer (default %(default)s)")
    return parser


def main(argv: list[str] | None = None, *, clock: Clock | None = None, say: Callable[[str], None] = print) -> int:
    args = build_parser().parse_args(argv)
    folder = Path(args.sd) / "3ds-mcp" / "probe" / args.proc8
    if not folder.is_dir():
        say(f"refused: {folder} does not exist: start the MCPPROBE=1 build in Azahar first (the app creates its probe folder). Nothing was written.")
        return 2
    client = Client(folder, args.proc8, clock or RealClock(), say=say, wait_s=args.wait)
    report = run(client, say=say)
    for line in report.lines()[-1:]:
        say(line)
    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())

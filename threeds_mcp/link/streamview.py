"""What the Mac does with a run of stream records (PLAN 5.6): collapse the "same" runs, pick the frames a contact sheet shows,
compose the sheet, and write a run to a folder.

Pure of sockets: it works on ``StreamRecord`` values and on files. JPEGs are decoded only for the frames a sheet shows (the pure
Python decoder takes about a second per 400x240 frame); ``RecordWriter`` writes the JPEG bytes as they came, without decoding.
A recorded folder holds ``NNNNN-sSEQ-<screen>.jpg`` per real frame, ``records.jsonl`` with ONE line for every record (real, same
and stopped, so a still picture is visible in the clip; a "gap" line names seqs the ring rolled past), and ``manifest.json`` written last: ``status`` is ``complete``, or the
word of what ended the run early (``lost``, ``stopped``). A folder with no manifest is a run that was cut off.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from threeds_mcp.link import jpegdec
from threeds_mcp.link.convert import upright
from threeds_mcp.link.stream import StreamRecord, StreamSession
from threeds_mcp.screens.image import Pixels, downscale

CELL_WIDTH = {"top": 200, "bottom": 160}  # a full-size frame is shown at half size, a half-size frame as it is
GAP = 4
BACKGROUND = (40, 40, 40)
MAX_COLUMNS = 3
STOP_NOTE_S = 4.0  # the console gives up a stream at 3 s without a frame and then says why: wait that long for it


@dataclass(frozen=True)
class Segment:
    """One real frame and the run of "same" records that followed it before the next real frame."""

    record: StreamRecord
    same_count: int = 0
    held_s: float = 0.0  # arrival of the last same record minus the real one: how long the picture stood still


def segments(records: list[StreamRecord]) -> list[Segment]:
    """Collapse a run of records into one ``Segment`` per real frame. "Same" records before the first real one (a window that
    began mid-run) and a stopped record belong to no frame and are left out."""
    out: list[Segment] = []
    for record in records:
        if record.kind == "real":
            out.append(Segment(record))
        elif record.kind == "same" and out:
            last = out[-1]
            out[-1] = Segment(last.record, last.same_count + 1, record.arrived - last.record.arrived)
    return out


class SegmentCollector:
    """Collects a window as it arrives, keeping only what a sheet can show: one ``Segment`` per real frame (its JPEG bytes
    stay with it) and the counts. "Same" and "stopped" records are counted and dropped at once, so memory grows with the real
    frames of the window only (N5)."""

    def __init__(self) -> None:
        self.segments: list[Segment] = []
        self.real = self.same = 0
        self.first_arrived: float | None = None

    def add(self, record: StreamRecord) -> None:
        if self.first_arrived is None:
            self.first_arrived = record.arrived
        if record.kind == "real":
            self.segments.append(Segment(record))
            self.real += 1
        elif record.kind == "same":
            self.same += 1
            if self.segments:
                last = self.segments[-1]
                self.segments[-1] = Segment(last.record, last.same_count + 1, record.arrived - last.record.arrived)


def pick(items: list[Segment], max_frames: int) -> list[Segment]:
    """At most ``max_frames`` segments, spread evenly over the run, the first and the last always among them."""
    if max_frames < 1:
        raise ValueError("max_frames must be at least 1")
    if len(items) <= max_frames:
        return list(items)
    if max_frames == 1:
        return [items[-1]]
    last = len(items) - 1
    return [items[round(i * last / (max_frames - 1))] for i in range(max_frames)]


def _shrink(pic: Pixels, screen: str) -> Pixels:
    factor = max(1, pic.width // CELL_WIDTH.get(screen, 200))
    if pic.width % factor or pic.height % factor:
        factor = 1
    return downscale(pic, factor)


def contact_sheet(cells: list[tuple[str, Pixels]]) -> Pixels:
    """Tile ``(screen name, upright picture)`` cells row by row, left to right, three to a row, with a 4 px grey gap. No
    caption is drawn on the picture: the reply lists the frames in the same order."""
    if not cells:
        raise ValueError("a contact sheet needs at least one frame")
    shown = [_shrink(pic, screen) for screen, pic in cells]
    cell_w, cell_h = max(p.width for p in shown), max(p.height for p in shown)
    cols = min(MAX_COLUMNS, len(shown))
    rows = -(-len(shown) // cols)
    width, height = cols * cell_w + (cols + 1) * GAP, rows * cell_h + (rows + 1) * GAP
    canvas = bytearray(bytes(BACKGROUND) * (width * height))
    for index, pic in enumerate(shown):
        x0 = GAP + (index % cols) * (cell_w + GAP)
        y0 = GAP + (index // cols) * (cell_h + GAP)
        for y in range(pic.height):
            at = ((y0 + y) * width + x0) * 3
            canvas[at : at + pic.width * 3] = pic.rgb[y * pic.width * 3 : (y + 1) * pic.width * 3]
    return Pixels(width, height, bytes(canvas))


def follow(
    session: StreamSession,
    seconds: float,
    on_record: Callable[[StreamRecord], None],
    on_gap: Callable[[int, int], None] | None = None,
) -> str:
    """Hand every record that arrives in the next ``seconds`` real seconds to ``on_record`` (in order, none missed while the
    ring still holds them), then return ``done``. Returns the session's state (``lost``, ``stopped``, ``idle``) when the stream
    ended before the time was up, after the records that were already in hand are delivered, and ``stale`` when no record of
    any kind (the console sends a "same" record at least every 500 ms) arrived for more than the session's stale limit:
    a window that falls into such a gap is not passed off as a full one (PLAN 5.6). Before ``stale`` is returned the gap is
    watched up to ``STOP_NOTE_S``, so that a console that is giving the stream up gets to say so: its stopped record is
    delivered and the answer is ``stopped`` (or ``lost``), with the console's own reason. When the ring rolled past a slow consumer
    the seqs skip (they rise by 1 per record): ``on_gap(first_missed, last_missed)`` is called before the next record (N4)."""
    now = time.monotonic()
    end = now + seconds
    behind = session.real(session.quiet_s())  # the quiet time already behind the window counts (no record yet: the clock starts now)
    limit = session.real(session.stale_s)  # both in real seconds: the session clock may run fast under a test
    note_limit = session.real(max(session.stale_s, STOP_NOTE_S))
    last = now if behind == float("inf") else now - behind
    seen = max((r.seq for r in session.records()), default=-1)
    counting = seen >= 0  # the first FRAME of a connection follows the handshake frames in the console's seq: no gap before it
    while True:
        now = time.monotonic()
        quiet = limit - (now - last)
        if quiet <= 0:
            return _end_of_gap(session, seen, last + note_limit, on_record)
        left = end - now
        if left <= 0:
            return "done"
        record = session.wait_for_record(seen, min(left, quiet))
        if record is None:
            if session.state != "running":
                return session.state
            continue
        last = time.monotonic()
        if on_gap is not None and counting and record.seq > seen + 1:
            on_gap(seen + 1, record.seq - 1)
        seen, counting = record.seq, True
        on_record(record)
        if record.kind == "stopped":
            return "stopped"


def _end_of_gap(session: StreamSession, seen: int, deadline: float, on_record: Callable[[StreamRecord], None]) -> str:
    """A window fell into a gap: ``stopped`` (its record delivered) or the session's end state when the console ends the
    stream before ``deadline`` (``time.monotonic``), else ``stale``: also when pictures come again, the gap happened."""
    while session.state == "running" and (left := deadline - time.monotonic()) > 0:
        record = session.wait_for_record(seen, left)
        if record is None:
            continue
        if record.kind != "stopped":
            return "stale"
        break
    for record in session.records():
        if record.seq > seen and record.kind == "stopped":
            on_record(record)
            return "stopped"
    return "stale" if session.state == "running" else session.state


class RecordWriter:
    """Writes one run into a fresh folder. ``add`` is called per record; ``finish`` writes the manifest last."""

    def __init__(self, folder: Path) -> None:
        folder.mkdir(parents=True, exist_ok=False)
        self.folder = folder
        self._log = open(folder / "records.jsonl", "w", encoding="utf-8")  # noqa: SIM115 - closed in finish
        self._first: float | None = None
        self.real = self.same = 0
        self.files = 0
        self.gaps: list[tuple[int, int]] = []  # seq ranges the ring rolled past before they were read
        self.missed = 0

    def note_gap(self, first: int, last: int) -> None:
        """Records ``first`` to ``last`` (seq) were lost to the ring: a line in ``records.jsonl`` and an entry in the manifest."""
        self.gaps.append((first, last))
        self.missed += last - first + 1
        self._log.write(json.dumps({"n": self.real + self.same, "kind": "gap", "first_seq": first, "last_seq": last, "missed": last - first + 1}) + "\n")
        self._log.flush()

    def add(self, record: StreamRecord) -> None:
        if self._first is None:
            self._first = record.arrived
        line: dict[str, object] = {"n": self.real + self.same, "seq": record.seq, "kind": record.kind, "rung": record.rung,
                                   "t_s": round(record.arrived - self._first, 3)}  # fmt: skip
        if record.kind == "real":
            names = []
            for header, data, screen in zip(record.headers, record.jpegs, record.screens, strict=True):
                name = f"{self.real:05d}-s{record.seq}-{screen}.jpg"
                (self.folder / name).write_bytes(data)  # the bytes as they came: no decode
                names.append({"file": name, "screen": screen, "pixels": header.pixels, "lines": header.lines})
                self.files += 1
            line["images"] = names
            line["half"] = record.half
            self.real += 1
        elif record.kind == "same":
            line.update(ref_seq=record.ref_seq, tick=record.tick)
            self.same += 1
        else:
            line.update(code=record.code, detail=record.detail)
        self._log.write(json.dumps(line) + "\n")
        self._log.flush()

    def finish(self, status: str, cause: str = "") -> Path:
        """Close the log and write ``manifest.json`` (by a rename, so the file is whole or absent)."""
        self._log.close()
        body = {"status": status, "cause": cause, "real_frames": self.real, "same_records": self.same, "jpeg_files": self.files,
                "missed_records": self.missed, "seq_gaps": [{"first_seq": a, "last_seq": b} for a, b in self.gaps]}
        tmp = self.folder / "manifest.json.part"
        tmp.write_text(json.dumps(body, indent=1), encoding="utf-8")
        os.replace(tmp, self.folder / "manifest.json")
        return self.folder


def sheet_from_run(folder: Path, max_frames: int = 6, screen: str = "top") -> tuple[Pixels, list[dict[str, object]]]:
    """An offline and test helper: no tool reaches it. A contact sheet from a recorded folder: the real frames of ``records.jsonl`` that hold ``screen``, collapsed and picked
    like ``pick``, decoded from their JPEG files. Returns the sheet and one dict per shown frame (``seq``, ``t_s``,
    ``same_after``, ``held_s``). Raises ``FileNotFoundError``, ``ValueError`` (no such frame) or ``jpegdec.JpegError``."""
    lines = [json.loads(text) for text in (folder / "records.jsonl").read_text(encoding="utf-8").splitlines() if text]
    entries: list[dict[str, object]] = []
    for line in lines:
        if line["kind"] == "real":
            entries.append({**line, "same_after": 0, "held_s": 0.0})
        elif line["kind"] == "same" and entries:
            entries[-1]["same_after"] = int(entries[-1]["same_after"]) + 1  # type: ignore[call-overload]
            entries[-1]["held_s"] = round(float(line["t_s"]) - float(entries[-1]["t_s"]), 3)  # type: ignore[arg-type]
    holding = [e for e in entries if any(i["screen"] == screen for i in e["images"])]  # type: ignore[union-attr]
    if not holding:
        raise ValueError(f"the run holds no frame of the {screen} screen")
    chosen = [holding[i] for i in _spread(len(holding), max_frames)]
    cells: list[tuple[str, Pixels]] = []
    for entry in chosen:
        image = next(i for i in entry["images"] if i["screen"] == screen)  # type: ignore[union-attr]
        width, height, red, green, blue = jpegdec.decode((folder / image["file"]).read_bytes())
        if (width, height) != (image["pixels"], image["lines"]):
            raise jpegdec.JpegError("a recorded JPEG is not the size its record says")
        cells.append((screen, upright(red, green, blue, image["pixels"], image["lines"])))
    info = [{"seq": e["seq"], "t_s": e["t_s"], "same_after": e["same_after"], "held_s": e["held_s"]} for e in chosen]
    return contact_sheet(cells), info


def _spread(count: int, wanted: int) -> list[int]:
    if count <= wanted:
        return list(range(count))
    if wanted == 1:
        return [count - 1]
    return [round(i * (count - 1) / (wanted - 1)) for i in range(wanted)]

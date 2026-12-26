"""JUnit XML and Markdown reports for ``3ds-mcp run`` (B4 plan section 2.5). Both scrub every outcome first and write
to a temp file in the target folder, then ``os.replace`` it, so a failure leaves no partial file."""

from __future__ import annotations

import os
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from pathlib import Path

from threeds_mcp.runcli.codes import UNACCEPTED_TEXT, Outcome, Verdict
from threeds_mcp.runcli.scrub import Scrub

MODES = ("emulator", "hardware", "report")
PRIVATE_LINE = "Run folders are private; open them with n3ds_run_diff."
LATCHED_TEXT = "latched: Guy clears it in the guard"
EMULATOR_UNKNOWN_TEXT = "UNKNOWN on the emulator: a step could not tell what happened; nothing latched"


class ReportWriteError(OSError):
    """The report could not be written: the runner ends with exit code 4 (not run, infrastructure)."""

    exit_code = 4


def write_junit(path: Path, outcomes: Sequence[Outcome], scrub: Scrub, *, mode: str) -> None:
    """Write one ``<testsuite>`` with one ``<testcase>`` per outcome."""
    _check_mode(mode)
    clean = [scrub.outcome(o) for o in outcomes]
    count = _counts(clean)
    suite = ET.Element("testsuite", {
        "name": f"3ds-mcp run ({mode})", "tests": str(len(clean)), "failures": str(count[Verdict.FAIL]),
        "errors": str(count[Verdict.UNKNOWN] + count[Verdict.NOT_RUN]), "skipped": str(count[Verdict.UNPROVEN]),
        "time": f"{sum(o.seconds for o in clean):.3f}",
    })  # fmt: skip
    for outcome in clean:
        suite.append(_testcase(outcome, mode))
    ET.indent(suite)
    _write(path, lambda handle: ET.ElementTree(suite).write(handle, encoding="utf-8", xml_declaration=True))


def write_markdown(
    path: Path, outcomes: Sequence[Outcome], scrub: Scrub, *, mode: str, batch_id: str, exit_code: int, catalog: str = ""
) -> None:
    """Write the header, one table row per recipe and the fixed closing lines."""
    _check_mode(mode)
    clean = [scrub.outcome(o) for o in outcomes]
    count = _counts(clean)
    lines = [
        f"# 3ds-mcp run ({mode})", "", f"- batch: {scrub.text(batch_id, known=False)}", f"- mode: {mode}",
        "- counts: " + ", ".join(f"{v.value} {count[v]}" for v in Verdict), f"- exit code: {exit_code}", "",
        "| recipe | verdict | reason | step | seconds | run |", "|---|---|---|---|---|---|",
    ]  # fmt: skip
    for o in clean:
        step = "" if o.step < 0 else str(o.step)
        reason = _cell(o.reason or o.cause)
        lines.append(f"| {_cell(o.label)} | {o.verdict.value} | {reason} | {step} | {o.seconds:.1f} | {_cell(o.run_public)} |")
    lines.append("")
    if mode == "emulator":
        lines += ["Not judged: timing (the emulator does not model the console's speed).", ""]
    if any(o.unaccepted for o in clean):
        lines += [f"{UNACCEPTED_TEXT.capitalize()}: {', '.join(_cell(o.label) for o in clean if o.unaccepted)}", ""]
    if catalog:
        lines += [f"Catalog: {scrub.text(catalog, known=False)}", ""]
    lines.append(PRIVATE_LINE)
    text = "\n".join(lines) + "\n"
    _write(path, lambda handle: handle.write(text.encode("utf-8")))


def _check_mode(mode: str) -> None:
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode!r}")


def _counts(outcomes: Sequence[Outcome]) -> dict[Verdict, int]:
    return {verdict: sum(1 for o in outcomes if o.verdict is verdict) for verdict in Verdict}


def _cell(text: str) -> str:
    return text.replace("|", "/").replace("\n", " ")


def _testcase(outcome: Outcome, mode: str) -> ET.Element:
    case = ET.Element("testcase", {"classname": f"3ds-mcp.{mode}", "name": outcome.label, "time": f"{outcome.seconds:.3f}"})
    verdict = outcome.verdict
    if verdict is Verdict.FAIL:
        ET.SubElement(case, "failure", {"message": f"FAIL: {outcome.reason}".rstrip(": ")})
    elif verdict is Verdict.UNKNOWN:
        ET.SubElement(case, "error", {"type": "UNKNOWN", "message": EMULATOR_UNKNOWN_TEXT if mode == "emulator" else LATCHED_TEXT})
    elif verdict is Verdict.NOT_RUN:
        ET.SubElement(case, "error", {"type": "NOT_RUN", "message": outcome.cause or "not run"})
    elif verdict is Verdict.UNPROVEN:
        ET.SubElement(case, "skipped", {"message": "UNPROVEN"})
    props = ET.SubElement(case, "properties")
    diff = ",".join(f"{k}={v}" for k, v in sorted((outcome.diff or {}).items()))
    fields = {"mode": mode, "verdict": verdict.value, "reason": outcome.reason, "step": str(outcome.step),
              "detail": outcome.detail, "build": outcome.build, "run": outcome.run_public, "diff": diff,
              **({"manifest": UNACCEPTED_TEXT} if outcome.unaccepted else {})}  # fmt: skip
    for name, value in fields.items():
        ET.SubElement(props, "property", {"name": name, "value": value})
    return case


def _write(path: Path, fill: Callable[[object], object]) -> None:
    """Fill a temp file next to ``path`` and move it over; remove the temp file on any failure."""
    tmp_name = ""
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        with os.fdopen(fd, "wb") as handle:
            fill(handle)
        os.replace(tmp_name, path)
    except OSError as err:
        if tmp_name:
            Path(tmp_name).unlink(missing_ok=True)
        raise ReportWriteError(f"cannot write the report: {err.strerror or err}") from err

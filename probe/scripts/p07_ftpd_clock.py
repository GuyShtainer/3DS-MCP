"""P0.7 ftpd and clock (sitting 1 row 9): ftpd is never shot.

Uploads a generated 1 MB file, times a read back, deletes it.  Lists sdmc:/luma/screenshots and keeps
ONLY the names of this run's shots (taken from the run folder's shots.json; every other name is dropped
unread).  Pools (host send time, name time) of all the run's shots into one linear fit and compares it
with the clock bootstrap of P0.3.  Never lists or records any other SD folder.
Usage: ``python -m probe.scripts.p07_ftpd_clock --host IP [--ftp-port 5000]``.
"""
from __future__ import annotations

import io
import json
import math
import random
import statistics

from probe import shot
from probe.scripts import _common as c

FILE_BYTES = 1024 * 1024
REMOTE_FILE = "/3ds-mcp/ftp-probe.bin"
SHOT_FOLDER = "/luma/screenshots"


def fit_line(xs: list[float], ys: list[float]) -> dict:
    """Least squares y = a + b x; returns slope, intercept at x-mean and the residual std (same units)."""
    n = len(xs)
    if n < 2:
        raise ValueError("need at least two points")
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        raise ValueError("all x equal")
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    residuals = [y - (my + slope * (x - mx)) for x, y in zip(xs, ys)]
    return {"n": n, "slope": slope, "y_at_mean_x": my, "x_mean": mx,
            "residual_std": math.sqrt(sum(r * r for r in residuals) / max(n - 2, 1))}


def own_points(run_dir) -> list[dict]:
    path = run_dir / "shots" / "shots.json"
    shots = json.loads(path.read_text()) if path.is_file() else []
    return [s for s in shots if s.get("top_name") and s.get("a_sent_wall") is not None]


def run(probe: c.Probe) -> None:
    probe.attended("Close FBI and launch ftpd (it is never screenshotted), then continue.")
    clock = probe.deps.clock
    ftp = probe.deps.ftp_factory(probe.host, probe.args.ftp_port)
    try:
        blob = random.Random(7).randbytes(FILE_BYTES)
        t0 = clock.mono()
        ftp.storbinary(f"STOR {REMOTE_FILE}", io.BytesIO(blob))
        up_ms = (clock.mono() - t0) * 1000
        sink = io.BytesIO()
        t0 = clock.mono()
        ftp.retrbinary(f"RETR {REMOTE_FILE}", sink.write)
        down_ms = (clock.mono() - t0) * 1000
        ftp.delete(REMOTE_FILE)
        probe.note("throughput", {"upload_ms": up_ms, "download_ms": down_ms, "roundtrip_ok": sink.getvalue() == blob,
                                  "upload_kb_s": FILE_BYTES / 1024 / max(up_ms / 1000, 1e-9),
                                  "download_kb_s": FILE_BYTES / 1024 / max(down_ms / 1000, 1e-9)})
        points = own_points(probe.run_dir)
        mine = {p["top_name"] for p in points}
        listed = [name for name in ftp.nlst(SHOT_FOLDER) if name.rsplit("/", 1)[-1].split("_top")[0] in mine]
        probe.note("run_shots_listed", len(listed))
    finally:
        ftp.quit()
    if len(points) >= 2:
        xs = [shot.host_1900_ms(p["a_sent_wall"]) for p in points]
        fit = fit_line(xs, [float(p["top_console_ms"]) for p in points])
        boot = probe.run_dir / "clock.json"
        if boot.is_file():
            offset = json.loads(boot.read_text())["offset_ms"]
            fit["mean_delay_after_bootstrap_ms"] = fit["y_at_mean_x"] - fit["x_mean"] - offset
        probe.note("fit", fit)
    else:
        probe.note("fit", "fewer than two shots in this run folder: take shots first (P0.2)")


def main(argv: list[str] | None = None, deps: c.Deps | None = None) -> int:
    return c.run_probe("p07_ftpd_clock", run, argv, deps, __doc__.splitlines()[0],
                       lambda p: p.add_argument("--ftp-port", type=int, default=c.FTP_PORT))


if __name__ == "__main__":
    raise SystemExit(main())

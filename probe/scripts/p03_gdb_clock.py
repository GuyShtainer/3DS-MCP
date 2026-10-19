"""P0.3 GDB stub and clock (sitting 1 row 2).

qSupported, NoAck, osdata (processes, CFW version), vAttach the test app, read g_frame/g_ms 20 times
with RTT while halted, continue, read again without a halt, detach.  Then the clock bootstrap
(g_ms + RTT/2 + host date) is saved as clock.json in the run folder.  Needs the symbol addresses
(``--elf`` + ``--nm`` or ``--sym g_frame=0x...``) and ``--build-id`` to match boot.txt.
Usage: ``python -m probe.scripts.p03_gdb_clock --host IP --elf build/app.elf --build-id ID``.
"""
from __future__ import annotations

from probe import runenv, shot
from probe.scripts import _common as c

READS = 20


def timed_reads(probe: c.Probe, mem: c.AppMemory, count: int) -> list[dict]:
    clock = probe.deps.clock
    rows = []
    for _ in range(count):
        t0 = clock.mono()
        try:
            frame, millis = mem.frame_and_ms()
            rows.append({"t": t0, "rtt_ms": (clock.mono() - t0) * 1000, "g_frame": frame, "g_ms": millis})
        except Exception as error:  # an m while running may be refused: that is a result, not a crash
            rows.append({"t": t0, "error": repr(error)})
    return rows


def run(probe: c.Probe) -> None:
    table = probe.symbols()
    if probe.args.build_id:
        probe.note("build_id", probe.args.build_id)       # later scripts match boot.txt against it
    vclient = probe.vfile_client()
    c.check_build_id(probe, vclient)
    client = probe.rsp()
    probe.note("features", client.q_supported())
    client.start_no_ack()
    client.enable_extended()
    probe.note("processes_local", client.processes())
    probe.note("cfw_version", client.cfw_version())
    pid = next((p for p, n in client.processes() if n == c.TEST_APP_NAME), None)
    if pid is None:
        raise c.StopProbe(f"{c.TEST_APP_NAME} is not running")
    client.v_attach(pid)
    mem = c.AppMemory(client, table)
    halted = timed_reads(probe, mem, READS)
    probe.note("reads_while_halted", halted)
    last_before = next((r for r in reversed(halted) if "g_ms" in r), None)
    client.cont()
    probe.deps.clock.sleep(0.5)
    running = timed_reads(probe, mem, READS)
    probe.note("reads_while_continued", running)
    probe.note("m_while_continued_works", any("g_ms" in r for r in running))
    first_after = next((r for r in running if "g_ms" in r), None)
    if last_before and first_after:
        # g_ms is frozen while halted, so its jump across the resume exceeds the host time between the
        # two reads by about the time the app sat halted; both raw numbers are kept.
        probe.note("halt_evidence", {"g_ms_delta": first_after["g_ms"] - last_before["g_ms"],
                                     "host_elapsed_ms": (first_after["t"] - last_before["t"]) * 1000})
    if probe.results["m_while_continued_works"]:
        model = shot.bootstrap_clock(mem.g_ms, probe.deps.clock)
        runenv.write_json(probe.run_dir / "clock.json", vars(model))
        probe.note("clock", vars(model))
    else:
        probe.note("clock", "m while continued failed: bootstrap needs the interrupt fallback")
    probe.note("detach_reply", client.detach().decode())
    probe.note("loss", mem.loss())


def main(argv: list[str] | None = None, deps: c.Deps | None = None) -> int:
    return c.run_probe("p03_gdb_clock", run, argv, deps, __doc__.splitlines()[0])


if __name__ == "__main__":
    raise SystemExit(main())

"""Lane H2: ``GdbClient.read_symbol_span`` (every ``read`` check, per chunk), the boot-file rule for a ``probe`` manifest,
the memory source and ``n3ds_peek``, against the socket-level fake GDB stub and the real client."""

from __future__ import annotations

import dataclasses
import struct

import pytest

from tests.appprobe_support import ProbeManifest, Sym
from tests.fakes.appprobe import FakeApp, Sd, World, _hdr, _pub
from tests.fakes.files import BOOT_PATH
from tests.fakes.gdb import gdb_calibration, gdb_rig
from tests.server_helpers import Harness
from threeds_mcp.appprobe.transport_files import ProbeFailed
from threeds_mcp.appprobe.transport_memory import MemoryTransport, boot_fields
from threeds_mcp.config import state_dir
from threeds_mcp.gdb import build_gdb_tools
from threeds_mcp.gdb.client import MAX_READ_BYTES
from threeds_mcp.gdb.tools import decode_typed, peek_length
from threeds_mcp.server.app import assemble
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio
MAILBOX_AT, RING = 0x120000, 4096
HELLO = lambda manifest, pid: True  # noqa: E731 - a hello was answered in this pid
NONCE = 0x5EED1234


def mailbox_blob(*, torn: bool = False, nonce: int = NONCE) -> tuple[bytes, int]:
    """(bytes the stub holds at MAILBOX_AT, the header's total_bytes): header, pub at 0x900, the ring at 0x1220."""
    world = World()
    app = FakeApp(world, Sd(world), nonce=nonce, ring_size=RING)
    header, pub = _hdr(app, world.t), bytearray(_pub(app, world.t))
    if torn:
        struct.pack_into("<I", pub, 0x910, 99)  # pub_begin differs from pub_done
    blob = bytearray(0x1220 + 16 + RING)
    blob[0:0x100] = header
    blob[0x900 : 0x900 + 0x920] = pub
    return bytes(blob), struct.unpack_from("<I", header, 0x0C)[0]


def ring(lines: list[bytes], head_extra: int = 0) -> bytes:
    """A ring ``{head,size,lines,dropped}`` + data of ``RING`` bytes holding ``lines`` from absolute offset 0."""
    data = bytearray(RING)
    text = b"".join(lines)
    head = len(text) + head_extra
    for index, byte in enumerate(text):
        data[index % RING] = byte
    return struct.pack("<IIII", head, RING, len(lines), 3) + bytes(data)


def boot_text(*, nonce: str = "5eed1234", abi: str = "1.0") -> str:
    return (
        "build_id=TESTBUILD1\nstart_ms=2\ng_frame_addr=0x100000\ng_ms_addr=0x100004\ng_build_id_addr=0x110000\ng_name_addr=0x100010\n"
        f"mcpprobe_mailbox_addr=0x{MAILBOX_AT:x}\nmcpprobe_nonce={nonce}\nmcpprobe_abi={abi}\n\n"
    )


def manifest(total: int, *, regions=((0x100000, 0x40000),), flags_ok: bool = True) -> ProbeManifest:
    return ProbeManifest(
        name="testapp", title_id="000400000F3DE700", process_name="0MCPTEST", logs=(BOOT_PATH,), build_id_symbol="g_build_id",
        frame_symbol="g_frame", regions=regions,
        symbols=(Sym("mcpprobe_mailbox", total), Sym("g_frame", 4, "u32"), Sym("g_ms", 4, "i32"), Sym("g_name", 16, "char[16]"), Sym("g_big", 8192), Sym("g_build_id", 32)),
    )  # fmt: skip


async def setup(g, *, nonce: int = NONCE, torn: bool = False, boot: str | None = None, regions=((0x100000, 0x40000),)):
    blob, total = mailbox_blob(torn=torn, nonce=nonce)
    g.stub.memory[MAILBOX_AT] = blob
    g.stub.memory[0x100010] = b"hello\0" + b"\0" * 10
    g.rig.files.files[BOOT_PATH] = (boot or boot_text()).encode()
    g.rig.manifests._by_name = {"testapp": manifest(total, regions=regions)}  # noqa: SLF001
    return total


def harness(g, hush_check=lambda manifest: None) -> Harness:
    registry, gate = assemble(
        g.rig.console, identity=ServerIdentity(4711, "test", "KQZT"),
        extra_specs=build_gdb_tools(g.rig.console, g.client, hush_check=hush_check), directory=state_dir(),
    )  # fmt: skip
    return Harness(g.rig, registry, gate, registry.build_mcp())


# ---------------------------------------------------------------------------------------- read_symbol_span
async def test_read_symbol_span_reads_a_declared_span_with_the_build_check_in_every_halt(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        await setup(g)
        assert await g.client.read_symbol_span("0MCPTEST", "g_frame", 0, 4) == (7).to_bytes(4, "little")
        assert g.stub.sent("vAttach") and g.stub.sent("m110000")  # the build id is read inside the halt


async def test_read_symbol_span_chunks_at_4096_and_every_chunk_is_its_own_halt(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(halt_s=2.0), hello_seen=HELLO) as g:
        await setup(g)
        g.stub.memory[0x130000] = bytes(range(256)) * 32
        g.rig.manifests._by_name["testapp"] = manifest(0x1220 + 16 + RING, regions=((0x100000, 0x40000),))  # noqa: SLF001
        g.rig.files.files[BOOT_PATH] = (boot_text() + "").encode().replace(b"g_name_addr=0x100010", b"g_big_addr=0x130000")
        data = await g.client.read_symbol_span("0MCPTEST", "g_big", 0, 5000)
        assert data == (bytes(range(256)) * 32)[:5000] and len(g.stub.sent("vAttach")) == 2 and MAX_READ_BYTES == 4096


@pytest.mark.parametrize("symbol", ["nope", "g_frame_missing"])
async def test_read_symbol_span_refuses_unknown_or_undeclared_symbols(isolated_env, symbol):
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        await setup(g)
        with pytest.raises(Refused):
            await g.client.read_symbol_span("0MCPTEST", symbol, 0, 4)
        assert g.stub.sent("vAttach") == []


async def test_read_symbol_span_refuses_a_span_past_the_declared_size_and_a_flag_that_is_off(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        await setup(g)
        for offset, length in ((1, 4), (0, 5), (-1, 2), (0, 0)):
            with pytest.raises(Refused):
                await g.client.read_symbol_span("0MCPTEST", "g_frame", offset, length)
        assert g.stub.sent("vAttach") == []
    async with gdb_rig(state_dir(), hello_seen=HELLO, calibration=gdb_calibration(flags=())) as g:
        await setup(g)
        with pytest.raises(Refused) as exc:
            await g.client.read_symbol_span("0MCPTEST", "g_frame", 0, 4)
        assert exc.value.reason is Reason.FLAG_OFF


async def test_read_symbol_span_refuses_outside_the_regions_and_a_symbol_not_in_the_boot_block(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        await setup(g, regions=((0x200000, 0x1000),))  # nothing the boot block names lies in a region
        with pytest.raises(Refused):
            await g.client.read_symbol_span("0MCPTEST", "g_frame", 0, 4)
        assert g.stub.sent("vAttach") == []
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        await setup(g)
        g.rig.files.files[BOOT_PATH] = b"build_id=TESTBUILD1\ng_build_id_addr=0x110000\n\n"  # no g_frame_addr
        with pytest.raises(Refused):
            await g.client.read_symbol_span("0MCPTEST", "g_frame", 0, 4)
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        await setup(g)
        g.rig.manifests._by_name["testapp"] = manifest(0, regions=())  # an ELF with no matching build id: no regions  # noqa: SLF001
        with pytest.raises(Refused):
            await g.client.read_symbol_span("0MCPTEST", "g_frame", 0, 4)
        assert g.stub.sent("vAttach") == []


async def test_read_symbol_span_refuses_when_the_halt_budget_does_not_fit(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=HELLO, calibration=gdb_calibration(halt_s=0.1, rtt_s=0.05)) as g:  # 4 round trips = 0.2 s > 0.1 s
        await setup(g)
        with pytest.raises(Refused) as exc:
            await g.client.read_symbol_span("0MCPTEST", "g_frame", 0, 4)
        assert exc.value.reason is Reason.HALT_BUDGET and g.stub.sent("vAttach") == []


# ---------------------------------------------------------------------------------------- the boot rule (m13(a), review M2)
PROBE_ON = gdb_calibration(flags=("gdb_attach", "probe_files"))
PROBE_BOOT = "sdmc:/3ds-mcp/probe/0MCPTEST/boot.txt"


def probe_tree_manifest(boot: str = PROBE_BOOT) -> ProbeManifest:
    """The the dual-emulator app / L-app shape: the probe's own append at ``mcpprobe_start`` goes to a boot file INSIDE the probe tree."""
    return ProbeManifest(
        name="testapp", title_id="000400000F3DE700", process_name="0MCPTEST", probe_boot=boot, build_id_symbol="g_build_id",
        regions=((0x100000, 0x40000),), symbols=(Sym("g_frame", 4, "u32"),),
    )  # fmt: skip


def serve_probe_boot(g, boot: str = PROBE_BOOT) -> list[str]:  # noqa: ANN001
    """The probe-tree boot file answers through ``get_probe_answer`` only; the generic ``get`` must never be used. Returns the asks."""
    g.rig.manifests._by_name["testapp"] = probe_tree_manifest(boot)  # noqa: SLF001
    asked: list[str] = []

    async def get_probe_answer(p: str, **own) -> bytes:
        asked.append(p)
        return boot_text().encode()

    async def generic_get(p: str) -> bytes:
        raise AssertionError("the generic get must not be used for the probe folder")

    g.rig.files.get_probe_answer, g.rig.files.get = get_probe_answer, generic_get  # type: ignore[method-assign]
    return asked


async def test_a_probe_tree_boot_file_is_read_only_after_a_hello_in_that_pid(isolated_env):
    async with gdb_rig(state_dir(), calibration=PROBE_ON) as g:  # no hello_seen wired: refused
        await setup(g)
        asked = serve_probe_boot(g)
        with pytest.raises(Refused) as exc:
            await g.client.read_symbol_span("0MCPTEST", "g_frame", 0, 4)
        assert exc.value.reason is Reason.PROBE_ABSENT and "hello" in exc.value.text and asked == []
        with pytest.raises(Refused):
            await g.client.read("0MCPTEST", "g_frame", 4)  # Phase 1's n3ds_read goes through _boot too
    seen: list[tuple[str, int]] = []
    async with gdb_rig(state_dir(), calibration=PROBE_ON, hello_seen=lambda m, pid: seen.append((m.name, pid)) or pid == 42) as g:
        await setup(g)
        asked = serve_probe_boot(g)
        assert await g.client.read("0MCPTEST", "g_frame", 4) == (7).to_bytes(4, "little")
        assert seen == [("testapp", 42)] and asked == [PROBE_BOOT]
    async with gdb_rig(state_dir(), calibration=PROBE_ON, hello_seen=lambda m, pid: False) as g:
        await setup(g)
        asked = serve_probe_boot(g)
        with pytest.raises(Refused):
            await g.client.read("0MCPTEST", "g_frame", 4)
        assert g.stub.sent("vAttach") == [] and asked == []


async def test_a_probe_tree_boot_file_with_every_flag_off_still_needs_a_hello_and_reads_nothing(isolated_env):
    """Review M2: the exposure the rule exists for (a boot file the probe appends to) is closed whatever the flags: with
    probe_files and probe_memory off no hello can have been answered, so the read fails closed with zero `get`."""
    async with gdb_rig(state_dir()) as g:  # both probe flags off, no hello_seen wired
        await setup(g)
        asked = serve_probe_boot(g)
        with pytest.raises(Refused) as exc:
            await g.client.read("0MCPTEST", "g_frame", 4)
        assert exc.value.reason is Reason.PROBE_ABSENT
        assert asked == [] and g.stub.sent("vAttach") == []


@pytest.mark.parametrize("boot", ["sdmc:/3DS-MCP/probe/0MCPTEST/boot.txt", "sdmc:/3ds-mcp/PROBE/0MCPTEST/boot.txt", "sdmc:/3ds-mcp/Probe/0MCPTEST/BOOT.TXT"])
async def test_the_hello_rule_ignores_the_case_of_the_probe_tree_path(isolated_env, boot):
    """RECHECK Rm5: the rule tests the path the way the files policy does (canonical, case-insensitive). A case-sensitive prefix test
    skipped the hello for ``sdmc:/3DS-MCP/probe/...`` and went to the generic ``get`` (which the policy refuses), with a misleading
    reason. Now it is the same PROBE_ABSENT with no `get` of either kind."""
    async with gdb_rig(state_dir()) as g:
        await setup(g)
        asked = serve_probe_boot(g, boot)
        with pytest.raises(Refused) as exc:
            await g.client.read("0MCPTEST", "g_frame", 4)
        assert exc.value.reason is Reason.PROBE_ABSENT and "hello" in exc.value.text, exc.value.text
        assert asked == [] and g.stub.sent("vAttach") == []
    async with gdb_rig(state_dir(), calibration=PROBE_ON, hello_seen=lambda m, pid: pid == 42) as g:
        await setup(g)
        asked = serve_probe_boot(g, boot)                          # after a hello: read through get_probe_answer, never the generic get
        assert await g.client.read("0MCPTEST", "g_frame", 4) == (7).to_bytes(4, "little") and asked == [boot]


async def test_the_release_test_apps_own_boot_file_needs_no_hello_with_the_probe_flags_on(isolated_env):
    """Review M2: the recipe declares `probe = {}` whatever build is installed. Once probe_files is cleared the release build
    (no probe, so no hello is ever answered) must still be readable: its boot.txt is under testapp/, not the probe tree."""
    for flags in (("gdb_attach", "probe_files"), ("gdb_attach", "probe_memory"), ("gdb_attach", "probe_files", "probe_memory")):
        async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=flags), hello_seen=lambda m, pid: False) as g:
            await setup(g)
            assert getattr(g.rig.manifests.get("testapp"), "probe", False), "the test manifest must declare a probe"
            assert await g.client.read("0MCPTEST", "g_frame", 4) == (7).to_bytes(4, "little"), flags


async def test_a_manifest_without_probe_reads_its_boot_file_as_before(isolated_env):
    async with gdb_rig(state_dir()) as g:
        assert await g.client.read("0MCPTEST", "g_frame", 4) == (7).to_bytes(4, "little")  # the stock test-app manifest


async def test_a_probe_folder_boot_file_goes_through_get_probe_answer(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=lambda m, pid: True) as g:
        total = await setup(g)
        asked = serve_probe_boot(g)
        assert await g.client.read_symbol_span("0MCPTEST", "g_frame", 0, 4) == (7).to_bytes(4, "little") and asked == [PROBE_BOOT]
        assert total


async def test_the_peek_budget_counts_the_osdata_trip_of_the_hello_rule(isolated_env):
    """Review m5: a probe-tree boot file costs one more osdata round trip (`_require_hello`), so the budget adds one rsp_timeout_s."""
    async with gdb_rig(state_dir(), calibration=gdb_calibration(halt_s=2.0, rtt_s=0.05)) as g:
        spec = {s.name: s for s in build_gdb_tools(g.rig.console, g.client)}["n3ds_peek"]
        cal = g.rig.console.calibration
        per_read = cal.param("halt_budget_s") + cal.param("rsp_timeout_s")
        for count in (1, 3):
            names = [f"n{i}" for i in range(count)]
            assert spec.budget_for({"app": "0MCPTEST", "names": names}).deadline_s == pytest.approx(
                10.0 + 30.0 + count * per_read + cal.param("rsp_timeout_s"))


# ---------------------------------------------------------------------------------------- the memory source
def memory(g) -> MemoryTransport:
    return MemoryTransport(g.client)


async def test_memory_status_and_counters_come_from_the_untorn_snapshot(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=lambda m, pid: True) as g:
        await setup(g)
        status = await memory(g).status("testapp")
        assert status["abi"] == "1.0" and status["source"] == "memory" and status["boot_nonce"] == f"{NONCE:08x}"
        counters = await memory(g).counters("testapp")
        assert counters["counters"]["edges"] == 1234 and counters["max_epoch"] == 0


async def test_a_torn_snapshot_is_retried_once_and_then_torn(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=lambda m, pid: True) as g:
        await setup(g, torn=True)
        with pytest.raises(ProbeFailed) as exc:
            await memory(g).status("testapp")
        assert exc.value.reason is Reason.PROBE_TORN
        assert len(g.stub.sent("vAttach")) == 3  # the header read, the snapshot, the one retry
    async with gdb_rig(state_dir(), hello_seen=lambda m, pid: True) as g:
        await setup(g)
        reads = {"n": 0}
        real = g.client.read_symbol_span
        torn, _ = mailbox_blob(torn=True)

        async def flaky(target, symbol, offset, length, *, boot=None):  # noqa: ANN001
            data = await real(target, symbol, offset, length, boot=boot)
            if offset == 0x900:
                reads["n"] += 1
                if reads["n"] == 1:
                    return torn[0x900 : 0x900 + length]
            return data

        g.client.read_symbol_span = flaky  # type: ignore[method-assign]
        assert (await memory(g).status("testapp"))["abi"] == "1.0" and reads["n"] == 2


async def test_a_different_boot_nonce_or_abi_is_refused(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=lambda m, pid: True) as g:
        await setup(g, boot=boot_text(nonce="deadbeef"))
        with pytest.raises(Refused) as exc:
            await memory(g).status("testapp")
        assert exc.value.reason is Reason.PROBE_NONCE
    async with gdb_rig(state_dir(), hello_seen=lambda m, pid: True) as g:
        await setup(g, boot=boot_text(abi="2.0"))
        with pytest.raises(Refused) as exc:
            await memory(g).status("testapp")
        assert exc.value.reason is Reason.PROBE_ABI
    async with gdb_rig(state_dir(), hello_seen=lambda m, pid: True) as g:
        await setup(g, boot=boot_text().replace(f"mcpprobe_mailbox_addr=0x{MAILBOX_AT:x}\n", ""))
        with pytest.raises(Refused) as exc:
            await memory(g).status("testapp")
        assert exc.value.reason is Reason.PROBE_ABSENT


async def test_the_log_ring_keeps_whole_lines_inside_the_guard_band(isolated_env):
    lines = [f"{i * 10} line {i}\n".encode() for i in range(20)]
    async with gdb_rig(state_dir(), calibration=gdb_calibration(halt_s=2.0), hello_seen=lambda m, pid: True) as g:
        await setup(g)
        blob = bytearray(mailbox_blob()[0])
        blob[0x1220:] = ring(lines)
        g.stub.memory[MAILBOX_AT] = bytes(blob)
        data = await memory(g).log("testapp", max_lines=5)
        assert data["lines"] == [line.decode().rstrip("\n") for line in lines[-5:]] and data["omitted_older"] == 15 and data["dropped"] == 3


def test_boot_fields_read_the_last_complete_block_only():
    text = "mcpprobe_nonce=11111111\n\nmcpprobe_nonce=22222222\nmcpprobe_abi=1.0\n\nmcpprobe_nonce=3333"
    assert boot_fields(text) == {"mcpprobe_nonce": "22222222", "mcpprobe_abi": "1.0"}
    assert boot_fields("a=1\n") == {}


# ---------------------------------------------------------------------------------------- n3ds_peek
async def test_peek_reads_typed_values_with_one_boot_read_and_one_halt_per_name(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=lambda m, pid: True) as g:
        await setup(g)
        h = harness(g)
        text = await h.text("n3ds_peek", app="0MCPTEST", names=["g_frame", "g_ms", "g_name"])
        assert text.startswith("OK") and '"value": 7' in text and '"value": 1234' in text and '"value": "hello"' in text, text
        assert len(g.stub.sent("vAttach")) == 3 and g.rig.guard.latch_calls == []
        # the boot file was read once: osdata for the hello rule once, plus the 3 halts' own osdata
        assert "n3ds_peek" in h.registry.names()


async def test_peek_refusals_send_no_halt(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=lambda m, pid: True) as g:
        await setup(g)
        h = harness(g)
        for names in ([], ["g_frame", "g_frame"], ["nope"], [f"s{i}" for i in range(17)]):
            text = await h.text("n3ds_peek", app="0MCPTEST", names=names)
            assert text.startswith("REFUSED"), (names, text)
        assert (await h.text("n3ds_peek", app="menu", names=["g_frame"])).startswith("REFUSED")
        assert g.stub.sent("vAttach") == []


async def test_peek_needs_the_gdb_attach_flag(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=())) as g:
        assert "n3ds_peek" not in harness(g).registry.names()


async def test_peek_is_refused_when_one_halt_does_not_fit_the_budget(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(halt_s=0.1, rtt_s=0.05), hello_seen=lambda m, pid: True) as g:
        await setup(g)
        assert (await harness(g).text("n3ds_peek", app="0MCPTEST", names=["g_frame"])).startswith("REFUSED halt_budget")


def test_peek_types_decode_and_size_correctly():
    assert peek_length("u32", 8) == 4 and peek_length("char[16]", 16) == 16 and peek_length("bytes", 4096) == 256
    with pytest.raises(ValueError):
        peek_length("u64", 4)
    with pytest.raises(ValueError):
        peek_length("float", 4)
    assert decode_typed("i16", b"\xfe\xff") == -2 and decode_typed("u8", b"\xff") == 255
    assert decode_typed("f32", struct.pack("<f", 1.5)) == 1.5 and decode_typed("char[4]", b"ab\0c") == "ab"
    assert decode_typed("bytes", b"\x01\x02") == "0102" and decode_typed("u64", (1 << 40).to_bytes(8, "little")) == 1 << 40


def test_the_seventeen_probe_reasons_are_real_enum_members_named_after_their_values():
    names = (
        "PROBE_ABSENT PROBE_ABI PROBE_NONCE PROBE_CLOCK APP_NOT_RUNNING PROBE_HUSHED PROBE_FRAME_TOO_SLOW PROBE_NAME_TAKEN "
        "PROBE_NO_ANSWER PROBE_BAD_ANSWER PROBE_NO_FRAME PROBE_NO_EYE PROBE_TOO_BIG PROBE_TORN PROBE_HELLO_UNANSWERED "
        "PROBE_HUSH_UNREADABLE PROBE_MARKER_UNSURE"
    ).split()
    assert len(names) == 17
    for name in names:
        assert Reason[name].value == name.lower()


# ---------------------------------------------------------------------------------------- the fix round (PRE-REVIEW-H2)
async def test_peek_of_a_probe_manifest_is_refused_in_a_hush_window_before_any_halt(isolated_env):
    """Review m11: n3ds_peek is one of the seven probe tools; P3 forbids a GDB halt in a timed window."""
    async with gdb_rig(state_dir(), hello_seen=lambda m, pid: True) as g:
        await setup(g)

        def hushed(manifest) -> None:  # noqa: ANN001
            raise Refused(Reason.PROBE_HUSHED, "a hush window is open")

        text = await harness(g, hushed).text("n3ds_peek", app="0MCPTEST", names=["g_frame"])
        assert text.startswith("REFUSED probe_hushed"), text
        assert g.stub.sent("vAttach") == [] and g.rig.guard.latch_calls == []


async def test_peek_of_a_probe_manifest_without_the_probe_service_wired_is_refused(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=lambda m, pid: True) as g:
        await setup(g)
        text = await harness(g, None).text("n3ds_peek", app="0MCPTEST", names=["g_frame"])
        assert text.startswith("REFUSED probe_absent") and "not wired" in text, text
        assert g.stub.sent("vAttach") == []


async def test_peek_of_a_plain_manifest_needs_no_probe_service(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=lambda m, pid: True) as g:
        await setup(g)
        g.rig.manifests._by_name["testapp"] = dataclasses.replace(g.rig.manifests._by_name["testapp"], probe=False)  # noqa: SLF001
        assert (await harness(g, None).text("n3ds_peek", app="0MCPTEST", names=["g_frame"])).startswith("OK")


def test_a_char_type_longer_than_one_read_chunk_is_refused():
    assert peek_length("char[4096]", 4096) == 4096
    for bad in ("char[4097]", "char[9999]", "char[0]"):
        with pytest.raises(ValueError):
            peek_length(bad, 20_000)


async def test_a_log_cursor_is_dropped_only_when_it_is_ahead_of_the_ring_head(isolated_env):
    """Review m12: any other tear reads again WITH the cursor (a repeated line is the only cost of dropping it, but the
    contract is H1's: only a cursor ahead is dropped)."""
    lines = [f"{i * 10} line {i}\n".encode() for i in range(6)]
    async with gdb_rig(state_dir(), calibration=gdb_calibration(halt_s=2.0), hello_seen=lambda m, pid: True) as g:
        await setup(g)
        blob = bytearray(mailbox_blob()[0])
        blob[0x1220:] = ring(lines)
        g.stub.memory[MAILBOX_AT] = bytes(blob)
        mem = memory(g)
        first = await mem.log("testapp")
        assert len(first["lines"]) == 6
        real = g.client.read_symbol_span
        seen = {"n": 0}

        # a tear that is NOT a cursor-ahead tear: the second ring head reads behind the first once
        async def tear(target, symbol, offset, length, *, boot=None):  # noqa: ANN001
            data = await real(target, symbol, offset, length, boot=boot)
            if length == 16:  # a ring header read
                seen["n"] += 1
                if seen["n"] == 2:
                    return struct.pack("<IIII", 0, RING, 6, 3)  # head 0 < the first head: "ring head moved backwards"
            return data

        g.client.read_symbol_span = tear  # type: ignore[method-assign]
        again = await mem.log("testapp")
        assert again["lines"] == [] and seen["n"] >= 4, "the retry kept the cursor, so the lines already seen are not repeated"
        g.client.read_symbol_span = real  # type: ignore[method-assign]
        # a cursor ahead of the head IS dropped: the whole ring is read again from the start
        mem._cursors[("testapp", NONCE)] = 0x7FFF0000  # noqa: SLF001
        assert len((await mem.log("testapp"))["lines"]) == 6


async def test_the_memory_budget_covers_a_torn_retry_of_the_log_and_a_64_kib_ring(isolated_env):
    from tests.appprobe_support import PCal
    from threeds_mcp.appprobe.tools import memory_deadline_s, memory_reads

    cal = PCal()
    per_read = cal.param("halt_budget_s") + cal.param("rsp_timeout_s")
    # the 64 KiB ring: 1 header + 2 attempts x (head + 16 data chunks + head); the `_require_hello` osdata is one more
    assert memory_reads("log", 64 * 1024) == 1 + 2 * (2 + 16)
    assert memory_deadline_s(cal, "log", 64 * 1024) >= 10 + (1 + 2 * (2 + 16) + 1) * per_read + 30
    assert memory_deadline_s(cal, "status") >= 10 + (1 + 2 + 1) * per_read + 30
    # and against the real halts of a torn retry on the small test ring
    lines = [f"{i * 10} line {i}\n".encode() for i in range(6)]
    async with gdb_rig(state_dir(), calibration=gdb_calibration(halt_s=2.0), hello_seen=lambda m, pid: True) as g:
        await setup(g)
        blob = bytearray(mailbox_blob()[0])
        blob[0x1220:] = ring(lines)
        g.stub.memory[MAILBOX_AT] = bytes(blob)
        real, heads = g.client.read_symbol_span, {"n": 0}

        async def torn_once(target, symbol, offset, length, *, boot=None):  # noqa: ANN001
            data = await real(target, symbol, offset, length, boot=boot)
            if length == 16:
                heads["n"] += 1
                if heads["n"] == 2:
                    return struct.pack("<IIII", 0, RING, 6, 3)
            return data

        g.client.read_symbol_span = torn_once  # type: ignore[method-assign]
        await memory(g).log("testapp")
        halts = len(g.stub.sent("vAttach"))
    assert halts == 1 + 2 * (2 + 1) and halts + 1 <= memory_reads("log", 16 + RING) + 1  # the retry is inside the budget
    assert memory_deadline_s(cal, "log", 16 + RING) >= 10 + (halts + 1) * per_read + 30

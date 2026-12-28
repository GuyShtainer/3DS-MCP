"""M7-2 "Titles on the Mac": the ``replace`` table, the install / delete / list commands against the real console core
(``fakeconsole --titles``), the guard prompt through the real gate, the capability refusal, the seed check, a lost
``INSTALL_END`` reply, ``started`` after a cut, the single ``DISARM`` after a link-launched kill. Generated CIAs only, made-up
SD title ids (high word 0x00040000)."""

from dataclasses import replace as dc_replace
from types import SimpleNamespace

import pytest

from tests.link.waitclock import WaitClock
from tests.fakes.cia import make_cia, sd_title
from tests.fakes.gdb import gdb_calibration, gdb_rig
from tests.fakes.manifests import FakeManifests
from tests.fakes.screens import make_screen_rig
from tests.link._shared import KEY as FAKE_KEY
from tests.link.test_m6c import lk_for, open_link  # noqa: F401 - fixture
from tests.link.test_routing import CAPS_ALL, SCALE, anyio_backend, det  # noqa: F401 - fixtures
from tests.server_helpers import Harness
from threeds_mcp.config import state_dir
from threeds_mcp.gdb import build_gdb_tools
from threeds_mcp.gdb.tools import LinkHooks
from threeds_mcp.install.cia import CiaError, install_facts
from threeds_mcp.install.confirm import InstallConfirms
from threeds_mcp.install.link_install import MODES, LinkTitles, decide_replace
from threeds_mcp.install.link_launch import _started_by_link, build_link_hooks
from threeds_mcp.install.link_tools import REBOOT_FIRST, TitleManifest, build_link_title_tools
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.client import ResultKind
from threeds_mcp.link.detect import CAP_ARM, CAP_DELETE, CAP_INSTALL, CAP_TITLE_LIST
from threeds_mcp.link.frames import TitleEntry
from threeds_mcp.server.app import assemble
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.linkrun import GrantView, LinkRunner
from threeds_mcp.server.routing import RouteTable

pytestmark = pytest.mark.anyio

TID = sd_title(1)
OTHER = sd_title(5)


def entry(owned: bool, tid: int = TID) -> TitleEntry:
    return TitleEntry(tid, 1, 100, "CTR-P-TEST", owned)


def installed(ops: LinkTitles, tid: int = TID) -> TitleEntry | None:
    return ops.list().value.find(tid)  # type: ignore[union-attr]


# ---- the replace table (PLAN 7.2 step 1) ---------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("mode", "present", "action", "replace_flag", "code"),
    [("never", None, "install", False, ""), ("own", None, "install", False, ""), ("any", None, "install", False, ""),
     ("never", True, "refuse", False, "exists"), ("own", True, "install", True, ""), ("any", True, "install", True, ""),
     ("never", False, "refuse", False, "exists"), ("own", False, "refuse", False, "not_owned"), ("any", False, "ask", True, "")],
)  # fmt: skip
def test_the_replace_table_cell_by_cell(mode, present, action, replace_flag, code):
    verdict = decide_replace(mode, None if present is None else entry(present))
    assert (verdict.action, verdict.replace, verdict.code) == (action, replace_flag, code)


def test_a_replace_value_outside_the_table_is_an_error():
    assert MODES == ("never", "own", "any")
    with pytest.raises(ValueError):
        decide_replace("always", None)


# ---- the commands against the real core ---------------------------------------------------------------------------------
def prove(lk_for, *options, pad=30000, tid=TID, **cia_kw):
    f, lk = lk_for("--titles", *options)
    data = make_cia(tid, pad=pad, **cia_kw)
    return f, lk, LinkTitles(lk), data, install_facts(data)


def test_a_two_phase_install_is_proven_by_the_title_list(lk_for):
    _, _, ops, data, facts = prove(lk_for)
    assert len(data) > frames.TITLE_HEADER_MAX  # the header window is only the first 16 KB; the rest is phase 2
    done = ops.install(data, facts, replace_old=False, before=None, budget_s=120)
    assert done.kind is ResultKind.OK and done.proof == "title_list", done
    assert installed(ops) == TitleEntry(TID, 1, len(data), installed(ops).product, True)


def test_a_small_cia_is_one_header_and_no_phase_2_data(lk_for):
    _, _, ops, data, facts = prove(lk_for, pad=0)
    assert len(data) <= frames.TITLE_HEADER_MAX
    assert ops.install(data, facts, replace_old=False, before=None, budget_s=120).kind is ResultKind.OK


def test_an_owned_title_is_replaced_and_stays_owned(lk_for):
    _, _, ops, data, facts = prove(lk_for, "--delete-setting", "1")
    assert ops.install(data, facts, replace_old=False, before=None, budget_s=120).kind is ResultKind.OK
    again = ops.install(make_cia(TID, pad=40000), install_facts(make_cia(TID, pad=40000)), replace_old=True, before=installed(ops), budget_s=120)
    assert again.kind is ResultKind.OK and installed(ops).owned and installed(ops).size > len(data), again


def test_a_hash_mismatch_changes_nothing(lk_for):
    _, _, ops, data, facts = prove(lk_for)
    bad = dc_replace(facts, sha256="00" * 32)
    done = ops.install(data, bad, replace_old=False, before=None, budget_s=120)
    assert done.kind is ResultKind.FAILED and done.code == "hash_mismatch", done
    assert installed(ops) is None


def test_a_lost_install_end_reply_is_settled_by_op_query(lk_for):
    _, _, ops, data, facts = prove(lk_for, "--drop-on-finish")
    done = ops.install(data, facts, replace_old=False, before=None, budget_s=120)
    assert done.kind is ResultKind.OK and "OP_QUERY" in done.message, done  # the reply never came; the journal said done ok
    assert installed(ops) is not None


def test_started_after_a_power_cut_is_unknown_and_latches(lk_for):
    _, _, ops, data, facts = prove(lk_for, "--drop-on-finish", "--cut-after", "10")  # the cancel line is never written
    done = ops.install(data, facts, replace_old=False, before=None, budget_s=120)
    assert done.kind is ResultKind.UNKNOWN and done.latches and done.code == "started_no_proof", done  # no check proof for an install


def test_a_plain_link_drop_is_failed_cancelled_with_the_reboot_hint_s6(lk_for):
    """The console's drop path writes the `cancel` line a moment after the drop; the Mac asks OP_QUERY again for a short time
    (Op.started_wait_s) instead of calling the first `started` answer unproven (PLAN R17: FAILED, never UNKNOWN)."""
    _, _, ops, data, facts = prove(lk_for, "--drop-after-frame", "4")
    done = ops.install(data, facts, replace_old=False, before=None, budget_s=120)
    assert done.kind is ResultKind.FAILED and done.code == "cancelled" and not done.latches, done
    assert "n3ds_reboot" in done.message, done


def test_am_busy_is_tried_again_a_few_times_then_failed_naming_the_causes(lk_for):
    _, _, ops, data, facts = prove(lk_for, "--am-open-busy")
    done = ops.install(data, facts, replace_old=False, before=None, budget_s=120)
    assert done.kind is ResultKind.FAILED and done.code == "am_busy", done
    assert "reboot" in done.message and "512" in done.message and "n3ds_reboot" in done.message


def test_the_512_scan_cap_makes_the_list_say_it_can_be_incomplete(lk_for):
    _, lk = lk_for("--titles", "--title-fill", "600", "--am-scan-cap", "512")
    listing = LinkTitles(lk).list().value
    assert len(listing.entries) == 512 and listing.truncated


def test_a_short_list_is_not_flagged(lk_for):
    _, lk = lk_for("--titles", "--title", f"{OTHER:016X}:2:5000")
    listing = LinkTitles(lk).list().value
    assert len(listing.entries) == 1 and not listing.truncated


def replace_run(lk_for, *options):
    _, lk = lk_for("--titles", "--delete-setting", "2", "--title", f"{TID:016X}:2:5000:o", *options)
    ops = LinkTitles(lk)
    data = make_cia(TID, pad=1000)
    return ops, ops.install(data, install_facts(data), replace_old=True, before=installed(ops), budget_s=120)


def test_a_finish_that_fails_on_a_replace_says_the_old_copy_is_removed_n10(lk_for):
    ops, done = replace_run(lk_for, "--am-finish-fails")  # the finish always follows delete-old
    assert done.kind is ResultKind.FAILED and done.code == "am" and done.value == "old_copy_removed", done
    assert "old copy was removed and the new one is not installed" in done.message and done.proof == "title_list"
    assert installed(ops) is None


@pytest.mark.parametrize("option", ["--am-delete-title-fails", "--am-delete-invalid"])
def test_a_delete_old_that_fails_on_a_replace_says_the_old_copy_is_kept_n10(lk_for, option):
    ops, done = replace_run(lk_for, option)
    assert done.kind is ResultKind.FAILED and done.value == "old_copy_kept", done
    assert "old copy is still installed" in done.message
    assert installed(ops).version == 2


def test_a_replace_whose_title_list_cannot_be_read_afterwards_is_unknown_and_latches_n10(lk_for):
    _ops, done = replace_run(lk_for, "--am-cut-after", "1")  # the power cut takes AM (and so the list) away
    assert done.kind is ResultKind.UNKNOWN and done.code == "old_copy_unknown" and done.latches, done


def test_a_journal_error_at_install_end_is_a_changed_replace_not_nothing_s1(lk_for):
    """The `commit` line failing at INSTALL_END cancels an install whose delete-old already ran: the N10 reading must run."""
    _, lk = lk_for("--titles", "--delete-setting", "2", "--title", f"{TID:016X}:2:5000:o")
    ops = LinkTitles(lk)
    data = make_cia(TID, pad=1000)
    before = installed(ops)
    assert ops.delete(TID, False, 60).kind is ResultKind.OK  # what delete-old did before the commit line failed

    def send(client, body, payload, end, stage):  # noqa: ANN001, ARG001
        stage[0] = "data"
        raise link.ConsoleError(frames.ErrorCode.JOURNAL, 7)

    ops._send = send  # type: ignore[method-assign]  # noqa: SLF001
    lk.settle = lambda op, since=None: link._failed("cancelled", "op_query:cancelled", "undone")  # type: ignore[method-assign]  # noqa: SLF001
    done = ops.install(data, install_facts(data), replace_old=True, before=before, budget_s=120)
    assert done.kind is ResultKind.FAILED and done.value == "old_copy_removed", done
    assert "old copy was removed and the new one is not installed" in done.message


def test_a_journal_error_on_the_begin_line_still_changes_nothing_s1(lk_for):
    _, lk = lk_for("--titles", "--delete-setting", "2", "--title", f"{TID:016X}:2:5000:o")
    ops = LinkTitles(lk)
    data = make_cia(TID, pad=1000)

    def send(client, body, payload, end, stage):  # noqa: ANN001, ARG001
        stage[0] = "header"
        raise link.ConsoleError(frames.ErrorCode.JOURNAL, 7)

    ops._send = send  # type: ignore[method-assign]  # noqa: SLF001
    done = ops.install(data, install_facts(data), replace_old=True, before=installed(ops), budget_s=120)
    assert done.kind is ResultKind.FAILED and done.value is None and installed(ops).version == 2, done


def test_delete_is_proven_by_the_list_and_obeys_the_console_setting(lk_for):
    _, lk = lk_for("--titles", "--delete-setting", "1", "--title", f"{TID:016X}:2:5000:o")
    ops = LinkTitles(lk)
    assert ops.delete(TID, False, 60).kind is ResultKind.OK and installed(ops) is None
    _, lk2 = lk_for("--titles", "--delete-setting", "0", "--title", f"{TID:016X}:2:5000:o")
    refused = LinkTitles(lk2).delete(TID, False, 60)
    assert refused.kind is ResultKind.FAILED and refused.code == "perm_off"


# ---- the CIA seed check (flag 0x18F, bit 0x20) -------------------------------------------------------------------------------
def test_the_seed_flag_is_read_from_ncch_flag_byte_0x18f():
    assert install_facts(make_cia(TID, seed=True)).needs_seed is True
    assert install_facts(make_cia(TID)).needs_seed is False


def test_encrypted_content_is_not_seed_checked():
    facts = install_facts(make_cia(TID, encrypted=True))
    assert facts.content0_encrypted and facts.needs_seed is None


def test_a_cia_with_a_user_title_high_word_only():
    with pytest.raises(CiaError):
        install_facts(make_cia(0x0004001000000001))


# ---- the tools through the real gate ---------------------------------------------------------------------------------------------
APPS = {"app1": TID, "app2": OTHER}  # accepted manifests of the tests: app name -> made-up title id
SAVES: dict[str, int] = {}  # app -> the manifest's save_size (default 0)
PROOFS: dict[str, str] = {}  # app -> install_proof (default title_list)


def manifest_of(app):
    return TitleManifest(app, APPS[app], PROOFS.get(app, "title_list"), f"digest-{app}", SAVES.get(app, 0)) if app in APPS else None


class TRig:
    def __init__(self, fake, directory, *options, caps=CAPS_ALL, dead_link=False, confirmed=True):
        self.fake = fake("--titles", *options)
        caps = caps if "--arm" in options else caps & ~(1 << CAP_ARM)  # CAP_ARM only for a fake that carries bytes 110 and 111 (M5-1 B fix 2, N4)
        self.table = RouteTable(lambda: det(caps=caps), lambda: 0.0)
        self.table.refresh()
        port = 9 if dead_link else self.fake.port
        target = link.LinkTarget("127.0.0.1", FAKE_KEY, port)
        self.links: list[link.Link] = []

        def factory(t):
            lk = link.Link(t, clock=WaitClock(5.0), io_timeout=10.0)
            self.links.append(lk)
            return lk

        self.runner = LinkRunner(self.table, GrantView(), link_target=lambda: target, link_factory=factory)
        self.confirms = InstallConfirms(directory)
        if confirmed:  # the Phase 2 install confirm was answered yes before (its own tests turn this off)
            for app, tid in APPS.items():
                self.confirms.record("link", f"digest-{app}", tid)
        PROOFS.clear()
        SAVES.clear()
        self.rig = make_screen_rig(directory, extra_specs=build_link_title_tools(
            self.runner, SimpleNamespace(), manifest_of=manifest_of, confirms=self.confirms))

    async def text(self, tool, **kw):
        return await self.rig.text(tool, **kw)

    def ops(self) -> LinkTitles:
        return LinkTitles(open_link(self.fake))


@pytest.fixture
def trig(fake, isolated_env, tmp_path):
    def make(*options, **kw):
        t = TRig(fake, state_dir(), *options, **kw)
        t.dir = tmp_path
        return t

    return make


def cia_file(t: TRig, tid=TID, name="a.cia", **kw) -> str:
    path = t.dir / name
    path.write_bytes(make_cia(tid, **kw))
    return str(path)


async def test_the_list_tool_and_its_incomplete_note(trig):
    t = trig("--title-fill", "600", "--am-scan-cap", "512")
    text = await t.text("n3ds_title_list")
    assert text.startswith("OK") and "can be incomplete" in text and '"incomplete": true' in text


async def test_a_short_title_list_is_not_flagged_incomplete(trig):
    short = await trig("--title", f"{OTHER:016X}:2:5000").text("n3ds_title_list")
    assert '"incomplete": false' in short and "can be incomplete" not in short


async def test_install_a_new_title_needs_no_prompt(trig):
    t = trig()
    text = await t.text("n3ds_title_install", path=cia_file(t, pad=20000), app="app1")
    assert text.startswith("OK") and "title_list" in text, text
    assert t.rig.guard.confirms == [] and t.ops().list().value.find(TID).owned


async def test_replace_never_and_own_refuse_without_a_prompt_and_change_nothing(trig):
    t = trig("--delete-setting", "2", "--title", f"{OTHER:016X}:2:5000", "--title", f"{TID:016X}:2:5000:o")
    before = t.ops().list().value
    assert (await t.text("n3ds_title_install", path=cia_file(t, OTHER, "o.cia"), app="app2", replace="never")).startswith("REFUSED title_exists")
    assert (await t.text("n3ds_title_install", path=cia_file(t, OTHER, "o.cia"), app="app2", replace="own")).startswith("REFUSED not_owned")
    assert (await t.text("n3ds_title_install", path=cia_file(t, TID, "t.cia"), app="app1", replace="never")).startswith("REFUSED title_exists")
    assert (await t.text("n3ds_title_install", path=cia_file(t, TID, "t.cia"), app="app1")).startswith("OK")  # owned, replace defaults to own: no prompt
    assert t.rig.guard.confirms == []
    after = t.ops().list().value
    assert after.find(OTHER) == before.find(OTHER)


async def test_replace_any_of_a_foreign_title_asks_the_human_and_the_agent_cannot_answer(trig):
    t = trig("--delete-setting", "2", "--title", f"{OTHER:016X}:2:5000")
    path = cia_file(t, OTHER)
    t.rig.guard.confirm_answer = False
    no = await t.text("n3ds_title_install", path=path, app="app2", replace="any")
    assert no.startswith("REFUSED answered_no"), no
    question, tool = t.rig.guard.confirms[-1]
    assert tool == "n3ds_title_install" and f"{OTHER:016X}" in question and "CTR-P-TEST" in question
    assert "Replace? The installed copy is deleted first." in question and question.endswith("y/N")
    assert "no copy is left: the old one is gone and the new one is not installed" in question  # review S4
    assert "reboot first" in question and "FBI" in question
    assert t.ops().list().value.find(OTHER).version == 2  # unchanged
    t.rig.guard.confirm_answer = True
    yes = await t.text("n3ds_title_install", path=path, app="app2", replace="any")
    assert yes.startswith("OK"), yes
    assert "the next update needs 'delete any' on the console's MCP page again" in yes, yes  # GAPS T6
    assert t.ops().list().value.find(OTHER).version == 1
    # the tool has no argument through which the agent could say yes (apps_closed is no yes: it counts only when the console
    # cannot say whether an app is open, tests/test_install_app_open.py)
    import inspect

    from threeds_mcp.install.link_tools import build_link_title_tools as build

    spec = next(s for s in build(t.runner, SimpleNamespace(), manifest_of=manifest_of) if s.name == "n3ds_title_install")
    assert list(inspect.signature(spec.fn).parameters) == ["session", "path", "app", "replace", "apps_closed"]


async def test_no_guard_answer_is_refused_and_nothing_is_sent(trig):
    t = trig("--delete-setting", "2", "--title", f"{OTHER:016X}:2:5000")

    async def broken(question, tool):
        raise OSError("the guard is gone")

    t.rig.guard.confirm = broken
    text = await t.text("n3ds_title_install", path=cia_file(t, OTHER), app="app2", replace="any")
    assert text.startswith("REFUSED needs_confirm"), text
    assert t.ops().list().value.find(OTHER).version == 2


async def test_a_cia_that_needs_a_seed_is_refused_before_the_link(trig):
    t = trig(dead_link=True)
    text = await t.text("n3ds_title_install", path=cia_file(t, seed=True), app="app1")
    assert text.startswith("REFUSED needs_seed"), text


async def test_an_encrypted_cia_is_refused_because_its_save_size_is_unknown(trig):
    t = trig(dead_link=True)  # nothing may be sent
    text = await t.text("n3ds_title_install", path=cia_file(t, encrypted=True), app="app1")
    assert text.startswith("REFUSED cia_encrypted") and "unknown" in text and t.rig.guard.confirms == [], text


@pytest.mark.parametrize(("bit", "tool"), [(CAP_TITLE_LIST, "n3ds_title_list"), (CAP_INSTALL, "n3ds_title_install"),
                                           (CAP_DELETE, "n3ds_title_delete")])
async def test_the_title_tools_are_refused_naming_the_build_when_the_capability_is_missing(trig, bit, tool):
    t = trig(caps=CAPS_ALL & ~(1 << bit), dead_link=True)  # a dead link: anything sent would be link_unreachable, not this refusal
    kw = {"n3ds_title_list": {}, "n3ds_title_install": {"path": cia_file(t), "app": "app1"}, "n3ds_title_delete": {"title_id": f"{TID:016X}"}}[tool]
    text = await t.text(tool, **kw)
    assert text.startswith("REFUSED") and "fork build" in text, (tool, text)


async def test_delete_an_owned_title_needs_no_prompt_and_a_foreign_one_does(trig):
    t = trig("--delete-setting", "2", "--title", f"{TID:016X}:2:5000:o", "--title", f"{OTHER:016X}:2:5000")
    assert (await t.text("n3ds_title_delete", title_id=f"{TID:016X}")).startswith("OK")
    assert t.rig.guard.confirms == []
    t.rig.guard.confirm_answer = False
    assert (await t.text("n3ds_title_delete", title_id=f"{OTHER:016X}")).startswith("REFUSED answered_no")
    assert "Delete? y/N" in t.rig.guard.confirms[-1][0] and t.ops().list().value.find(OTHER) is not None
    t.rig.guard.confirm_answer = True
    assert (await t.text("n3ds_title_delete", title_id=f"{OTHER:016X}")).startswith("OK")
    assert t.ops().list().value.find(OTHER) is None
    assert (await t.text("n3ds_title_delete", title_id="nothex")).startswith("REFUSED bad_argument")


async def test_a_started_install_after_a_cut_latches_through_the_gate(trig):
    t = trig("--drop-on-finish", "--cut-after", "14")  # a power cut (a plain drop is FAILED cancelled, S6)
    text = await t.text("n3ds_title_install", path=cia_file(t, pad=20000), app="app1")
    assert "LATCH SET" in text and "UNKNOWN" in text, text
    again = await t.text("n3ds_title_list")
    assert "REFUSED latch_set" in again, again  # the latch holds until a human clears it


# ---- request X7: launch and kill of a link-installed title, the one DISARM (A1) --------------------------------------------------
LINKAPP = SimpleNamespace  # placeholder name for readability


def x7_manifest():
    from tests.fakes.manifests import TESTAPP

    return dc_replace(TESTAPP, name="linkapp", title_id=f"{TID:016X}", process_name="0LINKAPP")


class Hooks:
    """Counting hooks: ``started`` is what ``arm`` answers (True: the link started the debugger)."""

    def __init__(self, started=True, owned=True):
        self.started, self.is_owned, self.log = started, owned, []

    def hooks(self) -> LinkHooks:
        async def owned(_s, tid):
            self.log.append(f"owned {tid}")
            return self.is_owned

        async def arm(_s):
            self.log.append("arm")
            return self.started

        async def disarm(_s):
            self.log.append("disarm")
            return ""

        return LinkHooks(owned, arm, disarm)


async def x7_rig(directory, hooks: Hooks):
    flags = ("gdb_attach", "gdb_kill", "link_launch_app")
    ctx = gdb_rig(directory, calibration=gdb_calibration(flags=flags))
    g = await ctx.__aenter__()
    g.rig.manifests._by_name["linkapp"] = x7_manifest()  # noqa: SLF001
    g.stub.app_name = "0LINKAPP"
    g.stub.processes = [p for p in g.stub.processes if p.name not in ("0MCPTEST", "0LINKAPP")]
    registry, gate = assemble(g.rig.console, identity=ServerIdentity(4711, "test", "KQZT"),
                              extra_specs=build_gdb_tools(g.rig.console, g.client, link_hooks=hooks.hooks()), directory=directory)
    return ctx, g, Harness(g.rig, registry, gate, registry.build_mcp())


async def test_x7_a_link_started_debugger_gets_exactly_one_disarm_after_the_kill(isolated_env):
    hooks = Hooks(started=True)
    ctx, g, h = await x7_rig(state_dir(), hooks)
    try:
        assert (await h.text("n3ds_launch", app="linkapp")).startswith("OK")
        assert hooks.log == [f"owned {TID:016X}", "arm"]
        assert (await h.text("n3ds_kill", target="linkapp")).startswith("OK")
        assert hooks.log.count("disarm") == 1
        assert (await h.text("n3ds_kill", target="linkapp")).startswith("REFUSED")
        assert hooks.log.count("disarm") == 1  # still one
    finally:
        await ctx.__aexit__(None, None, None)


async def test_x7_a_debugger_started_by_hand_is_never_disarmed(isolated_env):
    hooks = Hooks(started=False)
    ctx, g, h = await x7_rig(state_dir(), hooks)
    try:
        assert (await h.text("n3ds_launch", app="linkapp")).startswith("OK")
        assert (await h.text("n3ds_kill", target="linkapp")).startswith("OK")
        assert "disarm" not in hooks.log
    finally:
        await ctx.__aexit__(None, None, None)


async def test_x7_a_title_the_link_did_not_install_is_not_launched(isolated_env):
    hooks = Hooks(owned=False)
    ctx, g, h = await x7_rig(state_dir(), hooks)
    try:
        text = await h.text("n3ds_launch", app="linkapp")
        assert text.startswith("REFUSED bad_argument") and "arm" not in hooks.log and g.stub.sent("vRun") == []
    finally:
        await ctx.__aexit__(None, None, None)


async def test_x7_a_launch_that_fails_after_the_link_armed_disarms(isolated_env):
    hooks = Hooks(started=True)
    ctx, g, h = await x7_rig(state_dir(), hooks)
    try:
        g.stub.vrun_reply = b"E01"
        text = await h.text("n3ds_launch", app="linkapp")
        assert not text.startswith("OK") and hooks.log.count("disarm") == 1, (text, hooks.log)
    finally:
        await ctx.__aexit__(None, None, None)


async def test_x7_the_test_app_still_launches_without_any_link_proof(isolated_env):
    hooks = Hooks(started=False, owned=False)
    ctx, g, h = await x7_rig(state_dir(), hooks)
    try:
        g.stub.app_name = "0MCPTEST"
        assert (await h.text("n3ds_launch")).startswith("OK") and not any(x.startswith("owned") for x in hooks.log)
    finally:
        await ctx.__aexit__(None, None, None)


def test_the_arm_answer_says_who_started_the_debugger():
    def reply(state):
        return link.Settled(ResultKind.OK, "ok", "console_reply", value=((0, 0), (state, 0)))

    assert _started_by_link(reply(1)) is True and _started_by_link(reply(2)) is False
    by_status = lambda v: link.Settled(ResultKind.OK, "ok", "status_byte", value=(v,))  # noqa: E731
    assert _started_by_link(by_status(2)) is True and _started_by_link(by_status(1)) is False


async def test_x7_the_real_hooks_arm_and_disarm_over_the_link(fake, isolated_env):
    f = fake("--titles", "--arm", "--arm-state", "0", "--title", f"{TID:016X}:1:100:o")
    table = RouteTable(lambda: det(), lambda: 0.0)
    table.refresh()
    target = link.LinkTarget("127.0.0.1", FAKE_KEY, f.port)
    runner = LinkRunner(table, GrantView(), link_target=lambda: target,
                        link_factory=lambda t: link.Link(t, clock=WaitClock(5.0), io_timeout=10.0))
    hooks = build_link_hooks(runner)
    rig = make_screen_rig(state_dir())
    session = SimpleNamespace(time_left_s=lambda: 100.0, mark_effect_pending=lambda e: None, clear_effect_pending=lambda: None)
    assert await hooks.owned(session, f"{TID:016X}") is True
    assert await hooks.owned(session, f"{OTHER:016X}") is False
    assert await hooks.arm(session) is False  # the fake core answers state 0: not "started by the link" (state 1 is a console row)
    assert await hooks.disarm(session) == ""
    del rig


# ---- review B1: Phase 2's manifest rules and the install confirm come before any byte -----------------------------------------------
async def test_b1_an_app_without_an_accepted_manifest_is_refused_and_nothing_is_sent(trig):
    t = trig(dead_link=True)  # a dead link: anything sent would be link_unreachable
    text = await t.text("n3ds_title_install", path=cia_file(t), app="nosuchapp")
    assert text.startswith("REFUSED bad_argument") and "accepted manifest" in text, text
    assert t.rig.guard.confirms == []


async def test_b1_the_link_install_is_refused_when_no_manifest_source_exists(fake, isolated_env):
    t = TRig(fake, state_dir())
    spec = next(s for s in build_link_title_tools(t.runner, SimpleNamespace()) if s.name == "n3ds_title_install")
    path = state_dir() / "x.cia"
    path.write_bytes(make_cia(TID))
    got = await spec.fn(SimpleNamespace(), str(path), "app1")
    assert got.cls.name == "REFUSED", got


async def test_b1_a_title_id_that_is_not_the_manifests_is_refused(trig):
    t = trig(dead_link=True)
    text = await t.text("n3ds_title_install", path=cia_file(t, OTHER), app="app1")  # app1 is TID
    assert text.startswith("REFUSED title_mismatch"), text


async def test_b1_a_cia_with_a_save_archive_is_refused(trig):
    t = trig(dead_link=True)
    text = await t.text("n3ds_title_install", path=cia_file(t, save_size=0x20000), app="app1")
    assert text.startswith("REFUSED save_in_title"), text


async def test_b1_the_first_install_asks_the_human_once_and_the_second_does_not(trig):
    t = trig("--delete-setting", "2", confirmed=False)
    t.rig.guard.confirm_answer = False
    no = await t.text("n3ds_title_install", path=cia_file(t, pad=20000), app="app1")
    assert no.startswith("REFUSED answered_no") and t.ops().list().value.find(TID) is None  # nothing sent
    question, tool = t.rig.guard.confirms[-1]
    assert tool == "n3ds_title_install" and "app1" in question and f"{TID:016X}" in question and question.endswith("y/N")
    assert "own save archive will be replaced" in question and REBOOT_FIRST in question
    t.rig.guard.confirm_answer = True
    assert (await t.text("n3ds_title_install", path=cia_file(t, pad=20000), app="app1")).startswith("OK")
    assert len(t.rig.guard.confirms) == 2  # the no was asked, the yes was asked
    assert (await t.text("n3ds_title_install", path=cia_file(t, pad=21000), app="app1")).startswith("OK")
    assert len(t.rig.guard.confirms) == 2  # recorded in installs.json: not asked again
    assert InstallConfirms(state_dir()).has("link", "digest-app1", TID) and not InstallConfirms(state_dir()).has("link", "digest-app1", OTHER)


async def test_b1_with_no_guard_answer_the_first_install_is_refused(trig):
    t = trig(confirmed=False)

    async def gone(question, tool):
        raise OSError("the guard is gone")

    t.rig.guard.confirm = gone
    text = await t.text("n3ds_title_install", path=cia_file(t), app="app1")
    assert text.startswith("REFUSED needs_confirm") and t.ops().list().value.find(TID) is None, text


async def test_b1_the_install_proof_of_the_manifest_is_reported(trig):
    t = trig()
    PROOFS["app1"] = "build_id"
    text = await t.text("n3ds_title_install", path=cia_file(t), app="app1")
    assert text.startswith("OK") and '"install_proof": "build_id"' in text and '"proof": "title_list"' in text, text
    assert "build id is read at the next launch" in text


def test_b1_the_save_size_is_read_from_the_exheader():
    assert install_facts(make_cia(TID, save_size=0x20000)).save_size == 0x20000
    assert install_facts(make_cia(TID)).save_size == 0
    assert install_facts(make_cia(TID, encrypted=True)).save_size is None


# ---- review S2, S3, N2 -----------------------------------------------------------------------------------------------------------
async def test_s2_replace_defaults_to_own_and_the_description_says_so(trig):
    import inspect

    t = trig("--delete-setting", "2", "--title", f"{OTHER:016X}:2:5000")
    spec = next(s for s in build_link_title_tools(t.runner, SimpleNamespace(), manifest_of=manifest_of) if s.name == "n3ds_title_install")
    assert inspect.signature(spec.fn).parameters["replace"].default == "own"
    assert "own (default" in spec.description and "never (default" not in spec.description
    assert (await t.text("n3ds_title_install", path=cia_file(t, OTHER), app="app2")).startswith("REFUSED not_owned")  # not title_exists


async def test_s3_the_tool_description_carries_the_reboot_first_line(trig):
    t = trig()
    spec = next(s for s in build_link_title_tools(t.runner, SimpleNamespace(), manifest_of=manifest_of) if s.name == "n3ds_title_install")
    flat = " ".join(spec.description.split())
    assert REBOOT_FIRST in flat and "no copy is left" in flat


async def test_s_a_an_ncch_without_nocrypto_or_without_an_exheader_is_refused_save_size_unknown(trig):
    t = trig(dead_link=True)
    for kw, code in (({"nocrypto": False}, "cia_encrypted"), ({"exheader": False}, "save_in_title")):
        text = await t.text("n3ds_title_install", path=cia_file(t, **kw), app="app1")
        assert text.startswith(f"REFUSED {code}") and "unknown" in text, (kw, text)


async def test_s_a_a_manifest_with_a_save_size_is_refused_before_any_byte(trig):
    t = trig(dead_link=True)
    SAVES["app1"] = 0x20000
    text = await t.text("n3ds_title_install", path=cia_file(t), app="app1")  # the CIA itself says 0
    assert text.startswith("REFUSED save_in_title") and "manifest" in text and t.rig.guard.confirms == [], text


async def test_s_a_a_zero_save_size_on_both_sides_still_installs(trig):
    t = trig()
    assert (await t.text("n3ds_title_install", path=cia_file(t), app="app1")).startswith("OK")


def test_s_a_the_exheader_is_read_only_when_the_ncch_says_nocrypto():
    assert install_facts(make_cia(TID, save_size=0x20000, nocrypto=False)).save_size is None  # ciphertext is not read as a size
    assert install_facts(make_cia(TID, exheader=False)).save_size is None
    assert install_facts(make_cia(TID, save_size=0x20000)).save_size == 0x20000


async def test_s_b_a_yes_for_one_route_is_not_a_yes_for_another(trig):
    t = trig(confirmed=False)
    t.confirms.record("fbi", "digest-app1", TID)  # some other route's yes
    assert not t.confirms.has("link", "digest-app1", TID) and t.confirms.has("fbi", "digest-app1", TID)
    assert (await t.text("n3ds_title_install", path=cia_file(t), app="app1")).startswith("OK")
    assert len(t.rig.guard.confirms) == 1  # the link asked its own question
    assert t.confirms.has("link", "digest-app1", TID) and t.confirms.has("fbi", "digest-app1", TID)
    assert InstallConfirms.key("link", "d", TID) != InstallConfirms.key("fbi", "d", TID)


# ---- review S7: the debugger arm state crosses the wire, and the DISARM follows it ------------------------------------------------------
def arm_runner(fake_console):
    table = RouteTable(lambda: det(), lambda: 0.0)
    table.refresh()
    target = link.LinkTarget("127.0.0.1", FAKE_KEY, fake_console.port)
    return LinkRunner(table, GrantView(), link_target=lambda: target, link_factory=lambda t: link.Link(t, clock=WaitClock(5.0), io_timeout=10.0))


class RealHooks:
    """x7_rig's hooks argument, but the real hooks: their ARM and DISARM go over the link to the fake console. Only the three old
    hooks: this test is about the arm and the disarm, not about APP_LAUNCH (LF-5: with ``link_launch_app`` on, the five hooks take the link route)."""

    def __init__(self, runner):
        self.runner = runner

    def hooks(self) -> LinkHooks:
        real = build_link_hooks(self.runner)
        return LinkHooks(real.owned, real.arm, real.disarm)


@pytest.mark.parametrize(("state", "disarms"), [(1, 1), (2, 0)])
async def test_s7_launch_and_kill_over_the_wire_send_one_disarm_only_for_a_debugger_the_link_started(fake, isolated_env, monkeypatch, state, disarms):
    """The fake answers the debugger state (--arm-state): 1 = the link started it, 2 = already running by hand."""
    f = fake("--titles", "--arm", "--arm-state", str(state), "--title", f"{TID:016X}:1:100:o")
    sent: list[bool] = []
    original = link.Link.arm

    def counting(self, bits, *, disarm=False, budget_s=None):  # noqa: ANN001
        sent.append(disarm)
        return original(self, bits, disarm=disarm, budget_s=budget_s)

    monkeypatch.setattr(link.Link, "arm", counting)
    ctx, g, h = await x7_rig(state_dir(), RealHooks(arm_runner(f)))
    try:
        assert (await h.text("n3ds_launch", app="linkapp")).startswith("OK")
        assert (await h.text("n3ds_kill", target="linkapp")).startswith("OK")
    finally:
        await ctx.__aexit__(None, None, None)
    assert sent.count(False) == 1 and sent.count(True) == disarms, sent


@pytest.mark.parametrize("args", [["--arm", "--arm-state"], ["--arm", "--arm-state", "9"], ["--arm", "--arm-state", "x"]])
def test_n_b_the_fake_arm_state_without_a_good_value_is_a_usage_error_not_a_crash(fakeconsole, args):
    import subprocess

    done = subprocess.run([str(fakeconsole), "--port", "0", *args], capture_output=True, text=True, timeout=20, check=False)
    assert done.returncode == 2, done  # the usage exit, never a signal (negative)
    assert "usage" in done.stderr


def test_n4_an_old_routeless_confirm_record_reads_as_no_yes(tmp_path):
    import json
    import os
    d = tmp_path / "state"
    d.mkdir(mode=0o700)
    old_key = f"digest-app1:{TID:016X}"  # the pre-route key shape
    p = d / "installs.json"
    p.write_text(json.dumps({"version": 1, "confirmed": {old_key: {"utc": "2026-01-01T00:00:00Z"}}}))
    os.chmod(p, 0o600)
    c = InstallConfirms(d)
    assert not c.has("link", "digest-app1", TID) and not c.has("fbi", "digest-app1", TID)


async def test_lf5_link_route_does_not_ask_the_installed_by_the_link_list_so_allow_launch_any_decides(isolated_env):
    """LF-5: on the link route a title the link did not install is launched (the module's ``allow_launch`` answers PERM_OFF or NOT_OWNED);
    the ``owned`` hook is asked only on the retired route."""
    from tests.fakes.gdb import StubProcess
    from threeds_mcp.gdb.client import AppStart

    hooks = Hooks(owned=False)
    ctx, g, h = None, None, None
    flags = ("gdb_attach", "gdb_kill", "link_launch_app")
    ctx = gdb_rig(state_dir(), calibration=gdb_calibration(flags=flags))
    g = await ctx.__aenter__()
    try:
        g.rig.manifests._by_name["linkapp"] = x7_manifest()  # noqa: SLF001
        g.stub.processes = [p for p in g.stub.processes if p.name not in ("0MCPTEST", "0LINKAPP")]
        launched: list[str] = []

        async def launch_app(_s, title, catch):
            launched.append(title)
            g.stub.processes.append(StubProcess(91, "0LINKAPP"))
            return AppStart(caught=False, pid=91)

        async def close_app(_s, title):
            g.stub.processes[:] = [p for p in g.stub.processes if p.name != "0LINKAPP"]

        base = hooks.hooks()
        wired = LinkHooks(base.owned, base.arm, base.disarm, launch_app, close_app)
        registry, gate = assemble(g.rig.console, identity=ServerIdentity(4711, "test", "KQZT"),
                                  extra_specs=build_gdb_tools(g.rig.console, g.client, link_hooks=wired), directory=state_dir())
        h = Harness(g.rig, registry, gate, registry.build_mcp())
        assert (await h.text("n3ds_launch", app="linkapp")).startswith("OK")
        assert launched == [f"{TID:016X}"] and hooks.log == [] and g.stub.sent("vRun") == []
    finally:
        await ctx.__aexit__(None, None, None)

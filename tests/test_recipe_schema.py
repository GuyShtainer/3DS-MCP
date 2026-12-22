"""The recipe schema (PLAN 4.1-4.11 step 1): keys, unknown keys, ``format``, the stem, ids, inputs as whole values,
timed windows, the catch rules, the held-step order, ``since`` and the limits. Re-coded from the RF salvage with the
spans, FBI/NSA routes and ``tool_app`` cut."""

from __future__ import annotations

import hashlib

import pytest

from tests.recipe_rf_support import EDGES, LOGS, MINI, SMOKE, TESTAPP_TITLE_ID
from threeds_mcp.recipes.schema import (
    MAX_FINALLY,
    MAX_INPUTS,
    MAX_RECIPE_BYTES,
    MAX_STEPS,
    InputRef,
    RecipeError,
    parse_recipe,
)

HEADER = MINI.split("[[step]]")[0]
CLOSE_FINALLY = '[[finally]]\ndo = "close"\n'
CATCH_FINALLY = '[[finally]]\ndo = "catch_end"\n'


def parse(text: str, name: str = "mini", **kw: object):
    return parse_recipe(name, text.encode(), **kw)  # type: ignore[arg-type]


def refused(text: str, match: str, name: str = "mini", code: str = "invalid", **kw: object) -> RecipeError:
    with pytest.raises(RecipeError, match=match) as info:
        parse(text, name, **kw)
    assert info.value.code == code
    return info.value


def with_steps(*steps: str, header: str = HEADER, final: str = "") -> str:
    return header + "".join(f"[[step]]\n{s.strip()}\n" for s in steps) + final


# ---------------------------------------------------------------- the good paths
def test_the_smoke_example_parses_whole():
    recipe = parse(SMOKE, "smoke")
    assert (recipe.format, recipe.name, recipe.revision, recipe.app) == (1, "smoke", 1, "testapp")
    assert recipe.title_id == TESTAPP_TITLE_ID and recipe.catch is False
    assert recipe.max_run_s == 3600.0 and recipe.manifest_digest is None
    assert [s.do for s in recipe.steps][:4] == ["launch", "clock", "screenshot", "close"]
    assert [s.do for s in recipe.final] == ["close", "pull"]
    assert recipe.build.expect == "input" and recipe.build.input == "build_id" and recipe.build.require_proven
    install = next(s for s in recipe.steps if s.do == "install")
    assert install.params["path"] == InputRef("cia") and "route" not in install.params
    assert recipe.keyed_from == recipe.steps.index(install)


def test_step_index_and_default_ids_count_main_then_finally():
    recipe = parse(SMOKE, "smoke")
    assert [s.index for s in recipe.all_steps] == list(range(len(recipe.all_steps)))
    assert recipe.steps[0].id == "s0" and recipe.final[0].id == f"f{len(recipe.steps)}"


def test_the_sha256_is_of_the_exact_bytes():
    assert parse(MINI).sha256 == hashlib.sha256(MINI.encode()).hexdigest()


def test_header_optionals_and_normalising():
    text = MINI.replace("revision = 1", 'revision = 7\ntitle = "A title"\nmax_run_s = 900\ncatch = true\nmanifest_digest = "' + "AB" * 32 + '"')
    text = text.replace(TESTAPP_TITLE_ID, TESTAPP_TITLE_ID.lower())
    recipe = parse(text.replace('[[step]]\ndo = "launch"', '[[step]]\ndo = "launch"\ncatch = false', 1) + CATCH_FINALLY)
    assert (recipe.revision, recipe.title, recipe.max_run_s, recipe.catch) == (7, "A title", 900.0, True)
    assert recipe.manifest_digest == "ab" * 32 and recipe.title_id == TESTAPP_TITLE_ID


# ---------------------------------------------------------------- header refusals
@pytest.mark.parametrize("old,new,match", [
    ("format = 1", "format = 2", "format 2"),
    ('name = "mini"', 'name = "other"', "file name"),
    ("revision = 1", "revision = 0", "revision"),
    ("revision = 1", 'revision = "1"', "must be int"),
    ("revision = 1", "revision = 1\nmax_run_s = 299", "max_run_s"),
    ("revision = 1", "revision = 1\nmax_run_s = 10801", "max_run_s"),
    ("revision = 1", "revision = 1\ncatch = 1", "must be bool"),
    ("revision = 1", "revision = 1\nsurprise = 1", "unknown key 'surprise'"),
    (TESTAPP_TITLE_ID, "123", "16 hex"),
    ("revision = 1", "revision = 1\nconsole = \"a\"", "console"),
    ("revision = 1", "revision = 1\ndiff = \"x\"", "n3ds_run_diff"),
])
def test_header_refusals(old, new, match):
    refused(MINI.replace(old, new, 1), match)


def test_an_unknown_needs_name_is_hidden_not_invalid():
    refused(MINI.replace("revision = 1", 'revision = 1\nneeds = ["a"]', 1), "does not have", code="hidden")


def test_needs_must_be_a_list_of_names():
    refused(MINI.replace("revision = 1", "revision = 1\nneeds = 1", 1), "needs")


def test_a_repeat_table_without_needs_is_invalid():
    refused(MINI + "\n[[repeat]]\ntimes = 2\nevery_s = 30\n[[repeat.step]]\ndo = \"preflight\"\n", "declares needs")


def test_the_file_is_utf8_toml_ascii_and_bounded():
    with pytest.raises(RecipeError, match="not UTF-8"):
        parse_recipe("mini", b"\xff\xfe")
    refused("format = ", "not valid TOML")
    refused(MINI.replace("revision = 1", 'revision = 1\ntitle = "café"'), "printable ASCII")
    refused(MINI + "#" * MAX_RECIPE_BYTES, "larger")


def test_the_step_and_finally_limits():
    many = "".join('[[step]]\ndo = "sleep"\nseconds = 1\n' for _ in range(MAX_STEPS))
    assert len(parse(HEADER + many).steps) == MAX_STEPS
    refused(HEADER + many + '[[step]]\ndo = "sleep"\nseconds = 1\n', "1 to 64")
    fin = "".join('[[finally]]\ndo = "sleep"\nseconds = 1\n' for _ in range(MAX_FINALLY))
    assert len(parse(MINI + fin).final) == MAX_FINALLY
    refused(MINI + fin + '[[finally]]\ndo = "sleep"\nseconds = 1\n', "0 to 16")
    refused(HEADER, "missing required array")


def test_inputs_are_declared_typed_and_bounded():
    inputs = "".join(f"[inputs.i{n}]\nkind = \"text\"\n" for n in range(MAX_INPUTS + 1))
    refused(MINI.replace("[build]", inputs + "[build]"), "more than 16")
    refused(MINI.replace("[build]", '[inputs.a]\nkind = "wat"\n[build]'), "kind must be one of")
    refused(with_steps('do = "install"\npath = { input = "nope" }'), "not declared")
    refused(with_steps('do = "install"\npath = "/x.cia"'), "must be an input")


# ---------------------------------------------------------------- step kinds
def test_do_is_a_closed_allowlist_and_replay_says_script():
    refused(with_steps('do = "rm"'), "no such step type")
    refused(with_steps('do = "replay"'), "use script")
    refused(with_steps('do = "return_to"'), "use home")
    refused(with_steps('do = "cheats"'), "reserved")


@pytest.mark.parametrize("do", ["go_online", "multiplayer", "Matchmaking", "trade_up", "leaderboard", "netplay", "friend_list"])
def test_no_step_goes_online(do):
    refused(with_steps(f'do = "{do}"'), "no step goes online")


@pytest.mark.parametrize("step,match", [
    ('do = "install"\npath = { input = "cia" }\nroute = "fbi"', "one install route"),
    ('do = "close"\ntool_app = "fbi"', "no tool_app"),
    ('do = "save_copy"\nvia = "kit"', "kit_save"),
    ('do = "audio"\ninput = "room"', "K14"),
    ('do = "press"\nbuttons = ["A"]\non_fail = "continue"', "observation"),
    ('do = "press"\nbuttons = ["A"]\nskip_if_hidden = true', "camera only"),
    ('do = "press"\nbuttons = ["A"]\nsurprise = 1', "unknown key"),
    ('do = "press"', "missing required key 'buttons'"),
    ('do = "break"\nat = "0x1000"', "not an address"),
])
def test_step_refusals(step, match):
    refused(with_steps('do = "context"\nname = "test_app"', step), match)


def test_unbuilt_kinds_keep_their_keys_for_the_plan_to_refuse():
    for do in ("plugin", "mod", "kit_save", "mem_read", "mem_search", "mem_write", "mem_freeze"):
        step = parse(with_steps(f'do = "{do}"\nanything = 1')).steps[0]
        assert step.do == do and step.params["anything"] == 1


def test_k9b_rows_take_their_keys_and_ranges():
    ok = with_steps('do = "override"\nvalues = { slider = 50 }', 'do = "script"\nfile = { input = "f" }',
                    final='[[finally]]\ndo = "override_clear"\n').replace("[build]", '[inputs.f]\nkind = "text"\n[build]')
    recipe = parse(ok)
    assert recipe.steps[0].params["values"] == {"slider": 50} and recipe.steps[1].params["file"] == InputRef("f")
    refused(with_steps('do = "override"\nvalues = { slider = 500 }', final='[[finally]]\ndo = "override_clear"\n'), "values")
    refused(with_steps('do = "override"\nvalues = { slider = 5 }'), "override_clear in \\[\\[finally\\]\\]")
    refused(with_steps('do = "script"\nfile = "a.bin"'), "must be an input")
    refused(with_steps('do = "override"\nvalues = {}\nsurprise = 1', final='[[finally]]\ndo = "override_clear"\n'), "unknown key")


def test_finally_takes_cleanup_and_observation_only():
    refused(MINI + '[[finally]]\ndo = "press"\nbuttons = ["A"]\n', "not allowed in \\[\\[finally\\]\\]")
    refused(MINI + '[[finally]]\ndo = "ask_human"\nsay = "x"\n', "not allowed in")


# ---------------------------------------------------------------- timed windows
def test_timed_true_is_a_window_of_one_step_and_labels_group():
    recipe = parse(with_steps('do = "press"\nbuttons = ["A"]\ntimed = true', 'do = "press"\nbuttons = ["B"]\ntimed = "w"',
                              'do = "sleep"\nseconds = 1\ntimed = "w"'))
    assert [s.timed for s in recipe.steps] == ["#0", "w", "w"]


def test_a_timed_window_is_one_unbroken_row_of_allowed_steps():
    refused(with_steps('do = "press"\nbuttons = ["A"]\ntimed = "w"', 'do = "sleep"\nseconds = 1',
                       'do = "press"\nbuttons = ["A"]\ntimed = "w"'), "unbroken")
    refused(with_steps('do = "mark"\nlog = "%s"\ntimed = "w"' % EDGES), "can be timed")
    refused(MINI + '[[finally]]\ndo = "sleep"\nseconds = 1\ntimed = true\n', "can be timed")
    refused(with_steps('do = "sleep"\nseconds = 1\ntimed = 3'), "label or true")


def test_launch_in_a_timed_window_never_opens_a_catch():
    # the header says catch, the window overrides it: no finally is needed
    text = HEADER.replace("revision = 1", "revision = 1\ncatch = true")
    assert parse(text + '[[step]]\ndo = "launch"\ntimed = true\n')


def test_n3_an_explicit_catch_true_on_a_timed_launch_is_invalid_an_absent_key_is_not():
    refused(with_steps('do = "launch"\ntimed = true\ncatch = true'), "timed window")
    assert parse(with_steps('do = "launch"\ntimed = true\ncatch = false'))
    assert parse(with_steps('do = "launch"\ntimed = true'))


# ---------------------------------------------------------------- catch rules (S1, S8)
def test_a_catch_needs_catch_end_or_close_in_the_finally():
    refused(with_steps('do = "catch"'), "catch_end or close")
    refused(with_steps('do = "launch"\ncatch = true'), "catch_end or close")
    assert parse(with_steps('do = "catch"', final=CATCH_FINALLY))
    assert parse(with_steps('do = "catch"', final=CLOSE_FINALLY))
    assert parse(with_steps('do = "launch"'))  # a plain launch opens none


def test_the_header_catch_is_the_default_of_launch():
    text = HEADER.replace("revision = 1", "revision = 1\ncatch = true")
    refused(text + '[[step]]\ndo = "launch"\n', "catch_end or close")
    assert parse(text + '[[step]]\ndo = "launch"\ncatch = false\n')


@pytest.mark.parametrize("step", ['do = "hang"', 'do = "break"\nat = "g_frame"', 'do = "watchpoint"\nvar = "g_frame"',
                                  'do = "var"\nname = "g_frame"\ncheck = { op = "==", value = 1 }',
                                  'do = "wait_global"\nname = "g_frame"\nvalue = 1'])
def test_catch_kinds_need_a_live_catch(step):
    refused(with_steps(step, final=CATCH_FINALLY), "no live catch")
    assert parse(with_steps('do = "catch"', step, final=CATCH_FINALLY))
    refused(with_steps('do = "catch"', 'do = "catch_end"', step, final=CATCH_FINALLY), "no live catch")


@pytest.mark.parametrize("step", ['do = "install"\npath = { input = "cia" }', 'do = "save_copy"'])
def test_install_and_save_copy_cannot_run_under_a_catch(step):
    text = with_steps('do = "catch"', step, final=CATCH_FINALLY).replace("[build]", '[inputs.cia]\nkind = "cia"\n[build]')
    refused(text, "end the catch first")
    assert parse(with_steps('do = "catch"', 'do = "catch_end"', step, final=CATCH_FINALLY).replace(
        "[build]", '[inputs.cia]\nkind = "cia"\n[build]'))
    assert parse(with_steps('do = "catch"', 'do = "close"', step, final=CATCH_FINALLY).replace(
        "[build]", '[inputs.cia]\nkind = "cia"\n[build]'))


def test_crash_check_needs_no_catch():
    assert parse(with_steps('do = "launch"', 'do = "crash_check"'))


@pytest.mark.parametrize("key", ["kill_if_stopped = false", "kill_if_stopped = true"])
def test_a_finally_catch_end_takes_no_kill_if_stopped(key):
    refused(with_steps('do = "catch"', final=f'[[finally]]\ndo = "catch_end"\n{key}\n'), "finally sets kill_if_stopped")
    assert parse(with_steps('do = "catch"', 'do = "catch_end"\nkill_if_stopped = true', final=CATCH_FINALLY))


# ---------------------------------------------------------------- held logs
def held(*steps: str) -> str:
    return with_steps(*steps, final=CLOSE_FINALLY if False else "")


def test_a_held_read_needs_the_app_proven_closed_first():
    mark = f'do = "mark"\nlog = "{EDGES}"'
    refused(held(mark), "proven closed")
    assert parse(held('do = "close"', mark))
    assert parse(held('do = "install"\npath = { input = "c" }', mark).replace("[build]", '[inputs.c]\nkind = "cia"\n[build]'))
    refused(held('do = "close"', 'do = "press"\nbuttons = ["A"]', mark), "proven closed")
    assert parse(held('do = "close"', 'do = "close"', mark))


def test_health_needs_the_flag_and_fsmatrix_is_always_held():
    refused(held('do = "close"', 'do = "health"'), "log_read_running")
    assert parse(held('do = "close"', 'do = "health"'), log_read_running=True)
    fsm = [p for p in LOGS if p.endswith("fsmatrix.csv")][0]
    assert parse(held(f'do = "mark"\nlog = "{EDGES}"'), log_read_running=True)
    refused(held(f'do = "mark"\nlog = "{fsm}"'), "proven closed", log_read_running=True)


def test_since_mark_needs_an_earlier_mark_of_the_same_log():
    ex = f'do = "expect_log"\nlog = "{EDGES}"\nsince = "mark"\ncheck = {{ contains = "x" }}'
    refused(held('do = "close"', ex), "needs an earlier mark")
    assert parse(held('do = "close"', f'do = "mark"\nlog = "{EDGES}"', ex))


def test_a_screen_step_needs_a_context_first():
    refused(with_steps('do = "screenshot"'), "sets no context")
    for setter in ('do = "context"\nname = "test_app"', 'do = "launch"'):
        assert parse(with_steps(setter, 'do = "screenshot"'))
    assert parse(with_steps('do = "catch"', 'do = "screenshot"', final=CATCH_FINALLY))


@pytest.mark.parametrize("step", ['do = "home_back"', 'do = "hold"\nsteps = [{ buttons = ["A"], ms = 100 }]'])
def test_home_back_and_hold_are_actions_that_end_the_closed_proof(step):
    mark = f'do = "mark"\nlog = "{EDGES}"'
    refused(held('do = "close"', step, mark), "proven closed")


def test_step_ids_are_unique_slugs():
    refused(with_steps('do = "sleep"\nseconds = 1\nid = "a"', 'do = "sleep"\nseconds = 1\nid = "a"'), "used twice")
    refused(with_steps('do = "sleep"\nseconds = 1\nid = "A b"'), "id must be")


def test_the_console_key_is_a_console_id_and_stays_on_the_step():
    step = parse(with_steps('do = "sleep"\nseconds = 1\nconsole = "c1"')).steps[0]
    assert step.console == "c1"
    refused(with_steps('do = "sleep"\nseconds = 1\nconsole = "A B"'), "console id")


@pytest.mark.parametrize("step, words", [
    ('do = "wait_global"\nvalue = 1', "missing required key 'name'"),
    ('do = "wait_global"\nname = "g_frame"\nvalue = 1\nop = "lt"', "op must be one of"),
    ('do = "wait_global"\nname = "0x121000"\nvalue = 1', "not an address"),
    ('do = "wait_global"\nname = "g_frame"\nvalue = 1.5', "value must be a whole number that fits 8 bytes"),
    ('do = "wait_global"\nname = "g_frame"\nvalue = 1\ntimeout_s = 0', "timeout_s must be a whole number from 1 to 120"),
    ('do = "wait_global"\nname = "g_frame"\nvalue = 1\ntimeout_s = 121', "timeout_s must be a whole number from 1 to 120"),
    ('do = "wait_global"\nname = "g_frame"\nvalue = 1\nmode = "interrupt"', "unknown key 'mode'"),
])
def test_a_bad_wait_global_step_is_invalid(step, words):
    refused(with_steps('do = "catch"', step, final=CATCH_FINALLY), words)


def test_a_valid_wait_global_step_parses_with_every_op():
    for op in ("eq", "ne", "ge", "le", "changed"):
        assert parse(with_steps('do = "catch"', f'do = "wait_global"\nname = "g_frame"\nvalue = 2\nop = "{op}"\ntimeout_s = 5\npoll_ms = 100',
                                final=CATCH_FINALLY))


# ---------------------------------------------------------------- AT5a: the number check of expect_log
def number_step(body: str) -> str:
    return held(
        'do = "close"',
        f'do = "expect_log"\nlog = "{EDGES}"\nsince = "file"\ncheck = {{ number = {body} }}',
    )


FULL_NUMBER = '{ after = "fps ", op = ">=", value = 29.5, which = "any", skip_first = 2, skip_last = 3 }'


def test_the_number_check_parses_whole_and_fills_its_defaults():
    recipe = parse(number_step(FULL_NUMBER))
    step = next(s for s in recipe.steps if s.do == "expect_log")
    assert step.params["check"] == {
        "number": {"after": "fps ", "op": ">=", "value": 29.5, "which": "any", "skip_first": 2, "skip_last": 3, "min_lines": 1}
    }
    short = parse(number_step('{ after = "fps ", op = "<", value = 3 }'))
    step = next(s for s in short.steps if s.do == "expect_log")
    assert step.params["check"]["number"] == {
        "after": "fps ", "op": "<", "value": 3, "which": "all", "skip_first": 0, "skip_last": 0, "min_lines": 1
    }  # fmt: skip


@pytest.mark.parametrize(
    ("body", "match"),
    [
        ('{ after = "a", op = "<", value = 1, extra = 1 }', "unknown key 'extra'"),
        ('{ after = "a", op = "<", value = 1, which = "some" }', "which"),
        ('{ after = "a", op = "<", value = 1, skip_first = -1 }', "skip_first"),
        ('{ after = "a", op = "<", value = 1, skip_last = 101 }', "skip_last"),
        ('{ after = "a", op = "<", value = true }', "value"),
        ('{ after = "a", op = "<", value = "x" }', "value"),
        ('{ after = "a", op = "~", value = 1 }', "op must be"),
        ('{ after = "", op = "<", value = 1 }', "after"),
        ('{ op = "<", value = 1 }', "after"),
        ('{ after = "a", op = "<" }', "value"),
    ],
)
def test_the_number_check_refuses_a_bad_table(body, match):
    refused(number_step(body), match)


def test_a_check_names_five_keys_and_exactly_one():
    refused(number_step('{ after = "a", op = "<", value = 1 }').replace("check = {", 'check = { contains = "x",'), "exactly one of contains, absent, lines, csv_count, number")


@pytest.mark.parametrize("bad", ["0", "1001", "1.5", "true"])
def test_min_lines_is_a_whole_number_from_1_to_1000(bad):
    refused(number_step(f'{{ after = "fps ", op = ">=", value = 29, min_lines = {bad} }}'), "min_lines")

"""B0 (mcp-321): the glue attaches the file layer at every link start. The host tests build the core only, so this pins the
glue call by reading the source: cmd_fs_attach comes after cmd_init and before the first command can run, in start_link."""
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "rosalina-mcp" / "src" / "glue" / "mcp_work.c"


def _start_link_body() -> str:
    text = SRC.read_text()
    a = text.index("static bool start_link(")
    b = text.index("static void stop_check(")
    return text[a:b]


def test_start_link_attaches_the_file_layer_after_cmd_init():
    body = _start_link_body()
    assert "cmd_init(&g_cmd" in body
    assert "cmd_fs_attach(&g_cmd, &g_fs" in body
    assert body.index("cmd_init(&g_cmd") < body.index("cmd_fs_attach(&g_cmd")
    assert body.index("cmd_fs_attach(&g_cmd") < body.index("McpNet_Start(")


def test_the_file_state_is_static_not_a_stack_copy():
    text = SRC.read_text()
    assert "\nstatic CmdFs g_fs;" in text


def test_apply_live_pushes_allow_write_to_the_file_layer():
    """B1 (M6d fix look): a page preset with allow_write off must reach the running file layer, not wait for the next link start."""
    text = (SRC.parent / "mcp_main.c").read_text()
    a = text.index("static void apply_live(")
    body = text[a:text.index("static void req_reset(")]
    assert "cmd_fs_set_allow_write(c, (g_cfg.perm_bits & 1u) != 0u)" in body
    assert body.index("plat_unlock()") < body.index("cmd_fs_set_allow_write(")


def test_au3fix_m5_the_stale_new_file_is_deleted_only_when_recovery_was_allowed():
    """m5: cmd_update_stale() sits inside the McpMain_SwapBegin() block, after the swap guard is released."""
    body = _start_link_body()
    a = body.index("if (McpMain_SwapBegin())")
    inside = body[a:body.index("\n    }\n", a)]  # up to the closing brace of that if
    assert "cmd_update_stale()" in inside
    assert inside.index("McpMain_SwapEnd()") < inside.index("cmd_update_stale()")
    assert body.count("cmd_update_stale()") == 1


def test_au3fix_m2_the_glue_answers_the_swaps_stop_question_from_the_same_guard():
    """m2: fsseq_stop_now (a plain call, never a pointer: the stack check refuses indirect calls) re-asks McpMain_SwapBegin."""
    text = SRC.read_text()
    assert "int fsseq_stop_now(void)" in text
    assert "McpMain_SwapBegin() ? 0 : 1" in text


# AU3c (G21, G22): the orders that could cost a module file
def _code(name):
    import re
    text = re.sub(r"/\*.*?\*/|//[^\n]*", "", (SRC.parent / name).read_text(), flags=re.S)
    return text


def test_au3c_g21_the_recovery_knows_the_trial_before_it_looks_and_the_new_command_layer_after_the_wipe():
    code = _code("mcp_work.c")
    body = code[code.index("static bool start_link("):code.index("static void stop_check(")]
    order = ["fsseq_set_trial(&g_mcp_trial)", "McpMain_SwapBegin()", "fsseq_recover(", "cmd_update_stale()", "memset(&g_cmd, 0",
             "cmd_fs_attach(&g_cmd", "cmd_fs_set_trial(&g_cmd, &g_mcp_trial", "McpNet_Start("]
    at = [body.index(x) for x in order]
    assert at == sorted(at)
    titles = body.index("#ifdef MCP_TITLES")
    assert body.index("cmd_fs_set_trial(") < titles  # not inside another switch's block


def test_au3c_g22_one_owner_for_the_trials_start_and_timer():
    users = {"trial_init": set(), "trial_deadline_step": set(), "trial_set_ready": set()}
    for path in SRC.parent.glob("*.[ch]"):
        for name in users:
            if name + "(" in _code(path.name):
                users[name].add(path.name)
    assert users == {"trial_init": {"mcp_early.c"}, "trial_deadline_step": {"mcp_early.c"}, "trial_set_ready": {"mcp_work.c"}}
    code = _code("mcp_work.c")
    assert code.count("trial_set_ready(") == 1
    before = code[:code.index("trial_set_ready(")]
    assert before.rindex("if (!ready &&") < before.rindex("ready = true;")


# AU3c step 3: the page's keep and go back, and the hashes, hold the trial lock for long: the busy flag stands around each
def _function(code, head):
    body = code[code.index(head):]
    return body[:body.index("\n}\n")]


def test_au3c_g23_keep_and_go_back_run_between_busy_on_and_off_and_the_restart_is_asked_last():
    code = _code("mcp_work.c")
    body = _function(code, "void McpWork_TrialRequest(bool keep)")
    order = ["cmd_fs_set_trial_busy(&g_cmd, 1)", "trial_page_keep(", "trial_page_go_back(", "cmd_fs_set_trial_busy(&g_cmd, 0)",
             "trial_look(", "__atomic_store_n(&g_mcp_ask_now, 1u, __ATOMIC_SEQ_CST)"]
    at = [body.index(x) for x in order]
    assert at == sorted(at) and body.count("cmd_fs_set_trial_busy(") == 2
    assert code.count("trial_page_keep(") == 1 and code.count("trial_page_go_back(") == 1
    look = _function(code, "static void trial_look(u8 note)")
    busy = look[look.index("cmd_fs_set_trial_busy(&g_cmd, 1)"):look.index("cmd_fs_set_trial_busy(&g_cmd, 0)")]
    assert busy.count("good_copy(") == look.count("good_copy(") == 2
    start = code[code.index("static bool start_link("):]
    assert start.index("cmd_fs_set_trial(") < start.index("trial_look(0u)") < start.index("McpNet_Start(")


def test_au3c_a_press_that_was_not_physical_can_only_take_rights_away():
    body = _function(_code("mcp_main.c"), "void McpMain_ServeRequests(void)")
    assert "t.auto_update = (t.auto_update == 0u && !narrow) ? 1u : 0u;" in body
    assert "!(narrow && page_preset_widens(&t))" in body


# AU3c step 4 (G23, G24): the page
def test_au3c_the_page_reads_the_button_register_right_after_the_wait_and_sets_every_new_key_input_in_one_place():
    import re
    code = _code("mcp_page.c")
    show = code[code.index("void McpPage_Show(void)"):]
    wait = show.index("pressed = waitInputWithTimeout(REDRAW_MS);")
    between = show[wait:show.index("g_narrow = (HID_PAD & pressed & ALL_KEYS) == (pressed & ALL_KEYS) ? 0u : MCP_REQ_NARROW;")]
    assert between.split() == ["pressed", "=", "waitInputWithTimeout(REDRAW_MS);", "#ifdef", "MCP_AUTO_UPDATE"]
    fill = _function(code, "static void keys_fill(")
    for field in ("trial", "trial_keep_ok", "trial_back_ok", "auto_view", "auto_on", "preset_no_widen", "phys"):
        assert fill.count(f"k->{field} = ") == 1, field
        assert len(re.findall(rf"(?:->|\.){field} = ", code)) == 1, field  # nowhere else
    assert show.index("PG_INERT") < show.index("take_trial(link)") < show.index("draw_auto()") < wait


def test_au3c_f2_f3_no_link_again_line_and_no_note_over_a_stuck_trial():
    assert "if (link == PG_LOW_MEMORY && g_tr.open == 0u)" in _code("mcp_page.c")
    assert "if (s.note == 0u && s.open && s.state != TRIAL_STUCK)" in _code("mcp_work.c")


# AU3c (F5): the wiring between the page and the trial, line by line. These are text asserts: they show what is written, not that it runs.
def _flat(name):
    return " ".join(_code(name).split())


def test_au3c_f5_a_keeps_x_goes_back_and_only_a_done_go_back_asks_for_the_restart():
    work = _flat("mcp_work.c")
    assert "if (keep) { rc = (u32)trial_page_keep(&g_mcp_trial);" in work
    assert "else { rc = (u32)trial_page_go_back(&g_mcp_trial, McpFrozen_NowMs());" in work
    assert "if (ok && !keep) __atomic_store_n(&g_mcp_ask_now, 1u, __ATOMIC_SEQ_CST);" in work
    assert "McpWork_TrialRequest((r & MCP_REQ_TRIAL_KEEP) != 0u);" in _flat("mcp_main.c")
    page = _flat("mcp_page.c")
    assert "case PA_TRIAL_KEEP: McpMain_Request(MCP_REQ_TRIAL_KEEP);" in page
    assert "case PA_TRIAL_BACK: McpMain_Request(MCP_REQ_TRIAL_BACK);" in page


def test_au3c_f5_the_keys_get_the_trial_and_whether_the_press_was_physical():
    page = _flat("mcp_page.c")
    assert "k->phys = g_narrow == 0u ? 1u : 0u;" in page
    assert "case PA_PRESET: McpMain_Request(MCP_REQ_PRESET | g_narrow);" in page
    assert "case PA_AUTO_SET: McpMain_Request(MCP_REQ_AUTO | g_narrow);" in page
    assert "k->preset_no_widen = page_preset_widens(&g_ini) ? 0u : 1u;" in page
    assert "k->trial = g_tr.open; k->trial_keep_ok = g_tr.keep_ok; k->trial_back_ok = g_tr.back_ok;" in page


def test_au3c_f5_the_trial_is_ticked_drawn_and_offers_x_only_with_a_good_copy():
    page = _flat("mcp_page.c")
    assert "if (g_tr.state != 0u && !radio_page(link)) { (void)page_line_trial(&g_tr, g_line, sizeof g_line); put(12); }" in page
    work = _flat("mcp_work.c")
    loop = work[work.index("void McpWork_ThreadMain(void)"):]
    assert "McpMain_ServeRequests(); #ifdef MCP_AUTO_UPDATE trial_tick(); #endif McpArm_Tick();" in loop
    assert "s.back_ok = s.back_ok && good;" in work
    assert "return rc == 0 && memcmp(h, want4, 4u) == 0;" in work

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

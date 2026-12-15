"""Render the files ``3ds-mcp init`` writes (B1 plan sections 3 and 4): the manifest, the starter recipe, the Makefile lines.

The templates are string constants here, copied once from the K16 examples (``docs/user/kit/examples``); nothing is read
from ``docs/`` at run time, so a pip install works and the golden test compares two separate things (plan m-4). Every value
that comes from a developer's files goes through :func:`toml_str` (a value) or :func:`comment` (a comment), so a hostile
SMDH title cannot add a key or end a line (plan m-2).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from threeds_mcp.initcmd.model import UNKNOWN_VALUE, Derived

if TYPE_CHECKING:
    from threeds_mcp.initcmd.makefile import MakeVars

REPO_PLACEHOLDER = "<repo>"  # a dry run prints this in place of the project's folder (plan M-7)
RECIPE_NAME = "smoke"  # every starter recipe is called smoke (plan section 3)
MAX_COMMENT_CHARS = 120

_ESCAPES = {'"': '\\"', "\\": "\\\\", "\n": "\\n", "\r": "\\r", "\t": "\\t", "\b": "\\b", "\f": "\\f"}


def toml_str(text: str) -> str:
    """``text`` as one TOML basic string, quotes included.

    Backslash, quote and every control or non-ASCII character are escaped, so the value can neither end the string nor
    start a new line. Returns the quoted string; never raises."""
    out = []
    for char in text:
        code = ord(char)
        if char in _ESCAPES:
            out.append(_ESCAPES[char])
        elif code < 0x20 or code == 0x7F:
            out.append(f"\\u{code:04x}")
        elif code > 0x7E:
            out.append(f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}")
        else:
            out.append(char)
    return '"' + "".join(out) + '"'


def comment(text: str) -> str:
    """``text`` made safe for one ``#`` comment line: printable ASCII only (anything else becomes ``?``), one line, cut at
    :data:`MAX_COMMENT_CHARS`. Returns the cleaned text without the ``#``."""
    cleaned = "".join(char if 0x20 <= ord(char) < 0x7F else " " if char in "\r\n\t" else "?" for char in text)
    return " ".join(cleaned.split())[:MAX_COMMENT_CHARS]


def _list(items: tuple[str, ...] | list[str]) -> str:
    return "[" + ", ".join(toml_str(item) for item in items) + "]"


def _address(address: int) -> str:
    return toml_str(f"0x{address:08x}")


def _writable(d: Derived) -> list[str]:
    return [] if d.kind == "plugin-target" else [f"sdmc:/3ds-mcp/{d.name}/"]


def render_manifest(d: Derived, *, shown: bool) -> str:
    """The manifest text for ``d``. ``shown=True`` (a dry run printed to the terminal) writes ``repo = "<repo>"`` in place of the
    project's folder; the file on disk holds the real one (plan M-7). Returns TOML that ``parse_manifest`` accepts when ``d``
    is consistent."""
    lines = [
        f"# Written by `3ds-mcp init` (kind {comment(d.kind)}). Check every value, then ask the server to accept it",
        f"# (n3ds_manifest_accept {comment(d.name)}): the guard window asks you once.",
    ]
    if d.menu_name:
        lines.append(f"# Menu name in the build: {comment(d.menu_name)}")
    lines += [
        f"title = {toml_str(d.title)}",
        f"title_id = {toml_str(d.title_id)}",
    ]
    if d.kind == "3dsx":
        lines.append("# Only a name for the manifest: a .3dsx is never installed, and runs inside the loader's host title.")
    lines += [
        f"process_name = {toml_str(d.process_name)}",
        'media = "sdmc"',
        f"writable = {_list(_writable(d))}",
        f"save_size = {d.save_size or 0}",
    ]
    if d.save_size:
        lines.append("# A link install needs a .cia with save size 0 (quickstart-game-saves.md).")
    lines += ["saves = []", f"logs = {_list(d.logs)}"]
    lines += ["# The server may end this app without asking only when a kill loses nothing. Set true by hand if so.",
              f"kill_safe = {'true' if d.kill_safe else 'false'}"]  # fmt: skip
    if d.install_proof:
        lines.append(f"install_proof = {toml_str(d.install_proof)}")
    if d.repo is not None:
        lines.append(f"repo = {toml_str(REPO_PLACEHOLDER if shown else str(d.repo))}")
    if d.probe:
        lines.append(f"probe = {{ boot = {toml_str(d.probe_boot)} }}" if d.probe_boot else "probe = {}")
    if d.symbols:
        lines.append(f"symbols = {_list([s.name for s in d.symbols])}")
    if d.build_id_symbol:
        lines.append(f"build_id_symbol = {toml_str(d.build_id_symbol)}")
    if d.frame_symbol:
        lines.append(f"frame_symbol = {toml_str(d.frame_symbol)}")
    for symbol in d.symbols:
        lines += ["", f"[symbol.{symbol.name}]", f"address = {_address(symbol.address)}", f"size = {symbol.size}"]
        if symbol.type:
            lines.append(f"type = {toml_str(symbol.type)}")
    return "\n".join(lines) + "\n"


_CIA_SMOKE = """\
[build]
expect = "none"

[inputs.cia]
kind = "cia"

[[step]]
do = "processes"
[[step]]
do = "install"
path = { input = "cia" }
[[step]]
do = "launch"
[[step]]
do = "screenshot"
which = "both"
[[step]]
do = "close"

[[finally]]
do = "close"
"""

_TWO_CORE_PROBE = """\
[build]
expect = "input"
input = "build_id"

[inputs.cia]
kind = "cia"
[inputs.build_id]
kind = "build_id"

[[step]]
do = "processes"
[[step]]
do = "install"
path = { input = "cia" }
[[step]]
do = "launch"
[[step]]
do = "expect_probe"
what = "status"
[[step]]
do = "expect_probe"
what = "counters"
check = { field = "frames", op = ">", value = 0 }
[[step]]
do = "expect_probe"
what = "log"
[[step]]
do = "close"

[[finally]]
do = "close"
"""

_LOOK = """\
# n3ds_plugin_run arms the plugin and starts the title in one call; no recipe step runs it yet. This recipe is the
# before and after look: run it before the call (no plugin), then call n3ds_plugin_run, then run it again.

[build]
expect = "none"

[[step]]
do = "processes"
[[step]]
do = "launch"
[[step]]
do = "screenshot"
which = "both"
[[step]]
do = "close"

[[finally]]
do = "close"
"""

_THREEDSX = """\
# Sends a .3dsx to the console and runs it (the file is the recipe input "threedsx").
# The step changes the console for good, so the recipe declares needs = ["irreversible"].

[inputs.threedsx]
kind = "text"

[build]
expect = "none"

[[step]]
do = "processes"
[[step]]
do = "threedsx"
file = { input = "threedsx" }
"""

_RECIPE_TITLES = {
    "3dsx": "Send the .3dsx to the Homebrew Menu and run it",
    "cia": "Install over the link, launch, look, close",
    "two-core": "Install over the link, launch, look, close",
    "two-core-probe": "Install the probe build, launch, read the helper's counters, close",
    "plugin-target": "Launch the plugin's target title, look, close",
}


def render_recipe(d: Derived) -> tuple[str, str] | None:
    """``(recipe name, text)`` of the starter recipe for ``d``. The name is always ``smoke``; a .3dsx recipe declares
    ``needs = ["irreversible"]`` (plan section 3)."""
    if d.kind == "3dsx":
        key, body = "3dsx", _THREEDSX
    elif d.kind == "plugin-target":
        key, body = "plugin-target", _LOOK
    elif d.kind == "two-core" and d.probe:
        key, body = "two-core-probe", _TWO_CORE_PROBE
    else:
        key, body = d.kind, _CIA_SMOKE
    head = [
        "format = 1",
        f"name = {toml_str(RECIPE_NAME)}",
        "revision = 1",
        f"title = {toml_str(_RECIPE_TITLES[key])}",
        f"app = {toml_str(d.name)}",
        f"title_id = {toml_str(d.title_id)}",
    ]
    if key == "3dsx":
        head.insert(3, 'needs = ["irreversible"]')
    return RECIPE_NAME, "\n".join(head) + "\n\n" + body


_BUILD_RECORD = """\
# Lines to paste into your Makefile (nothing here is run by init). They write build-record.json at the root of the
# project's git folder, the file the server reads (docs/user/kit/build-record.md). Keep build-record.json out of git.
# Check without building: make -n build-record
{note}build-record: $(TARGET){suffix}
\t@root=$$(git rev-parse --show-toplevel) && commit=$$(git rev-parse HEAD) && \\
\tif [ -n "$$(git status --porcelain --untracked-files=all -- .)" ] || [ -n "$(BUILD_ID)" ]; then dirty=true; else dirty=false; fi && \\
\tid=$$(sed -n 's/.*g_build_id\\[64\\] = "\\([^"]*\\)".*/\\1/p' build/build_id.c) && \\
\tsha=$$(shasum -a 256 $(TARGET){suffix} | cut -d' ' -f1) && \\
\telf=$$(python3 -c 'import os,sys; print(os.path.relpath(sys.argv[1], sys.argv[2]))' $(TARGET).elf "$$root") && \\
\telfsha=$$(shasum -a 256 $(TARGET).elf | cut -d' ' -f1) && \\
\tprintf '{{"commit": "%s", "dirty": %s, "build_id": "%s", "sha256": "%s", "elf": "%s", "elf_sha256": "%s"}}\\n' \\
\t  "$$commit" "$$dirty" "$$id" "$$sha" "$$elf" "$$elfsha" > "$$root/build-record.json"
"""


def render_build_record(d: Derived, mk: MakeVars) -> str:
    """The ``build-record`` Makefile target as lines to paste (``build-record.md``), for the built file's kind. ``mk`` is the
    developer's parsed Makefile: when it does not define ``TARGET`` the text says to set it. Returns the text, never a path."""
    suffix = ".3dsx" if d.kind == "3dsx" or (d.binary is not None and d.binary.suffix == ".3dsx") else ".cia"
    values = getattr(mk, "values", {})
    known = "TARGET" in values and values["TARGET"] is not UNKNOWN_VALUE
    note = "" if known else "# Your Makefile does not define TARGET (or init could not read it): set TARGET to the file name stem.\n"
    return _BUILD_RECORD.format(note=note, suffix=suffix)

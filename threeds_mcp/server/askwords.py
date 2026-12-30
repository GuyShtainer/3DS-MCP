"""What a question in the guard app says a call would do: one line of plain English, shown on the page as written.

The page already says which chat asks, for which console, and which switches; this is only the call itself. No tool
name, no JSON. ``WANTS`` covers every tool that has a switch (tests/test_switches_server.py).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

SHOWN = 90  # characters of one value
HEAD = 34  # of which its first ones

WANTS: Mapping[str, str] = {
    "press": "press buttons", "sequence": "press a series of buttons", "touch": "touch the bottom screen",
    "swipe": "swipe on the bottom screen", "circle": "move the Circle Pad", "cstick": "move the C-Stick",
    "hold": "hold buttons down", "home": "press HOME", "home_and_back": "go to the HOME Menu and back",
    "keep_awake": "keep the console awake", "explore": "play an app with random input",
    "probe_script": "run an input script in an app", "probe_override": "set inputs inside an app",
    "screenshot": "take a screenshot", "screen": "look at a screen", "stream_start": "start a live picture of the screen",
    "watch": "watch the screen for a while", "wait_for": "wait for a picture on the screen",
    "wait_for_change": "wait for the screen to change", "record": "record the screen",
    "emu_vs_hw": "compare the console with the emulator", "template_save": "save a part of the screen to look for later",
    "ir_health": "check the screen link over infrared", "errf_check": "look for an error screen",
    "audio_capture": "record the console's sound", "camera_frame": "take a picture with the Mac's camera",
    "show_picture": "show a picture on the Mac's screen", "play_sound": "play a sound on the Mac's speaker",
    "launch": "open an app", "kill": "close an app", "restart": "close an app and open it again",
    "title_install": "install an app", "title_delete": "delete an app", "manifest_accept": "accept an app's description file",
    "exists": "see whether a file is on the card", "ls": "list a folder on the card", "get": "read a file from the card",
    "hash": "take a checksum of a file on the card", "find": "search the card for files",
    "tree_get": "copy a folder from the card to this Mac", "save_copy": "copy an app's saves to this Mac",
    "crash_list": "list crash reports", "crash_get": "read a crash report", "grants": "list the folders it may change",
    "title_list": "list the installed apps", "processes": "list what runs on the console",
    "clock_refresh": "read the console's clock", "probe_status": "read an app's test report",
    "probe_counters": "read an app's counters", "probe_log": "read an app's log", "probe_frame": "read an app's picture",
    "probe_hush": "quiet an app's reports for a while", "put": "copy a file from this Mac to the card",
    "mkdir": "make a folder on the card", "rm": "delete from the card", "rename": "rename or move something on the card",
    "tree_put": "copy a folder from this Mac to the card", "grant_folder": "get leave to change folders on the card",
    "grant_revoke": "give that leave back", "probe_record": "record inside an app",
    "probe_record_get": "fetch an app's recording", "probe_ring": "read an app's last events",
    "reboot": "restart the console", "power_off": "switch the console fully off. Only you can switch it on again. After your yes it can go off at any time in the next hour", "clock_set": "set the console's date and time (a game with timed events can notice the jump at its next start)", "app_front": "bring an app to the front", "wireless_off": "switch the Wi-Fi off for a while",
    "net_release": "change how long the Wi-Fi stays held", "read": "read the running app's memory",
    "peek": "read named values of a running app", "var": "read one value of the running app",
    "regs": "read the processor's registers", "threads": "list the app's threads", "backtrace": "see where the app is in its code",
    "memmap": "see how the app's memory is laid out", "break": "stop the app at a point in its code",
    "watchpoint": "stop the app when a value is touched", "continue": "let the stopped app run on",
    "step_over_break": "move the app past a stop point", "wait_value": "wait for a value in the app",
    "wait_for_global": "wait for a value in the app", "catch_attach": "watch an app for a crash",
    "catch_log": "read what the crash watch saw", "hang_check": "see whether the app is stuck",
    "probe_mem": "read an app's memory use", "kit_status": "see or undo the test helpers",
    "kit_save": "save or bring back a game's save for a test", "kit_locale": "change an app's region or language",
    "plugin_run": "run a plug-in inside an app", "mod_run": "run a mod of an app",
    "3dsx_run": "send a homebrew program to the console and run it", "reset_to": "put an app back to a set starting point",
    "net_fixture": "set up a test network", "module_update": "update Rosalina-MCP",
}

_NAMED = (
    ("local", "From this Mac"), ("local_file", "From this Mac"), ("local_3gx", "From this Mac"), ("files", "Files"),
    ("path", "On the card"), ("source", "From"), ("target", "What"), ("app", "App"), ("title_id", "App number"),
    ("title", "App number"), ("copy", "Copy number"), ("file", "File"), ("name", "Name"), ("folder", "Folder"),
    ("folders", "Folders"), ("profile", "Starting point"), ("buttons", "Buttons"), ("args", "Started with"),
    ("region", "Region"), ("language", "Language"), ("seconds", "Seconds"), ("minutes", "Minutes"),
    ("build", "Build"), ("digits", "The build's check digits"),
)
# The same argument means another thing in these tools.
_LABELS = {("title_install", "path"): "From this Mac", ("rename", "target"): "To"}
_FLAGS = (("force", "Even while a game is open"), ("recursive", "With everything in it"), ("also_ticket", "Its ticket too"),
          ("all", "All of them"), ("replace", "Over what is there now"), ("apps_closed", "It says the apps are closed"),
          ("clear", "Take the region and language setting away"))
_SAVE_OPS = {
    "out": "make a copy of a game's save", "in": "put an older copy of a game's save back (the save now is replaced)",
    "wipe": "wipe a game's save", "ext_out": "make a copy of a game's extra data",
    "ext_in": "put an older copy of a game's extra data back (the data now is replaced)",
}
_QUOTES = str.maketrans("", "", '"“”„‟«»＂❝❞〝〞')


def _value(value: object) -> str:
    """A value a chat or a file name gave: on one line, in quotes it cannot close; a long one keeps start and end."""
    if isinstance(value, list | tuple):
        return ", ".join(_value(item) for item in value[:8]) + (f" and {len(value) - 8} more" if len(value) > 8 else "")
    text = "".join(c if c.isprintable() else " " for c in str(value))
    text = " ".join(text.translate(_QUOTES).split())
    if len(text) > SHOWN:
        text = f"{text[:HEAD]} … {text[HEAD + 3 - SHOWN:]}"
    return f"“{text}”"


def _wants(short: str, args: Mapping[str, Any]) -> str:
    if short == "kit_save":
        return _SAVE_OPS.get(str(args.get("op")), "do something to a game's save")
    if short == "kit_status" and args.get("undo_all"):
        return "close running apps and undo what the test helpers changed"
    return WANTS.get(short) or "do something this app has no words for"


def says(tool: str, args: Mapping[str, Any]) -> str:
    """``It wants to copy a file from this Mac to the card.`` and one line for each thing the call names."""
    short = tool.removeprefix("n3ds_")
    lines = [f"It wants to {_wants(short, args)}."]
    for name, label in _NAMED:
        value = args.get(name)
        if value not in (None, "", [], ()):
            lines.append(f"{_LABELS.get((short, name), label)}: {_value(value)}")
    lines += [f"{label}." for name, label in _FLAGS if args.get(name) is True]
    return "\n".join(lines)


__all__ = ["WANTS", "says"]

"""K10-3a, B1/N8: the kit's two folders are STAT-only for the generic file tools.

The inbox ``/3ds-mcp/kit`` is the only kit folder a link command may write, and ``/luma/kit`` holds the kit's state. The
generic tools (get, put, ls, size) may only STAT under either, so none reads a copy's ``console`` file or plants a request;
the kit client writes ``req-<n>.txt`` and reads ``res-<n>.txt`` through its own seam (``tests/test_kit_client.py``).
"""

from __future__ import annotations

import pytest

from threeds_mcp.files.policy import KNOWN_FOLDERS, KIT_INBOX, KIT_STATE, Policy, in_kit_tree
from threeds_mcp.files.paths import key
from threeds_mcp.server.facade import Manifest

KIT_PATHS = (
    f"{KIT_INBOX}/req-1.txt",
    f"{KIT_INBOX}/mods/a/romfs/x.bin",
    f"{KIT_STATE}/res-1.txt",
    f"{KIT_STATE}/journal.txt",
    f"{KIT_STATE}/saves/0004000000ABCDEF/3/console",
    f"{KIT_STATE}/undo/2/backup",
)


def stock() -> Policy:
    return Policy(lambda: [], lambda: [], lambda: [])


def wide() -> Policy:
    """A policy whose user read_paths and a manifest's writable folder both name the kit folders: still STAT-only."""
    manifest = Manifest("demo", "000400000F3DE7AA", "demo", writable=(KIT_INBOX + "/mods",), logs=(KIT_STATE + "/x",))
    return Policy(lambda: [manifest], lambda: [KIT_STATE, KIT_INBOX], lambda: [])


def test_the_two_folders_are_known_folders():
    assert key(KIT_INBOX) in KNOWN_FOLDERS and key(KIT_STATE) in KNOWN_FOLDERS


@pytest.mark.parametrize("make", [stock, wide])
@pytest.mark.parametrize("path", KIT_PATHS)
def test_generic_read_list_size_and_write_are_refused_and_stat_is_allowed(make, path):
    policy = make()
    assert in_kit_tree(path)
    assert not policy.can_read(path)
    assert not policy.can_size(path)
    assert not policy.can_list(path)
    assert not policy.can_write(path)
    assert policy.can_stat(path)


@pytest.mark.parametrize("path", [KIT_INBOX, KIT_STATE])
def test_the_folders_themselves_are_stat_only_too(path):
    policy = wide()
    assert in_kit_tree(path) and policy.can_stat(path)
    assert not policy.can_read(path) and not policy.can_list(path) and not policy.can_write(path + "/x")


def test_the_match_is_case_folded_and_exact_on_the_folder_name():
    assert in_kit_tree("sdmc:/3DS-MCP/KIT/req-1.txt") and in_kit_tree("sdmc:/LUMA/Kit/res-1.txt")
    assert not in_kit_tree("sdmc:/3ds-mcp/kitchen/a.txt") and not in_kit_tree("sdmc:/luma/kits/a")
    assert not in_kit_tree("sdmc:/3ds-mcp")


def test_other_folders_keep_their_rules():
    policy = stock()
    assert policy.can_write("sdmc:/3ds-mcp/other/a.bin") and policy.can_read("sdmc:/3ds-mcp/other/a.bin")
    assert not policy.can_write("sdmc:/luma/other.bin")  # /luma stays a never-write tree

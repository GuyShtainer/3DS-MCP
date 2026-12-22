"""AT2: samples (reads and pictures) while ``n3ds_hold`` holds. The pure plan and the sampler run on a fake clock; the tool
runs through the real gate on the socket stub (``hold_rig``), with a real ``Screens`` for the files and a fake link client
for the pictures. Fake title id only."""

from __future__ import annotations

import functools
import hashlib
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

from tests import test_hold_tool
from tests.test_hold_tool import Rig, latched
from threeds_mcp.gdb.client import GdbError, HaltExpired
from threeds_mcp.input import holds, samples
from threeds_mcp.input.holds import build_hold_tools
from threeds_mcp.input.samples import Sample, during, parse_samples, run_samples
from threeds_mcp.link import client as link_client
from threeds_mcp.screens import Screens
from threeds_mcp.screens.image import Pixels
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, Refused, Unknown

pytestmark = pytest.mark.anyio

PICTURE = Pixels(2, 1, b"\x01\x02\x03\x04\x05\x06")
LONG = [{"buttons": ["A"], "ms": 900}]
SHORT = [{"buttons": ["A"], "ms": 100}]
READ = ["g_frame"]


# ---------------------------------------------------------------- AT2.1: the plan of the samples
def test_a_good_list_is_parsed():
    got = parse_samples([{"ms": 0, "read": ["a", "b"]}, {"ms": 0, "shot": "top"}, {"ms": 900, "shot": "bottom"}], 900)
    assert got == (Sample(0, read=("a", "b")), Sample(0, shot="top"), Sample(900, shot="bottom"))


R = {"ms": 0, "read": ["a"]}


@pytest.mark.parametrize(
    "raw, number",
    [
        ([R, "x"], 2),
        ([{"ms": 0}], 1),
        ([{"ms": 0, "read": ["a"], "shot": "top"}], 1),
        ([{**R, "extra": 1}], 1),
        ([{"ms": 1.5, "read": ["a"]}], 1),
        ([{"ms": True, "read": ["a"]}], 1),
        ([{"ms": -1, "read": ["a"]}], 1),
        ([{"ms": 901, "read": ["a"]}], 1),
        ([{"ms": 5, "read": ["a"]}, {"ms": 4, "read": ["a"]}], 2),
        ([{"ms": 0, "read": []}], 1),
        ([{"ms": 0, "read": [str(i) for i in range(17)]}], 1),
        ([{"ms": 0, "read": ["a", "a"]}], 1),
        ([{"ms": 0, "read": [1]}], 1),
        ([{"ms": 0, "shot": "both"}], 1),
        ([R] * 9, 9),
        ([{"ms": 0, "shot": "top"}] * 5, 5),
    ],
)
def test_each_bad_item_is_refused_with_its_number(raw, number):
    with pytest.raises(Refused) as caught:
        parse_samples(raw, 900)
    assert caught.value.reason is Reason.BAD_ARGUMENT and f"sample {number}:" in caught.value.text


def test_samples_that_are_no_list_are_refused():
    with pytest.raises(Refused):
        parse_samples({"ms": 0, "read": ["a"]}, 900)


def test_during_is_wholly_inside_both_edges():
    assert during(200, 700, 900) and not during(199, 700, 900) and not during(200, 701, 900)


# ---------------------------------------------------------------- AT2.2: the sampler on a fake clock
class Clock:
    def __init__(self) -> None:
        self.now = 50.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await anyio.sleep(0)


async def _run(items, clock, *, read=None, shot=None, stop=None, total=2000):
    async def good_read(names):
        clock.now += 0.01
        return {name: {"type": "u32", "value": 1} for name in names}

    async def good_shot(_screen, _deadline_s):
        clock.now += 1.5
        return PICTURE

    return await run_samples(
        parse_samples(items, total), read=read or good_read, shot=shot or good_shot, clock=clock, sleep=clock.sleep,
        t0=clock.now, total_ms=total, stop=stop or anyio.Event(),
    )  # fmt: skip


async def test_t8_samples_run_in_order_at_their_times_and_a_late_one_is_not_during():
    clock, deadlines = Clock(), []

    async def slow(_screen, deadline_s):
        deadlines.append(round(deadline_s, 2))
        clock.now += 1.5
        return PICTURE

    run = await _run([{"ms": 0, "read": READ}, {"ms": 300, "shot": "top"}, {"ms": 1000, "read": READ}], clock, shot=slow)
    rows = [r.row(50.0, 2000) for r in run.records]
    assert [(r["start_ms"], r["end_ms"], r["during"]) for r in rows] == [(0, 10, False), (300, 1800, True), (1800, 1810, False)]
    assert rows[0]["values"] == {"g_frame": {"type": "u32", "value": 1}} and run.records[1].pixels is PICTURE
    assert deadlines == [1.7 + samples.PICTURE_TAIL_S] and run.hard is None


async def test_t10_one_failing_picture_leaves_the_other_samples_alone():
    clock, calls = Clock(), []

    async def once(screen, _deadline_s):
        calls.append(screen)
        if len(calls) == 1:
            raise link_client.LinkError("the link went quiet")
        return PICTURE

    run = await _run([{"ms": 0, "shot": "top"}, {"ms": 100, "shot": "bottom"}, {"ms": 200, "read": READ}], clock, shot=once)
    assert [r.error for r in run.records] == ["the link went quiet", "", ""] and run.hard is None
    assert run.records[1].pixels is PICTURE and run.records[2].values


@pytest.mark.parametrize("error", [HaltExpired(1.0, True), Unknown(Reason.INTERNAL, "crash"), samples.ProcessGone("gone"), KeyError("x")])
async def test_each_hard_error_ends_the_sampling(error):
    clock = Clock()

    async def read(_names):
        raise error

    run = await _run([{"ms": 0, "read": READ}, {"ms": 100, "read": READ}], clock, read=read)
    assert run.hard is error and run.records[1].error == samples.STOPPED and run.records[1].started is None


@pytest.mark.parametrize("error", [GdbError("no"), Refused(Reason.PROBE_HUSHED, "no"), OSError("no"), TimeoutError("no")])
async def test_each_ordinary_error_stays_in_its_sample(error):
    clock, seen = Clock(), []

    async def read(_names):
        seen.append(1)
        raise error

    run = await _run([{"ms": 0, "read": READ}, {"ms": 100, "read": READ}], clock, read=read)
    assert run.hard is None and len(seen) == 2 and all(r.error for r in run.records)


async def test_stop_ends_a_wait_and_the_rest_are_not_taken():
    stop = anyio.Event()
    clock = Clock()

    async def forever(_seconds):
        stop.set()
        await anyio.sleep_forever()

    with anyio.fail_after(2):
        run = await run_samples(
            (Sample(500, read=("a",)), Sample(600, read=("a",))), read=None, shot=None, clock=clock, sleep=forever,
            t0=clock.now, total_ms=900, stop=stop,
        )  # fmt: skip
    assert [r.error for r in run.records] == [samples.HOLD_OVER] * 2



"""LG22 -- the rig's close says when it gives up on something.

``Rig.close`` must finish, so it goes on without a Coordinator that does not
answer, or an actor that does not stop, within its time. Either may leave
hardware open -- an acquisition running, a camera not closed -- and until
now nothing said so.

The rig here is built by hand around stand-ins for the Coordinator, with the
close's times cut short. They run on the real clock, as the close does.
"""

import asyncio
import logging
from types import SimpleNamespace

import pytest

from stacscope.app import rig as rig_module
from stacscope.app.rig import Rig
from stacscope.core.actors import Actor, spawn
from stacscope.core.ports import MonotonicClock
from stacscope.core.protocol import CoordinatorState, GetStatus, Status

pytestmark = pytest.mark.timeout(10)

RIG = "stacscope.app.rig"
DEADLINE = 5.0


class Silent(Actor):
    """Never answers ``GetStatus``, and so never gets as far as stopping."""

    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()

    async def handle(self, msg):
        match msg:
            case GetStatus():
                await self.release.wait()
            case _:
                await super().handle(msg)


class Stuck(Actor):
    """Answers that it is idle, but its teardown does not finish."""

    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()

    async def handle(self, msg):
        match msg:
            case GetStatus():
                self.reply(Status(CoordinatorState.IDLE, 0, ()))
            case _:
                await super().handle(msg)

    async def teardown(self) -> None:
        await self.release.wait()


@pytest.fixture(autouse=True)
def short(monkeypatch):
    monkeypatch.setattr(rig_module, "STATUS_TIMEOUT", 0.05)
    monkeypatch.setattr(rig_module, "CLOSE_TIMEOUT", 0.1)


async def around(stand_in: Actor) -> Rig:
    ref = spawn(stand_in, name="coordinator")
    await asyncio.wait_for(stand_in.started.wait(), DEADLINE)
    return Rig(SimpleNamespace(devices=()), None, stand_in, ref, None, {}, MonotonicClock())


def errors(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == RIG and r.levelno == logging.ERROR]


async def test_lg22_a_coordinator_that_does_not_answer_is_logged(caplog):
    caplog.set_level(logging.INFO, logger=RIG)
    silent = Silent()
    rig = await around(silent)
    try:
        await asyncio.wait_for(rig.close(), DEADLINE)
    finally:
        silent.release.set()
        await asyncio.wait_for(silent.stopped.wait(), DEADLINE)

    answered, stopped = errors(caplog)
    assert answered.startswith("rig: ") and "no reply to GetStatus" in answered
    assert "acquisition" in answered  # what may have been left running
    assert stopped.startswith("rig: coordinator did not stop within 0.1 s")


async def test_lg22_an_actor_that_does_not_stop_is_logged(caplog):
    caplog.set_level(logging.INFO, logger=RIG)
    stuck = Stuck()
    rig = await around(stuck)
    try:
        await asyncio.wait_for(rig.close(), DEADLINE)
    finally:
        stuck.release.set()
        await asyncio.wait_for(stuck.stopped.wait(), DEADLINE)

    [said] = errors(caplog)
    assert said.startswith("rig: coordinator did not stop within 0.1 s")
    assert "hardware" in said  # why it matters

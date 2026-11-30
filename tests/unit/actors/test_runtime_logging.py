"""LG8–LG13 -- what the actor runtime writes down by itself.

Diagnostics come from the runtime, not from each device: an actor's start
and end, a child's exit, a missed heartbeat, a Fault, and, when asked for,
every message handled. No actor has to remember to log any of it. Each
runtime record starts with the address it concerns, so a line reads the
same in pytest's live log as in the file.
"""

import asyncio
import logging
from dataclasses import dataclass

import pytest

from stacscope.adapters.simulated import SimulatedLink, VirtualClock
from stacscope.core.actors import (
    Actor,
    ActorRef,
    ChildExited,
    Fault,
    Heartbeat,
    HeartbeatPolicy,
    LocalTransport,
    Priority,
    Subscribe,
    spawn,
)
from stacscope.core.actors.summary import TRACE

RUNTIME = "stacscope.core.actors"


def runtime(caplog, level=None):
    """The runtime's records, not the trace's, optionally of one level."""
    return [
        r
        for r in caplog.records
        if r.name.startswith(RUNTIME) and (level is None or r.levelno == level)
    ]


def said(records):
    return [r.getMessage() for r in records]


def traced(caplog):
    return [r.getMessage() for r in caplog.records if r.name == TRACE]


def a_sink(address: str) -> ActorRef:
    return ActorRef(LocalTransport(lambda envelope, priority: None), address)


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.fixture(autouse=True)
def everything(caplog):
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.INFO, logger=TRACE)  # trace off unless a test turns it on
    return caplog


@dataclass(frozen=True)
class Note:
    text: str


class Worker(Actor):
    """Logs in setup, raises when told to, and may fail its teardown."""

    def __init__(self, *, fail_setup=False, fail_teardown=False):
        super().__init__()
        self.fail_setup = fail_setup
        self.fail_teardown = fail_teardown
        self.release = asyncio.Event()

    async def setup(self):
        logging.getLogger("tests.worker").info("setting up")
        if self.fail_setup:
            raise RuntimeError("could not open")

    async def handle(self, msg):
        match msg:
            case Note("raise"):
                raise RuntimeError("boom")
            case Note("stop"):
                self.stop()
            case Note("gate"):
                await self.gated(self.release.wait())
            case Note("warn"):
                self.report(Fault(self.ref, "a warning", fatal=False))
            case Note("fatal"):
                self.report(Fault(self.ref, "it cannot go on", fatal=True))
            case Note(_):
                pass  # handled, and used
            case _:
                await super().handle(msg)

    async def teardown(self):
        if self.fail_teardown:
            raise OSError("would not close")


class Parent(Actor):
    """Starts its children in setup; passes everything else to the default."""

    def __init__(self, *children, heartbeat=None, link=None):
        super().__init__()
        self.children = children
        self.heartbeat = heartbeat
        self.link = link
        self.refs = []

    async def setup(self):
        for child, name in self.children:
            self.refs.append(
                self.spawn_child(child, name=name, heartbeat=self.heartbeat, link=self.link)
            )


async def started(actor, name, **kwargs):
    spawn(actor, name=name, **kwargs)
    await actor.started.wait()
    await settle()
    return actor


async def ended(actor):
    actor.stop()
    await actor.stopped.wait()
    await settle()


# --- LG8: started, and stopped cleanly ---------------------------------------------------


async def test_lg8_an_actor_logs_once_its_setup_has_returned_and_when_it_stops(everything):
    worker = await started(Worker(), "worker")
    await ended(worker)

    messages = [r.getMessage() for r in everything.records if r.name in ("tests.worker",) or r.name.startswith(RUNTIME)]
    assert messages == ["setting up", "worker started", "worker stopped"]
    assert all(r.levelno == logging.INFO for r in runtime(everything))


async def test_lg8_an_actor_whose_setup_fails_never_says_it_started(everything):
    worker = Worker(fail_setup=True)
    spawn(worker, name="worker")
    await worker.stopped.wait()
    await settle()

    assert "worker started" not in said(runtime(everything))


# --- LG9: an error, once, with its traceback ---------------------------------------------


async def test_lg9_an_actor_that_dies_of_an_error_logs_it_once_with_the_traceback(everything):
    worker = await started(Worker(), "worker")
    worker.ref.tell(Note("raise"))
    await worker.stopped.wait()
    await settle()

    [error] = runtime(everything, logging.ERROR)
    assert error.getMessage() == "worker failed: RuntimeError('boom')"
    assert error.exc_info[1] is worker.exit_error
    assert "RuntimeError: boom" in everything.text
    assert "worker stopped" not in said(runtime(everything))


async def test_lg9_a_teardown_failure_rides_on_the_error_that_caused_the_shutdown(everything):
    worker = await started(Worker(fail_teardown=True), "worker")
    worker.ref.tell(Note("raise"))
    await worker.stopped.wait()
    await settle()

    [error] = runtime(everything, logging.ERROR)
    assert "boom" in error.getMessage()
    assert "teardown also failed: OSError('would not close')" in error.getMessage()


async def test_lg9_a_teardown_that_fails_after_a_clean_run_is_an_error(everything):
    worker = await started(Worker(fail_teardown=True), "worker")
    await ended(worker)

    [error] = runtime(everything, logging.ERROR)
    assert error.getMessage() == "worker failed: OSError('would not close')"


# --- LG10: a child's exit, as its parent hears it ----------------------------------------


async def test_lg10_a_parent_logs_a_clean_exit_at_info_and_a_death_at_error(everything):
    quiet, loud = Worker(), Worker()
    parent = await started(Parent((quiet, "quiet"), (loud, "loud")), "rig")
    quiet.ref.tell(Note("stop"))
    loud.ref.tell(Note("raise"))
    await quiet.stopped.wait()
    await loud.stopped.wait()
    await settle()

    infos = said(runtime(everything, logging.INFO))
    errors = said(runtime(everything, logging.ERROR))
    assert "rig: child rig/quiet stopped" in infos
    assert "rig: child rig/loud lost: RuntimeError('boom')" in errors
    await ended(parent)


async def test_lg10_a_missed_heartbeat_is_logged_when_it_is_noticed(everything):
    clock = VirtualClock()
    links = []

    def severable(inner):
        links.append(SimulatedLink(inner))
        return links[-1]

    parent = Parent((Worker(), "silent"), heartbeat=HeartbeatPolicy(1.0, 0.5), link=severable)
    spawn(parent, name="rig", clock=clock)
    await clock.advance(0)
    links[0].sever()

    await clock.advance(1.25)
    assert runtime(everything, logging.ERROR) == []
    await clock.advance(0.25)

    errors = said(runtime(everything, logging.ERROR))
    assert errors[0] == "rig: child rig/silent missed its heartbeat: no reply within 0.5 s"
    assert errors[1].startswith("rig: child rig/silent lost: heartbeat timeout")


# --- LG11: a Fault, where it starts and where it is published -----------------------------


async def test_lg11_a_fault_is_logged_where_it_starts_and_where_a_root_publishes_it(everything):
    kid = Worker()
    middle = Parent((kid, "kid"))
    root = await started(Parent((middle, "middle")), "rig")
    await kid.started.wait()
    kid.ref.tell(Note("warn"))
    await settle()

    assert said(runtime(everything, logging.WARNING)) == [
        "rig/middle/kid fault: a warning",
        "rig published a fault from rig/middle/kid: a warning (heard by 0)",
    ]
    await ended(root)


async def test_lg11_a_fatal_fault_is_an_error_and_the_subscribers_are_counted(everything):
    kid = Worker()
    root = await started(Parent((kid, "kid")), "rig")
    root.ref.tell(Subscribe(a_sink("client-1")))
    root.ref.tell(Subscribe(a_sink("client-2")))
    await kid.started.wait()
    kid.ref.tell(Note("fatal"))
    await settle()

    assert said(runtime(everything, logging.ERROR)) == [
        "rig/kid fault (fatal): it cannot go on",
        "rig published a fault from rig/kid (fatal): it cannot go on (heard by 2)",
    ]
    await ended(root)


async def test_lg11_a_root_raising_its_own_fault_logs_it_once(everything):
    root = await started(Worker(), "rig")
    root.ref.tell(Note("warn"))
    await settle()

    assert said(runtime(everything, logging.WARNING)) == ["rig published a fault from rig: a warning (heard by 0)"]
    await ended(root)


# --- LG12: the message trace ---------------------------------------------------------------


async def test_lg12_each_handled_message_is_traced_once_with_who_sent_it(everything):
    everything.set_level(logging.DEBUG, logger=TRACE)
    worker = await started(Worker(), "worker")
    worker.ref.tell(Note("hello"), sender=a_sink("rig"))
    await settle()
    worker.ref.tell(Note("again"), Priority.URGENT)
    await settle()

    assert traced(everything) == [
        "worker <- rig NORMAL: Note(text='hello')",
        "worker <- - URGENT: Note(text='again')",
    ]
    await ended(worker)


async def test_lg12_a_message_handled_inside_a_gated_wait_is_marked_nested(everything):
    everything.set_level(logging.DEBUG, logger=TRACE)
    worker = await started(Worker(), "worker")
    worker.ref.tell(Note("gate"))
    await settle()
    worker.ref.tell(Note("inside"), Priority.URGENT)
    await settle()
    worker.release.set()
    await settle()

    assert traced(everything) == [
        "worker <- - NORMAL: Note(text='gate')",
        "worker <- - URGENT: Note(text='inside') (nested)",
    ]
    await ended(worker)


async def test_lg12_a_message_nothing_uses_is_traced_as_ignored(everything):
    everything.set_level(logging.DEBUG, logger=TRACE)
    worker = await started(Worker(), "worker")
    worker.ref.tell(42, sender=a_sink("rig"))
    await settle()

    assert traced(everything) == ["worker <- rig NORMAL: 42", "worker ignored 42 from rig"]
    await ended(worker)


async def test_lg12_subscriptions_are_traced_and_heartbeats_are_not(everything):
    everything.set_level(logging.DEBUG, logger=TRACE)
    clock = VirtualClock()
    child = Worker()
    parent = Parent((child, "kid"), heartbeat=HeartbeatPolicy(1.0, 0.5))
    spawn(parent, name="rig", clock=clock)
    await clock.advance(0)
    child.ref.tell(Subscribe(a_sink("client")))
    await clock.advance(5.0)

    lines = traced(everything)
    assert "rig/kid <- - NORMAL: Subscribe(subscriber=client)" in lines
    assert not any("Heartbeat" in line for line in lines), lines
    child.ref.tell(Heartbeat(), sender=a_sink("prober"))
    await settle()
    assert not any("Heartbeat" in line for line in traced(everything))
    await ended(parent)


# --- LG13: off costs nothing ---------------------------------------------------------------


class Counted:
    """A message that counts how often it is turned into text."""

    shown = 0

    def __repr__(self):
        Counted.shown += 1
        return "Counted()"


async def test_lg13_with_trace_off_no_trace_record_is_made_and_nothing_is_summarised(everything):
    Counted.shown = 0
    worker = await started(Worker(), "worker")
    worker.ref.tell(Counted())
    worker.ref.tell(Note("used"))
    await settle()
    await ended(worker)

    assert traced(everything) == []
    assert Counted.shown == 0

    everything.set_level(logging.DEBUG, logger=TRACE)  # the same, traced: it was the setting
    again = await started(Worker(), "again")
    again.ref.tell(Counted())
    await settle()
    await ended(again)
    assert Counted.shown > 0

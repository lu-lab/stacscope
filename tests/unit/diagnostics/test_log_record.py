"""LG1–LG6 -- what a record carries, and how it reaches the file.

A log call on the engine's loop only puts the record on a queue; a thread
writes it. Each record is stamped, when the call is made, with the address of
the actor it came from and with the host's monotonic clock, so lines from
different processes can be lined up with each other and with frames.
"""

import asyncio
import logging
import re
import subprocess
import sys
import threading
import time

import pytest

from stacscope.core.actors import Actor, Priority, spawn
from stacscope.core.diagnostics import NO_ADDRESS, LogWriter, start_logging

log = logging.getLogger("tests.diagnostics")


class Kept(logging.Handler):
    """Keeps what the writer hands it."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class Held(Kept):
    """Keeps what it is handed, but not until ``release`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.release = threading.Event()
        self.entered = threading.Event()

    def emit(self, record: logging.LogRecord) -> None:
        self.entered.set()
        self.release.wait(5.0)
        super().emit(record)


@pytest.fixture
def kept():
    handler = Kept()
    writer = LogWriter([handler])
    try:
        yield handler, writer
    finally:
        writer.stop()


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


def addresses(handler: Kept) -> dict[str, str]:
    return {r.getMessage(): r.address for r in handler.records if r.name == log.name}


# --- LG1: the address of the actor it was logged from -------------------------------


async def _from_a_task() -> None:
    log.info("task")


class Speaker(Actor):
    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()

    async def handle(self, msg):
        match msg:
            case "handler":
                log.info("handler")
            case "task":
                await asyncio.create_task(_from_a_task())
            case "thread":
                await asyncio.to_thread(log.info, "thread")
            case "gate":
                await self.gated(self.release.wait())
            case "nested":
                log.info("nested")
            case _:
                await super().handle(msg)


async def test_lg1_a_record_carries_the_address_of_the_actor_it_was_logged_from(kept):
    handler, writer = kept
    speaker = Speaker()
    ref = spawn(speaker, name="speaker")
    await speaker.started.wait()

    for msg in ("handler", "task", "thread"):
        ref.tell(msg)
    await settle()
    for _ in range(200):  # the thread's call takes real time
        if "thread" in addresses(handler):
            break
        await asyncio.sleep(0.01)
    ref.tell("gate")
    await settle()
    ref.tell("nested", Priority.URGENT)  # handled inside the gated wait
    await settle()
    speaker.release.set()
    await asyncio.sleep(0.05)
    log.info("outside")
    speaker.stop()
    await speaker.stopped.wait()
    writer.stop()

    assert addresses(handler) == {
        "handler": "speaker",
        "task": "speaker",
        "thread": "speaker",
        "nested": "speaker",
        "outside": NO_ADDRESS,
    }
    assert NO_ADDRESS == "-"


async def test_lg1_a_child_is_stamped_with_its_whole_address(kept):
    handler, writer = kept

    class Parent(Actor):
        async def setup(self):
            self.child = self.spawn_child(Speaker(), name="speaker")

    parent = Parent()
    spawn(parent, name="rig")
    await parent.started.wait()
    parent.child.tell("handler")
    await settle()
    parent.stop()
    await parent.stopped.wait()
    writer.stop()

    assert addresses(handler)["handler"] == "rig/speaker"


# --- LG2: both clocks, read when the call is made ------------------------------------


def test_lg2_both_clocks_are_read_when_the_call_is_made_not_when_written():
    held = Held()
    writer = LogWriter([held])
    try:
        before_mono, before_wall = time.monotonic_ns(), time.time_ns()
        log.info("stamped")
        after_mono, after_wall = time.monotonic_ns(), time.time_ns()
        assert held.entered.wait(5.0)
        time.sleep(0.05)  # the line is written well after the call
        held.release.set()
    finally:
        writer.stop()

    (record,) = [r for r in held.records if r.name == log.name]
    assert before_mono <= record.monotonic_ns <= after_mono
    # ``created`` is a float of seconds, so compared to the microsecond.
    assert before_wall / 1e9 - 1e-6 <= record.created <= after_wall / 1e9 + 1e-6
    assert time.monotonic_ns() - record.monotonic_ns >= 50_000_000


# --- LG3: one line per record ---------------------------------------------------------

LINE = re.compile(
    r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3} +\d+ +(DEBUG|INFO|WARNING|ERROR|CRITICAL) +\S+ +\S+: "
)


def test_lg3_each_record_starts_one_line_and_what_follows_is_indented(tmp_path):
    path = tmp_path / "run" / "engine.log"
    writer = start_logging(path)
    try:
        log.info("first")
        log.warning("two\nlines")
        try:
            raise RuntimeError("the error")
        except RuntimeError:
            log.exception("failed")
        log.info("last")
    finally:
        writer.stop()

    lines = path.read_text(encoding="utf-8").splitlines()
    starts = [line for line in lines if LINE.match(line)]
    assert [s.split(": ", 1)[1] for s in starts] == ["first", "two", "failed", "last"]
    for line in lines:
        assert LINE.match(line) or line.startswith("    "), line
    assert any("RuntimeError: the error" in line for line in lines)
    assert "    lines" in lines
    first = starts[0].split()
    assert first[3] == "INFO" and first[4] == NO_ADDRESS and first[5] == "tests.diagnostics:"
    assert int(first[2]) > 0  # monotonic ns, as frames' host time is


def test_lg3_a_record_logged_before_the_folder_exists_still_lands(tmp_path):
    path = tmp_path / "a" / "b" / "engine.log"
    writer = start_logging(path)
    log.info("made")
    writer.stop()
    assert "made" in path.read_text(encoding="utf-8")


def test_lg3_a_second_run_appends(tmp_path):
    path = tmp_path / "engine.log"
    for word in ("one", "two"):
        writer = start_logging(path)
        log.info(word)
        writer.stop()
    text = path.read_text(encoding="utf-8")
    assert text.index("one") < text.index("two")


# --- LG4: a log call never waits on the file ------------------------------------------


async def test_lg4_a_log_call_returns_while_the_writer_is_blocked():
    held = Held()
    writer = LogWriter([held])
    try:
        log.info("blocks the writer")
        assert held.entered.wait(5.0)
        started = time.perf_counter()
        for n in range(100):
            log.info("queued %d", n)
        took = time.perf_counter() - started
        assert len(held.records) == 0  # nothing has been written yet
        held.release.set()
    finally:
        writer.stop()
    assert took < 0.05
    assert [r.getMessage() for r in held.records][-1] == "queued 99"


# --- LG5: stopping flushes --------------------------------------------------------------


def test_lg5_stopping_writes_every_queued_record_before_it_returns(tmp_path):
    path = tmp_path / "engine.log"
    writer = start_logging(path)
    for n in range(2000):
        log.info("record %d", n)
    writer.stop()
    text = path.read_text(encoding="utf-8")
    assert "record 0\n" in text and "record 1999\n" in text
    assert sum(1 for line in text.splitlines() if LINE.match(line)) == 2000


def test_lg5_stopping_puts_back_what_it_changed(tmp_path):
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    writer = start_logging(tmp_path / "engine.log", level="WARNING", levels={"tests.x": "DEBUG"})
    assert logging.getLogger("tests.x").level == logging.DEBUG
    writer.stop()
    assert root.handlers == handlers and root.level == level
    assert logging.getLogger("tests.x").level == logging.NOTSET


def test_lg5_levels_apply_to_the_file(tmp_path):
    path = tmp_path / "engine.log"
    writer = start_logging(path, level="WARNING", levels={"tests.loud": "DEBUG"})
    log.info("dropped")
    log.warning("kept")
    logging.getLogger("tests.loud").debug("let through")
    writer.stop()
    text = path.read_text(encoding="utf-8")
    assert "dropped" not in text and "kept" in text and "let through" in text


# --- LG6: importing stacscope configures nothing ----------------------------------------

_IMPORT_EVERYTHING = """
import importlib, logging, pkgutil, sys
import stacscope
skip = ("stacscope.adapters.dcam", "stacscope.adapters.ueye",
        "stacscope.adapters.nidaqmx", "stacscope.monitor")
for info in pkgutil.walk_packages(stacscope.__path__, "stacscope."):
    if not info.name.startswith(skip) and not info.name.endswith("__main__"):
        importlib.import_module(info.name)
loggers = [l for l in logging.root.manager.loggerDict.values() if isinstance(l, logging.Logger)]
assert not logging.root.handlers, logging.root.handlers
assert logging.root.level == logging.WARNING, logging.root.level
for l in loggers:
    assert not l.handlers, (l.name, l.handlers)
    assert l.level == logging.NOTSET, (l.name, l.level)
print("clean", len(loggers))
"""


def test_lg6_importing_stacscope_adds_no_handler_and_sets_no_level():
    done = subprocess.run(
        [sys.executable, "-c", _IMPORT_EVERYTHING], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith("clean")

"""LG14–LG18 -- a device in a process of its own keeps its own log.

Each process writes its own file into the run's folder, named by its
address, so a child that crashes keeps its log up to the crash, and
faulthandler's report of a fatal error lands in the same file. The folder,
the level and the trace reach the child as arguments when it is launched.

Real-clock tests: every wait has a deadline, and the host fixture kills
whatever is left.
"""

import asyncio
import socket
import subprocess
import sys
from functools import partial

import pytest

from process_support import PATIENT_HEARTBEAT, until

from stacscope.adapters.simulated import Fail, FaultyDevice
from stacscope.core.actors import Actor, ChildExited, ask, spawn
from stacscope.core.diagnostics import LogSettings, log_file, start_logging
from stacscope.core.protocol import DeviceReady, StartDevice, StopDevice
from stacscope.core.transport import ProcessHost

pytestmark = pytest.mark.timeout(30)


class Parent(Actor):
    def __init__(self) -> None:
        super().__init__()
        self.exits: list[ChildExited] = []

    async def handle(self, msg):
        if isinstance(msg, ChildExited):
            self.exits.append(msg)
        else:
            await super().handle(msg)


def records(path):
    """Each record's address and message, from the first line of each."""
    found = []
    if not path.exists():
        return found
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.split(maxsplit=5)
        if len(parts) == 6 and parts[0][:4].isdigit():
            found.append((parts[4], parts[5].split(": ", 1)[1]))
    return found


def text(path):
    return path.read_text(encoding="utf-8") if path.exists() else ""


@pytest.fixture
async def run(tmp_path):
    """The engine's side: its own log, a host whose children log beside it,
    and a parent for them."""
    folder = tmp_path / "logs" / "run"
    writer = start_logging(folder / "engine.log")
    host = ProcessHost(connect_timeout=15.0, log=LogSettings(folder))
    await host.start()
    parent = Parent()
    spawn(parent, name="engine")
    await asyncio.sleep(0)
    try:
        yield folder, host, parent
    finally:
        await host.close()
        parent.stop()
        await parent.stopped.wait()
        writer.stop()


# --- LG14: one file per process, named by its address ----------------------------------


def test_lg14_a_childs_file_is_named_by_its_address(tmp_path):
    assert log_file(tmp_path, "coordinator/camera") == tmp_path / "coordinator.camera.log"


async def test_lg14_a_child_writes_its_own_file_and_the_engine_its_own(run):
    folder, host, parent = run
    # Stopping itself, so its exit is reported: a host's close is a
    # deliberate shutdown, which reports none.
    device = await host.launch(
        parent, name="camera", factory=partial(FaultyDevice, Fail.QUIT, on="StopDevice")
    )
    assert await ask(device, StartDevice("fish", 1), timeout=10) == DeviceReady()
    device.tell(StopDevice())
    assert await until(lambda: parent.exits, deadline=10)
    assert parent.exits[0].error is None

    child = folder / "engine.camera.log"
    assert await until(lambda: ("engine/camera", "engine/camera started") in records(child))
    assert ("engine/camera", "engine/camera stopped") in records(child)
    engine = records(folder / "engine.log")
    assert ("engine", "engine: child engine/camera stopped") in engine
    assert not any(address == "engine/camera" for address, _ in engine)


# --- LG15: a child's error, with its traceback, in its own file ---------------------------


async def test_lg15_a_child_that_dies_of_an_error_has_the_traceback_in_its_file(run):
    folder, host, parent = run
    device = await host.launch(
        parent, name="camera", factory=partial(FaultyDevice, Fail.RAISE), heartbeat=PATIENT_HEARTBEAT
    )
    device.tell(StartDevice("fish", 1))
    assert await until(lambda: parent.exits, deadline=10)

    child = folder / "engine.camera.log"
    assert await until(lambda: "Traceback" in text(child))
    assert (
        "engine/camera",
        "engine/camera failed: RuntimeError('the driver reported an unrecoverable error')",
    ) in records(child)
    assert "    RuntimeError: the driver reported an unrecoverable error" in text(child)


# --- LG16: faulthandler writes to the process's file --------------------------------------


async def test_lg16_a_fatal_error_in_a_child_is_reported_in_its_file(run):
    folder, host, parent = run
    device = await host.launch(
        parent, name="camera", factory=partial(FaultyDevice, Fail.SIGNAL), heartbeat=PATIENT_HEARTBEAT
    )
    device.tell(StartDevice("fish", 1))

    child = folder / "engine.camera.log"
    assert await until(lambda: "Fatal Python error" in text(child), deadline=10)
    assert ("engine/camera", "engine/camera started") in records(child)


# --- LG17: a relaunched device adds to its file -------------------------------------------


async def test_lg17_a_relaunched_device_appends_to_the_same_file(run):
    folder, host, parent = run
    first = await host.launch(parent, name="camera", factory=partial(FaultyDevice, Fail.QUIT))
    first.tell(StartDevice("fish", 1))
    assert await until(lambda: parent.exits, deadline=10)
    await host.launch(parent, name="camera", factory=FaultyDevice)

    child = folder / "engine.camera.log"
    started = ("engine/camera", "engine/camera started")
    assert await until(lambda: records(child).count(started) == 2)
    assert ("engine/camera", "engine/camera stopped") in records(child)


# --- LG18: the settings reach the child ---------------------------------------------------


async def test_lg18_the_level_and_the_trace_reach_the_child(tmp_path):
    folder = tmp_path / "run"
    settings = LogSettings(folder, level="WARNING", levels={"stacscope.core.actors": "INFO"}, trace=True)
    host = ProcessHost(connect_timeout=15.0, log=settings)
    await host.start()
    parent = Parent()
    spawn(parent, name="engine")
    try:
        device = await host.launch(parent, name="camera", factory=FaultyDevice)
        assert await ask(device, StartDevice("fish", 1), timeout=10) == DeviceReady()
    finally:
        await host.close()
        parent.stop()
        await parent.stopped.wait()

    child = folder / "engine.camera.log"
    assert await until(lambda: "engine/camera stopped" in text(child))
    messages = [message for _, message in records(child)]
    assert "engine/camera started" in messages  # the runtime's logger, raised to INFO
    assert not any(m.startswith("process ") for m in messages)  # the child's own INFO, below WARNING
    assert any(m.startswith("engine/camera <- ") and "StartDevice(" in m for m in messages)


async def test_lg18_by_default_a_child_says_which_process_it_is(run):
    folder, host, parent = run
    await host.launch(parent, name="camera", factory=FaultyDevice)
    await host.close()

    child = folder / "engine.camera.log"
    assert await until(lambda: "engine/camera stopped" in text(child))
    [said] = [m for a, m in records(child) if m.startswith("process ")]
    assert said.startswith("process ") and " for engine/camera, Python 3.14" in said


def test_lg18_the_settings_cross_as_arguments_and_back():
    settings = LogSettings("some/folder", level="DEBUG", levels={"a": "ERROR", "b.c": "INFO"}, trace=True)
    assert LogSettings.from_arguments(settings.arguments()) == settings
    assert LogSettings.from_arguments([]) is None


def test_lg18_a_child_that_cannot_reach_the_engine_says_so_in_its_file(tmp_path):
    with socket.socket() as probe:  # a port nothing is listening on
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    folder = tmp_path / "run"
    done = subprocess.run(
        [
            sys.executable, "-m", "stacscope.core.transport.child",
            f"127.0.0.1:{port}", "token", "engine/camera",
            *LogSettings(folder).arguments(),
        ],
        capture_output=True, text=True, timeout=60,
    )
    assert done.returncode == 10  # UNREACHABLE
    assert f"no engine at 127.0.0.1:{port}" in done.stderr
    assert any(
        address == "-" and message.startswith(f"no engine at 127.0.0.1:{port}")
        for address, message in records(folder / "engine.camera.log")
    )


# --- LG21: a frame the child cannot deliver is in its file ---------------------------------


async def test_lg21_a_frame_the_child_cannot_deliver_is_logged_in_its_file(run):
    """A child's side of the link used to drop such a frame in silence. Sent
    here through the host's end of the link, to an address nobody holds."""
    folder, host, parent = run
    device = await host.launch(parent, name="camera", factory=FaultyDevice)
    host._children["camera"].connection.peer.ref_to("engine/camera/ghost").tell(StartDevice("fish", 1))
    assert await ask(device, StartDevice("fish", 1), timeout=10) == DeviceReady()  # the link carries on

    child = folder / "engine.camera.log"
    assert await until(lambda: "ghost" in text(child), deadline=10)
    [line] = [line for line in text(child).splitlines() if "ghost" in line]
    assert " ERROR " in line and "link engine/camera: " in line
    assert not hasattr(host, "errors")  # the engine's side logs too, and keeps no list

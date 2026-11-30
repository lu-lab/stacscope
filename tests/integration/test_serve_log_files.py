"""LG27, LG28 -- ``stacscope serve`` writes its run's log.

Each run writes into a folder of its own under the rig file's
``[logging] directory``: the engine's ``engine.log``, and a file for each
device in a process of its own. The console shows ``serve``'s own lines and
anything at WARNING or above; the file has those too, and the rest at the
level asked for.

A real ``stacscope serve``, stopped by a real Ctrl-C (``ctrl_c_support``), so
the log is closed as an operator's run closes it. On the real clock; each
wait has a deadline.
"""

import asyncio
import contextlib
import logging
import re
import socket
import uuid
from pathlib import Path

import pytest

from stacscope.app import parse_config
from stacscope.app import serve as serve_module
from stacscope.app.serve import Engine
from stacscope.client import Client

from ctrl_c_support import Serve
from gateway_support import DEADLINE, rig_text

pytestmark = pytest.mark.timeout(90)

RUN_FOLDER = re.compile(r"\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d")


def rig(tmp_path: Path, *, port: int = 0, logging_table: str = "") -> Path:
    """A simulated source, and a camera in a process of its own; the log
    under ``tmp_path / "logs"``."""
    path = tmp_path / "rig.toml"
    path.write_text(
        f"""
[source]
kind = "simulated"
rate = 1000.0
buffer_samples = 1000
ready_timeout = 2.0
stop_timeout = {DEADLINE}
ao = {{ etl = "Dev1/ao0" }}
do = {{ cam_trigger = "Dev1/port0/line0" }}

[devices.cam]
kind = "simulated_free_running_camera"
placement = "process"
ready_timeout = {DEADLINE}
stop_timeout = {DEADLINE}
buffer_name = "lg{uuid.uuid4().hex[:12]}"
shape = [4, 8]
n_slots = 16

[gateway]
port = {port}

[logging]
directory = '{(tmp_path / "logs").as_posix()}'
{logging_table}
""",
        encoding="utf-8",
    )
    return path


def served(tmp_path: Path, *options: str, logging_table: str = "") -> tuple[Path, list[str]]:
    """Runs ``stacscope serve`` until it listens, asks the camera for its
    properties (so a message is handled in its process too), then presses
    Ctrl-C. Returns the run's folder and what the console showed."""
    with Serve(rig(tmp_path, logging_table=logging_table), *options) as serve:
        with Client(serve.url(DEADLINE * 3)) as client:
            client.properties("cam")
        serve.press()
        assert serve.wait(DEADLINE * 3) == 0, "\n".join(serve.output)
    [folder] = (tmp_path / "logs").iterdir()
    return folder, serve.output


def lines(path: Path) -> list[str]:
    """Each record's first line, without its two times."""
    return [
        line.split(maxsplit=3)[3]
        for line in path.read_text(encoding="utf-8").splitlines()
        if line[:4].isdigit()
    ]


def test_lg27_serve_writes_the_engines_log_and_each_devices_into_a_folder_of_its_own(tmp_path):
    folder, _ = served(tmp_path)

    assert RUN_FOLDER.fullmatch(folder.name), folder.name
    engine = lines(folder / "engine.log")
    assert any(re.fullmatch(r"INFO +- +stacscope\.app\.serve: listening on ws://\S+", line) for line in engine)
    assert any(line.endswith("coordinator started") for line in engine)
    assert any("stacscope.app.serve: closing the rig" in line for line in engine)
    [device] = [path for path in folder.iterdir() if path.name != "engine.log"]
    assert device.name.endswith("cam.log")
    assert any("cam started" in line for line in lines(device))


def test_lg28_the_console_shows_serves_own_lines_and_not_the_rest(tmp_path):
    _, console = served(tmp_path)

    assert any(line.startswith("listening on ws://") for line in console), console
    assert "closing the rig" in console
    assert not [line for line in console if "started" in line or "stopped" in line]


def test_lg27_log_level_and_trace_given_to_serve_override_the_file_in_every_process(tmp_path):
    """At WARNING the actors' INFO lines are left out, but ``serve``'s own
    are kept (LG28); the trace reaches the device's process too."""
    folder, _ = served(tmp_path, "--log-level", "WARNING", "--trace", logging_table='level = "DEBUG"\ntrace = false')

    engine = lines(folder / "engine.log")
    assert any("stacscope.app.serve: listening on" in line for line in engine)
    assert not any(line.startswith("INFO") and "stacscope.app.serve" not in line for line in engine)
    assert any(line.startswith("DEBUG") and "stacscope.messages" in line for line in engine)
    [device] = [path for path in folder.iterdir() if path.name != "engine.log"]
    assert any("stacscope.messages" in line for line in lines(device))


def test_lg28_an_error_that_stops_serve_is_in_its_log(tmp_path):
    """A port already taken stops ``serve`` before it listens: the operator
    reads why on the console, and the run's log keeps it."""
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        with Serve(rig(tmp_path, port=taken.getsockname()[1])) as serve:
            code = serve.wait(DEADLINE * 3)

    assert code == 1, "\n".join(serve.output)
    [folder] = (tmp_path / "logs").iterdir()
    text = (folder / "engine.log").read_text(encoding="utf-8")
    assert re.search(r"ERROR +- +stacscope\.app\.serve: .*", text), text
    assert "OSError" in text
    # Shown once, as the log's record (indented), not again by Python.
    assert not [line for line in serve.output if line.startswith("Traceback")], serve.output


async def test_lg28_a_gateway_that_does_not_close_in_time_is_a_warning(monkeypatch, caplog):
    monkeypatch.setattr(serve_module, "CLOSE_TIMEOUT", 0.1)
    engine = Engine(parse_config(rig_text(uuid.uuid4().hex[:12]) + "\n[gateway]\nport = 0\n"), say=lambda _: None)
    task = asyncio.create_task(engine.run())
    await asyncio.wait_for(engine.ready.wait(), DEADLINE)
    gateway = engine.gateway
    stop = gateway.stop
    gateway.stop = lambda: None  # a gateway stuck closing
    try:
        with caplog.at_level(logging.WARNING, logger="stacscope.app.serve"):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait_for(task, DEADLINE)
    finally:
        stop()
        await asyncio.wait_for(gateway.stopped.wait(), DEADLINE)

    assert [r.getMessage() for r in caplog.records if r.name == "stacscope.app.serve"] == [
        "the gateway did not close in time"
    ]

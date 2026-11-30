"""LG27, LG28 -- how ``stacscope serve`` logs, short of running it.

Each run of ``serve`` writes into a folder of its own, named by when it
started. Its console shows what an operator must see: its own lines, and
anything at WARNING or above; the rest is in the file. ``--log-level`` and
``--trace`` override the rig file for one run. Running it for real is
``tests/integration/test_serve_log_files.py``.
"""

import contextvars
import io
import logging
from datetime import datetime
from types import SimpleNamespace

import pytest

from stacscope.app import cli
from stacscope.app.config import LoggingConfig
from stacscope.app.serve import console, run_folder
from stacscope.core.actors.ref import current_sender
from stacscope.core.diagnostics import LogWriter

SOURCE = """
[source]
kind = "simulated"
rate = 1000.0
buffer_samples = 1000
ready_timeout = 2.0
ao = { etl = "Dev1/ao0" }
do = { line = "Dev1/port0/line0" }
"""

STARTED = datetime(2026, 11, 30, 14, 3, 22)


# --- LG27: one folder per run ------------------------------------------------------


def test_lg27_a_run_writes_into_a_folder_named_by_when_it_started(tmp_path):
    folder = run_folder(tmp_path / "logs", STARTED)

    assert folder == tmp_path / "logs" / "2026-11-30_14-03-22"
    assert folder.is_dir()


def test_lg27_two_runs_started_in_the_same_second_keep_their_own_folders(tmp_path):
    first = run_folder(tmp_path, STARTED)
    second = run_folder(tmp_path, STARTED)

    assert first != second
    assert second.name.startswith(first.name)
    assert second.is_dir()


# --- LG27: the command line overrides the file -------------------------------------


@pytest.fixture
def served(monkeypatch, tmp_path):
    """Runs ``stacscope serve`` with ``rig`` as its config, as far as the
    engine; returns the config the engine would have been given."""
    import stacscope.app.serve

    given = []
    monkeypatch.setattr(stacscope.app.serve, "run", lambda config: given.append(config) or 0)

    def serve(rig: str, *options: str) -> LoggingConfig:
        path = tmp_path / "rig.toml"
        path.write_text(SOURCE + rig, encoding="utf-8")
        assert cli.main(["serve", "--config", str(path), *options]) == 0
        return given[-1].logging

    return serve


def test_lg27_without_options_serve_logs_as_the_file_says(served):
    assert served('\n[logging]\nlevel = "WARNING"\ntrace = true\n') == LoggingConfig(level="WARNING", trace=True)


def test_lg27_log_level_and_trace_override_the_file(served):
    logging_ = served('\n[logging]\nlevel = "WARNING"\n', "--log-level", "debug", "--trace")

    assert (logging_.level, logging_.trace) == ("DEBUG", True)


def test_lg27_no_trace_turns_off_a_trace_the_file_asks_for(served):
    assert served("\n[logging]\ntrace = true\n", "--no-trace").trace is False


def test_lg27_a_level_that_is_not_one_is_refused(served, capsys):
    with pytest.raises(SystemExit) as exited:
        served("", "--log-level", "LOUD")

    assert exited.value.code == cli.MISTAKE
    assert "--log-level" in capsys.readouterr().err


# --- LG28: the console ----------------------------------------------------------


def logged(*calls) -> tuple[str, str]:
    """What the console shows of the records ``calls`` log: (stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    writer = LogWriter(console(out, err), level=logging.DEBUG)
    try:
        for call in calls:
            call()
    finally:
        writer.stop()
    return out.getvalue(), err.getvalue()


def test_lg28_serves_own_lines_are_shown_as_they_are_said():
    out, err = logged(lambda: logging.getLogger("stacscope.app.serve").info("listening on ws://127.0.0.1:8765"))

    assert out == "listening on ws://127.0.0.1:8765\n"
    assert err == ""


def test_lg28_what_is_below_warning_stays_out_of_the_console():
    out, err = logged(
        lambda: logging.getLogger("stacscope.core.actors").info("coordinator started"),
        lambda: logging.getLogger("stacscope.messages").debug("coordinator <- GetStatus()"),
    )

    assert (out, err) == ("", "")


def test_lg28_a_warning_or_worse_is_shown_with_its_level_and_where_it_came_from():
    def fail() -> None:
        try:
            raise ValueError("the driver said no")
        except ValueError:
            logging.getLogger("stacscope.adapters.dcam").exception("the camera could not open")

    out, err = logged(lambda: logging.getLogger("websockets").warning("a slow client"), fail)

    assert out == ""
    first, second, *rest = err.splitlines()
    assert first == "WARNING  -  websockets: a slow client"
    assert second == "ERROR    -  stacscope.adapters.dcam: the camera could not open"
    assert rest and all(line.startswith("    ") for line in rest)
    assert rest[-1].strip() == "ValueError: the driver said no"


def test_lg28_a_warning_from_an_actor_names_it():
    def warn() -> None:
        current_sender.set(SimpleNamespace(address="coordinator/flash"))
        logging.getLogger("stacscope.core.actors").warning("a fault")

    _, err = logged(lambda: contextvars.copy_context().run(warn))

    assert err == "WARNING  coordinator/flash  stacscope.core.actors: a fault\n"


def test_lg28_serves_own_warning_is_shown_as_it_is_said():
    out, err = logged(lambda: logging.getLogger("stacscope.app.serve").warning("the gateway did not close in time"))

    assert (out, err) == ("", "the gateway did not close in time\n")

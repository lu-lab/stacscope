"""LG24 -- an exception nobody caught still reaches the log.

An exception that ends a thread, and one the event loop reports (a callback
that raised, a task whose error nobody retrieved), would otherwise go only to
stderr, which nobody may be reading.
"""

import asyncio
import logging
import threading

import pytest

from stacscope.core.diagnostics import LogWriter


class Kept(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _boom() -> None:
    raise ValueError("nobody caught this")


# pytest's own hook still runs after the log's, and warns of it.
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_lg24_an_exception_that_ends_a_thread_is_logged_with_its_traceback():
    kept = Kept()
    writer = LogWriter([kept])
    try:
        thread = threading.Thread(target=_boom, name="worker")
        thread.start()
        thread.join(5.0)
    finally:
        writer.stop()

    [record] = [r for r in kept.records if r.levelno == logging.ERROR]
    assert "worker" in record.getMessage()
    assert "ValueError: nobody caught this" in record.getMessage() + (record.exc_text or "")


def test_lg24_the_threads_hook_is_put_back_when_logging_stops():
    before = threading.excepthook
    writer = LogWriter([Kept()])
    assert threading.excepthook is not before
    writer.stop()

    assert threading.excepthook is before


async def test_lg24_an_exception_the_event_loop_reports_is_logged():
    kept = Kept()
    writer = LogWriter([kept])
    try:
        asyncio.get_running_loop().call_soon(_boom)
        for _ in range(5):
            await asyncio.sleep(0)
    finally:
        writer.stop()

    [record] = [r for r in kept.records if r.levelno == logging.ERROR]
    assert record.name == "asyncio"
    assert "ValueError: nobody caught this" in record.getMessage() + (record.exc_text or "")

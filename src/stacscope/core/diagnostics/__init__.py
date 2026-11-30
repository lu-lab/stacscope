"""The log: what each STACScope process writes down about itself.

Each process writes one text file, one line per record:

    2026-11-30 14:03:22.123  81234567890123  INFO     rig/camera  stacscope.core.actors: started

That is the wall-clock time, the host's monotonic clock in nanoseconds (the
same clock that stamps each frame's host time, so lines from different
processes, and frames, can be put in order), the level, the actor the record
came from ("-" when it came from outside any actor), the logger's name, and
the message. A traceback, or the rest of a message that runs to several
lines, follows on lines indented by four spaces, so searching for a time or
an address finds the start of every record.

The message trace, one line for every message an actor handles, goes to the
logger "stacscope.messages" at DEBUG, and is off unless asked for.

Importing STACScope sets up nothing; a program that runs it (stacscope serve,
or a device's own process) starts the log with ``start_logging``.
"""

import logging
import logging.handlers
import queue
import time
from collections.abc import Iterable, Mapping
from pathlib import Path

from stacscope.core.actors.ref import current_sender
from stacscope.core.actors.summary import TRACE

__all__ = ["NO_ADDRESS", "TRACE", "LineFormat", "LogWriter", "start_logging"]

NO_ADDRESS = "-"
"""The address of a record logged from outside any actor."""

INDENT = "    "


class _Stamp(logging.Filter):
    """Marks a record with where it came from and when, as it is logged."""

    # On the handler that queues, so it runs in the thread that logs, before
    # the record crosses to the writer: by then both the actor and the time
    # would be the writer's. The actor is the runtime's own `current_sender`,
    # which each actor's task sets and every task, callback and `to_thread`
    # it starts inherits: a Mapped Diagnostic Context that was already there.
    def filter(self, record: logging.LogRecord) -> bool:
        sender = current_sender.get()
        record.address = NO_ADDRESS if sender is None else sender.address
        record.monotonic_ns = time.monotonic_ns()
        return True


class LineFormat(logging.Formatter):
    """A record as the log writes it: one line, the rest indented below."""

    def format(self, record: logging.LogRecord) -> str:
        wall = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.created))
        head = (
            f"{wall}.{int(record.msecs):03d}  {getattr(record, 'monotonic_ns', 0)}  "
            f"{record.levelname:<8} {getattr(record, 'address', NO_ADDRESS)}  {record.name}: "
        )
        # A record that came through the queue has its traceback in its
        # message already (QueueHandler.prepare); one that did not may not.
        text = record.getMessage()
        if record.exc_info:
            text = f"{text}\n{self.formatException(record.exc_info)}"
        if record.stack_info:
            text = f"{text}\n{self.formatStack(record.stack_info)}"
        first, *rest = text.rstrip("\n").split("\n")
        return head + first + "".join(f"\n{INDENT}{line}" for line in rest)


class LogWriter:
    """Sends every record logged in this process to ``handlers``, from a
    thread of its own: a log call only puts the record on a queue, so a slow
    disk never holds up whoever logged.

    ``level`` is the least severe level written; ``levels`` sets it for
    individual loggers by name. The message trace is written only when
    ``trace`` is true. Call ``stop`` to write whatever is still queued, close
    the handlers, and put the loggers back as they were."""

    def __init__(
        self,
        handlers: Iterable[logging.Handler],
        *,
        level: int | str = logging.INFO,
        levels: Mapping[str, int | str] | None = None,
        trace: bool = False,
    ) -> None:
        self._handlers = list(handlers)
        # Unbounded (decided 2026-11-30): a few hundred records a second at
        # most, even tracing, and a bounded queue would have to drop records
        # or block the caller, which is what the queue is here to prevent.
        records: queue.SimpleQueue = queue.SimpleQueue()
        self._queuing = logging.handlers.QueueHandler(records)
        self._queuing.addFilter(_Stamp())
        self._listener = logging.handlers.QueueListener(
            records, *self._handlers, respect_handler_level=True
        )

        root = logging.getLogger()
        settings = {"": level, TRACE: logging.DEBUG if trace else logging.INFO, **(levels or {})}
        self._were = [(logging.getLogger(name or None), logging.getLogger(name or None).level)
                      for name in settings]
        for name, value in settings.items():
            logging.getLogger(name or None).setLevel(value)
        root.addHandler(self._queuing)
        self._listener.start()
        self._stopped = False

    def stop(self) -> None:
        """Write what is queued, then close. Safe to call more than once."""
        if self._stopped:
            return
        self._stopped = True
        logging.getLogger().removeHandler(self._queuing)
        self._listener.stop()  # returns once the queue is written
        for handler in self._handlers:
            handler.close()
        for logger, level in self._were:
            logger.setLevel(level)


def start_logging(
    path: str | Path,
    *,
    level: int | str = logging.INFO,
    levels: Mapping[str, int | str] | None = None,
    trace: bool = False,
) -> LogWriter:
    """Start writing this process's log to the file at ``path``, creating its
    folder if need be and adding to the file if it exists. ``level``,
    ``levels`` and ``trace`` are as for ``LogWriter``. Returns the writer;
    call its ``stop`` before the process ends."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    file = logging.FileHandler(path, mode="a", encoding="utf-8")
    file.setFormatter(LineFormat())
    return LogWriter([file], level=level, levels=levels, trace=trace)

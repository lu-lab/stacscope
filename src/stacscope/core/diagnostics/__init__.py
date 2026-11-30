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

import argparse
import faulthandler
import logging
import logging.handlers
import queue
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from stacscope.core.actors.ref import current_sender
from stacscope.core.actors.summary import TRACE

__all__ = [
    "NO_ADDRESS",
    "TRACE",
    "LineFormat",
    "LogSettings",
    "LogWriter",
    "log_file",
    "start_logging",
]

NO_ADDRESS = "-"
"""The address of a record logged from outside any actor."""

INDENT = "    "

_log = logging.getLogger(__name__)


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
    """A record as the log writes it: one line, the rest indented below.
    ``head`` is what comes before the message; a subclass may change it."""

    def head(self, record: logging.LogRecord) -> str:
        """The times, level, address and logger that start a record's line."""
        wall = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.created))
        return (
            f"{wall}.{int(record.msecs):03d}  {getattr(record, 'monotonic_ns', 0)}  "
            f"{record.levelname:<8} {getattr(record, 'address', NO_ADDRESS)}  {record.name}: "
        )

    def format(self, record: logging.LogRecord) -> str:
        head = self.head(record)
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
    ``trace`` is true. While it runs, an exception that ends a thread is
    logged too; an exception the event loop reports already is, through the
    "asyncio" logger. Call ``stop`` to write whatever is still queued, close
    the handlers, and put the loggers and the thread hook back as they
    were."""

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
        self._faults = None
        self._hook_was = threading.excepthook
        threading.excepthook = self._uncaught

    def report_faults_to(self, path: str | Path) -> None:
        """Have ``faulthandler`` report a fatal error to the file at ``path``
        until this writer stops."""
        # A handle of its own, opened to add: faulthandler writes to the file
        # descriptor directly, from a dying process, and must not share the
        # handler's stream, which the writer thread may be in the middle of.
        self._faults = open(path, "a", encoding="utf-8")  # noqa: SIM115 - closed in stop
        faulthandler.enable(file=self._faults, all_threads=True)

    def _uncaught(self, args: threading.ExceptHookArgs) -> None:
        if args.exc_type is SystemExit:
            return  # how a thread may end on purpose; the default ignores it too
        name = args.thread.name if args.thread is not None else "a thread"
        _log.error(
            "uncaught in thread %s", name, exc_info=(args.exc_type, args.exc_value, args.exc_traceback)
        )
        # A hook someone else installed (pytest's, in a test) still runs. The
        # default would print to stderr what is in the log already.
        if self._hook_was is not threading.__excepthook__:
            self._hook_was(args)

    def stop(self) -> None:
        """Write what is queued, then close. Safe to call more than once."""
        if self._stopped:
            return
        self._stopped = True
        if threading.excepthook == self._uncaught:
            threading.excepthook = self._hook_was
        if self._faults is not None:
            faulthandler.disable()
            self._faults.close()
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
    faults: bool = False,
    handlers: Iterable[logging.Handler] = (),
) -> LogWriter:
    """Start writing this process's log to the file at ``path``, creating its
    folder if need be and adding to the file if it exists. ``level``,
    ``levels`` and ``trace`` are as for ``LogWriter``. With ``faults``, a
    fatal error that kills the process (a crash in a driver) is reported in
    the same file, by ``faulthandler``, until the writer stops. ``handlers``
    are given each record too, after the file, each filtered by its own level
    and filters. Returns the writer; call its ``stop`` before the process
    ends."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    file = logging.FileHandler(path, mode="a", encoding="utf-8")
    file.setFormatter(LineFormat())
    writer = LogWriter([file, *handlers], level=level, levels=levels, trace=trace)
    if faults:
        writer.report_faults_to(path)
    return writer


def log_file(folder: str | Path, address: str) -> Path:
    """Where the process holding the actor at ``address`` writes its log, in
    the run's ``folder``: the address with each ``/`` read as ``.``."""
    return Path(folder) / f"{address.replace('/', '.')}.log"


@dataclass(frozen=True)
class LogSettings:
    """How a process the engine launches is to log: into the run's
    ``folder``, at ``level``, with ``levels`` for individual loggers, and the
    message trace if ``trace``. Plain data, so it can cross to the process on
    its command line (``arguments``, ``from_arguments``)."""

    folder: Path
    level: str = "INFO"
    levels: Mapping[str, str] = field(default_factory=dict)
    trace: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "folder", Path(self.folder))
        object.__setattr__(self, "levels", dict(self.levels))

    def arguments(self) -> list[str]:
        """These settings as command-line arguments."""
        args = ["--log-folder", str(self.folder), "--log-level", self.level]
        for name, level in self.levels.items():
            args += ["--log-level-for", f"{name}={level}"]
        if self.trace:
            args.append("--log-trace")
        return args

    @classmethod
    def from_arguments(cls, argv: Sequence[str]) -> "LogSettings | None":
        """The settings ``arguments`` wrote, or ``None`` if there are none."""
        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument("--log-folder")
        parser.add_argument("--log-level", default="INFO")
        parser.add_argument("--log-level-for", action="append", default=[])
        parser.add_argument("--log-trace", action="store_true")
        parsed = parser.parse_args(argv)
        if parsed.log_folder is None:
            return None
        levels = dict(pair.split("=", 1) for pair in parsed.log_level_for)
        return cls(parsed.log_folder, parsed.log_level, levels, parsed.log_trace)

"""LG26, LG29 -- the rig file's [logging] table.

Where the log goes, how much of it, and whether the message trace is on are
the instrument's own settings, so they live in its rig file beside the rest,
and are checked when it is read. Logging is always on: with no table, the
log goes to logs/ in the working directory, at INFO, with websockets capped
at WARNING.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

from stacscope.app import ConfigError, load_config, parse_config
from stacscope.app.config import LoggingConfig

ROOT = Path(__file__).parents[3]

SOURCE = """
[source]
kind = "simulated"
rate = 1000.0
buffer_samples = 1000
ready_timeout = 2.0
ao = { etl = "Dev1/ao0" }
do = { line = "Dev1/port0/line0" }
"""


def logging_table(table: str) -> LoggingConfig:
    return parse_config(SOURCE + "\n[logging]\n" + table).logging


# --- LG26 -----------------------------------------------------------------------


def test_lg26_without_a_logging_table_the_log_goes_to_logs_at_info():
    assert parse_config(SOURCE).logging == LoggingConfig(
        directory=Path("logs"), level="INFO", levels={"websockets": "WARNING"}, trace=False
    )


def test_lg26_the_logging_table_is_read():
    read = logging_table(
        'directory = "D:/stacscope-logs"\n'
        'level = "debug"\n'
        'levels = { "stacscope.adapters.dcam" = "WARNING" }\n'
        "trace = true\n"
    )

    assert read == LoggingConfig(
        directory=Path("D:/stacscope-logs"),
        level="DEBUG",
        levels={"websockets": "WARNING", "stacscope.adapters.dcam": "WARNING"},
        trace=True,
    )


def test_lg26_websockets_is_capped_unless_the_table_says_otherwise():
    assert logging_table('levels = { websockets = "INFO" }').levels == {"websockets": "INFO"}


@pytest.mark.parametrize(
    ("table", "where"),
    [
        ('folder = "logs"', "logging: unknown key folder"),
        ('directory = ""', "logging.directory"),
        ("directory = 5", "logging.directory"),
        ('level = "LOUD"', "logging.level"),
        ("level = 20", "logging.level"),
        ('levels = "websockets=WARNING"', "logging.levels"),
        ('levels = { websockets = "QUIET" }', "logging.levels.websockets"),
        ('trace = "yes"', "logging.trace"),
    ],
)
def test_lg26_a_mistake_in_the_logging_table_is_found_when_the_file_is_read(table, where):
    with pytest.raises(ConfigError, match=where):
        logging_table(table)


# --- LG29 -----------------------------------------------------------------------


def test_lg29_the_tracked_example_shows_the_logging_table():
    example = ROOT / "config" / "rig.example.toml"

    assert "\n[logging]\n" in example.read_text(encoding="utf-8")
    assert load_config(example).logging == LoggingConfig()


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_lg29_the_log_folder_is_not_tracked():
    ignored = subprocess.run(
        ["git", "check-ignore", "-q", "logs/2026-11-30_14-03-22/engine.log"], cwd=ROOT, check=False
    )

    assert ignored.returncode == 0

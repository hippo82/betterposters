"""Tests for app.logbuf: the bounded ring buffer behind the GUI log view.

Level: unit. Both feeds are exercised through their real interface - a
``logging`` record through the root logger and a ``print()`` through the
installed stdout tee - because the point of the module is that the GUI sees
exactly what an operator tails.
"""

import logging
import sys
from datetime import datetime, timezone

from app import logbuf


def now():
    return datetime.now(timezone.utc)


def test_handler_captures_records(caplog):
    buf = logbuf.LogBuffer()
    h = logbuf.install(buf)
    logging.getLogger("x").warning("boom")
    h.remove()
    assert [e["level"] for e in buf.since(0).entries] == ["WARNING"]


def test_stdout_is_tail_visible_and_still_written(capsys):
    buf = logbuf.LogBuffer()
    h = logbuf.install(buf)
    try:
        # print may write a line in several pieces and without a newline;
        # the tee must hold the fragment until the newline arrives.
        print("partial", end="")
        print(" line")
        print("Summary: updated 1")
    finally:
        h.remove()
    assert "Summary: updated 1" in capsys.readouterr().out
    assert [e["message"] for e in buf.since(0).entries] == [
        "partial line",
        "Summary: updated 1",
    ]


def test_since_filters_by_id_and_level():
    buf = logbuf.LogBuffer(maxlen=2)
    ids = [buf.add("INFO", "a", f"m{i}", now()) for i in range(3)]
    window = buf.since(0)
    assert window.dropped is True and window.limited is False
    assert [e["message"] for e in window.entries] == ["m1", "m2"]
    window = buf.since(ids[2])
    assert window.entries == [] and window.truncated is False

    # the level is case-insensitive and a minimum, not an exact match
    levels = logbuf.LogBuffer()
    levels.add("INFO", "a", "i", now())
    levels.add("WARNING", "a", "w", now())
    levels.add("ERROR", "a", "e", now())
    assert [e["level"] for e in levels.since(0, level="warning").entries] == [
        "WARNING",
        "ERROR",
    ]
    assert [e["level"] for e in levels.since(0, level="Error").entries] == ["ERROR"]
    assert levels.since(0, level="NOPE").entries == []


def test_since_reports_lines_dropped_from_the_ring():
    buf = logbuf.LogBuffer(maxlen=2)
    oldest_retained = buf.add("INFO", "a", "m0", now()) + 1
    buf.add("INFO", "a", "m1", now())
    buf.add("INFO", "a", "m2", now())

    # a cursor at 0 asked for m0, which the ring has already evicted
    window = buf.since(0)

    assert window.dropped is True
    assert window.limited is False
    assert [e["message"] for e in window.entries] == ["m1", "m2"]
    # a cursor sitting on the oldest retained id lost nothing
    assert buf.since(oldest_retained).dropped is False


def test_since_reports_a_page_limit_without_a_ring_drop():
    buf = logbuf.LogBuffer()
    for index in range(3):
        buf.add("INFO", "a", f"n{index}", now())

    window = buf.since(0, limit=2)

    assert window.limited is True
    assert window.dropped is False
    assert window.truncated is True
    assert [e["message"] for e in window.entries] == ["n1", "n2"]


def test_epoch_is_process_scoped_not_per_buffer():
    """Ids restart at 1 per buffer, so only the module epoch can identify it."""
    first, second = logbuf.LogBuffer(), logbuf.LogBuffer()

    assert first.epoch == second.epoch == logbuf.EPOCH
    # the ids themselves are per instance: both hand out 1 for their first line
    assert first.add("INFO", "a", "x", now()) == 1
    assert second.add("INFO", "a", "y", now()) == 1


def test_level_filter_is_a_minimum_not_an_exact_match():
    """An operator asking for WARNING wants ERROR too, not only WARNING."""
    buf = logbuf.LogBuffer()
    for level in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        buf.add(level, "a", level.lower(), now())

    entries = buf.since(0, level="warning").entries

    assert [entry["level"] for entry in entries] == [
        "WARNING",
        "ERROR",
        "CRITICAL",
    ]


def test_tee_does_not_recurse_when_buffer_logs(capsys):
    # A handler that writes to sys.stdout must not feed itself forever: the
    # buffer writes back through the same tee while add() is still running.
    class EchoingBuffer(logbuf.LogBuffer):
        def add(self, level, name, message, created=None):
            if name == "stdout":
                print("inner")
            return super().add(level, name, message, created)

    buf = EchoingBuffer()
    h = logbuf.install(buf)
    try:
        print("outer")
    finally:
        h.remove()
    # The guard suppresses capture, not pass-through: the echo reaches the
    # terminal but is not buffered (and therefore never echoed again).
    assert [e["message"] for e in buf.since(0).entries] == ["outer"]
    out = capsys.readouterr().out
    assert "outer" in out and "inner" in out


def test_logging_from_add_does_not_recurse():
    # The logging path needs the same guard as the tee: add() logging a
    # record re-enters the handler's emit(), which must drop it.
    class LoggingBuffer(logbuf.LogBuffer):
        def add(self, level, name, message, created=None):
            if name != "echo":
                logging.getLogger("buf").warning("echo")
            return super().add(level, name, message, created)

    buf = LoggingBuffer()
    h = logbuf.install(buf)
    try:
        logging.getLogger("x").warning("boom")
    finally:
        h.remove()
    assert [e["message"] for e in buf.since(0).entries] == ["boom"]


def test_add_is_called_without_the_tee_lock():
    # A slow add() must not serialise every print() in the process: probe the
    # installed tee's lock from inside add and record whether it is free.
    class LockProbeBuffer(logbuf.LogBuffer):
        def __init__(self):
            super().__init__()
            self.tee_locked = None

        def add(self, level, name, message, created=None):
            lock = getattr(sys.stdout, "_lock", None)
            if lock is not None:
                acquired = lock.acquire(timeout=0.1)
                self.tee_locked = not acquired
                if acquired:
                    lock.release()
            return super().add(level, name, message, created)

    buf = LockProbeBuffer()
    h = logbuf.install(buf)
    try:
        print("unlocked")
    finally:
        h.remove()
    assert buf.tee_locked is False
    assert [e["message"] for e in buf.since(0).entries] == ["unlocked"]


def test_partial_line_is_flushed_on_remove(capsys):
    buf = logbuf.LogBuffer()
    h = logbuf.install(buf)
    try:
        print("partial", end="")
    finally:
        h.remove()
    assert capsys.readouterr().out == "partial"
    assert [e["message"] for e in buf.since(0).entries] == ["partial"]


def test_stderr_lines_are_filed_as_errors(capsys):
    buf = logbuf.LogBuffer()
    h = logbuf.install(buf)
    try:
        print("traceback: boom", file=sys.stderr)
    finally:
        h.remove()
    assert [e["level"] for e in buf.since(0, level="ERROR").entries] == ["ERROR"]
    assert "traceback: boom" in capsys.readouterr().err


def test_install_twice_returns_the_live_handle(capsys):
    buf = logbuf.LogBuffer()
    first = logbuf.install(buf)
    second = logbuf.install(buf)
    try:
        assert second is first
        print("once")
    finally:
        first.remove()
    # A nested tee would have buffered the line twice.
    assert [e["message"] for e in buf.since(0).entries] == ["once"]
    assert capsys.readouterr().out == "once\n"

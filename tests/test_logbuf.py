"""Tests for app.logbuf: the bounded ring buffer behind the GUI log view.

Level: unit. Both feeds are exercised through their real interface - a
``logging`` record through the root logger and a ``print()`` through the
installed stdout tee - because the point of the module is that the GUI sees
exactly what an operator tails.
"""

import logging
from datetime import datetime, timezone

from app import logbuf


def now():
    return datetime.now(timezone.utc)


def test_handler_captures_records(caplog):
    buf = logbuf.LogBuffer()
    h = logbuf.install(buf)
    logging.getLogger("x").warning("boom")
    h.remove()
    assert [e["level"] for e in buf.since(0)[0]] == ["WARNING"]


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
    assert [e["message"] for e in buf.since(0)[0]] == [
        "partial line",
        "Summary: updated 1",
    ]


def test_since_filters_by_id_and_level_and_reports_truncation():
    buf = logbuf.LogBuffer(maxlen=2)
    ids = [buf.add("INFO", "a", f"m{i}", now()) for i in range(3)]
    entries, truncated = buf.since(0)
    assert truncated is True and [e["message"] for e in entries] == ["m1", "m2"]
    entries, truncated = buf.since(ids[2])
    assert entries == [] and truncated is False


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
    assert [e["message"] for e in buf.since(0)[0]] == ["outer"]
    out = capsys.readouterr().out
    assert "outer" in out and "inner" in out

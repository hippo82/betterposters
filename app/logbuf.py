"""Bounded, thread-safe log ring buffer behind the GUI's log view.

The operator tails two kinds of output: ``logging`` records and the plain
``print()`` lines in ``app/main.py`` (``Update started``, ``Summary: ...``).
``install()`` feeds both into one :class:`LogBuffer`:

* :class:`_LogRecordHandler` captures every record reaching the root logger,
* :class:`_Tee` wraps ``sys.stdout``/``sys.stderr``, writes everything through
  unchanged and appends each completed line as ``INFO`` from ``stdout`` /
  ``stderr``.

Both feeds are best effort: a failure inside the buffer is swallowed so the
application and the terminal keep working.
"""

from __future__ import annotations

import logging
import sys
import threading
from collections import deque
from datetime import datetime, timezone
from types import TracebackType
from typing import Any, TextIO

DEFAULT_MAXLEN = 2000

Entry = dict[str, Any]


def _isoformat(created: datetime | float | int | None) -> str:
    """Render an entry timestamp as ISO-8601 UTC.

    ``None`` means now. A ``logging`` record passes ``record.created`` (epoch
    seconds); a caller may pass an aware ``datetime`` or a naive one, which is
    interpreted as UTC.
    """
    if created is None:
        moment = datetime.now(timezone.utc)
    elif isinstance(created, datetime):
        moment = created
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
    else:
        moment = datetime.fromtimestamp(float(created), timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds")


class LogBuffer:
    """A fixed-size ring of log entries with monotonically increasing ids.

    ``add`` and ``since`` are safe to call from any thread. Entries are plain
    dicts so the HTTP layer can serialise them without conversion.
    """

    def __init__(self, maxlen: int = DEFAULT_MAXLEN) -> None:
        if maxlen < 1:
            raise ValueError("maxlen must be at least 1")
        self._maxlen = maxlen
        self._entries: deque[Entry] = deque(maxlen=maxlen)
        self._next_id = 1
        self._lock = threading.Lock()

    @property
    def maxlen(self) -> int:
        return self._maxlen

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def add(
        self,
        level: str,
        name: str,
        message: str,
        created: datetime | float | int | None = None,
    ) -> int:
        """Append an entry and return its id (1-based, never reused)."""
        timestamp = _isoformat(created)
        with self._lock:
            entry_id = self._next_id
            self._next_id += 1
            self._entries.append(
                {
                    "id": entry_id,
                    "ts": timestamp,
                    "level": level,
                    "name": name,
                    "message": message,
                }
            )
        return entry_id

    def since(
        self,
        after_id: int = 0,
        level: str | None = None,
        limit: int = 500,
    ) -> tuple[list[Entry], bool]:
        """Return the entries newer than ``after_id`` and a truncation flag.

        ``truncated`` is True when ``after_id`` predates the oldest entry still
        retained, i.e. the caller missed entries the ring buffer has dropped.
        With more than ``limit`` matches the newest ``limit`` are returned, so
        the view shows the current tail; raising ``limit`` is the caller's way
        to page further back.
        """
        with self._lock:
            oldest_id = self._entries[0]["id"] if self._entries else None
            entries = [dict(entry) for entry in self._entries if entry["id"] > after_id]

        truncated = oldest_id is not None and after_id < oldest_id
        if level is not None:
            wanted = level.upper()
            entries = [e for e in entries if str(e["level"]).upper() == wanted]
        if limit is not None and len(entries) > limit:
            entries = entries[-limit:] if limit > 0 else []
        return entries, truncated


class _LogRecordHandler(logging.Handler):
    """Route ``logging`` records into a :class:`LogBuffer`."""

    def __init__(self, buffer: LogBuffer) -> None:
        # NOTSET so the logger hierarchy's own level decides what reaches us.
        super().__init__(level=logging.NOTSET)
        self._buffer = buffer

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._buffer.add(
                record.levelname,
                record.name,
                record.getMessage(),
                record.created,
            )
        except Exception:  # noqa: BLE001 - a broken buffer must not break logging
            pass


class _Tee:
    """A ``sys.stdout``/``sys.stderr`` stand-in that mirrors lines to a buffer.

    Every write passes through to the original stream unchanged. Completed
    lines are added to the buffer; an incomplete line is held per stream until
    its newline arrives or :meth:`flush_remainder` is called.

    Re-entrancy: ``add`` may itself write to a tee'd stream (for example a
    logging handler that prints). A per-thread flag marks "already inside this
    tee", so the nested write is passed through without being buffered; that
    breaks the self-feed cycle while keeping the guard thread-local, so another
    thread is never blocked from buffering its own lines.
    """

    def __init__(self, stream: TextIO, buffer: LogBuffer, stream_name: str) -> None:
        self._stream = stream
        self._buffer = buffer
        self._stream_name = stream_name
        self._pending = ""
        self._lock = threading.Lock()
        self._local = threading.local()

    def write(self, text: str) -> int:
        if getattr(self._local, "active", False):
            # Called from inside LogBuffer.add on this thread: mirror only.
            return self._stream.write(text)

        self._local.active = True
        try:
            written = self._stream.write(text)
            try:
                with self._lock:
                    self._buffer_text(text)
            except Exception:  # noqa: BLE001 - the buffer must never break print()
                pass
            return written
        finally:
            self._local.active = False

    def _buffer_text(self, text: str) -> None:
        data = self._pending + text
        *lines, self._pending = data.split("\n")
        for line in lines:
            self._buffer.add("INFO", self._stream_name, line.removesuffix("\r"), None)

    def flush_remainder(self) -> None:
        """Buffer a trailing line that never received its newline."""
        with self._lock:
            pending, self._pending = self._pending, ""
        if not pending:
            return
        try:
            self._buffer.add(
                "INFO", self._stream_name, pending.removesuffix("\r"), None
            )
        except Exception:  # noqa: BLE001 - removal must not raise either
            pass

    def flush(self) -> None:
        self._stream.flush()

    def isatty(self) -> bool:
        return self._stream.isatty()

    def fileno(self) -> int:
        return self._stream.fileno()

    def writable(self) -> bool:
        return True

    def __getattr__(self, name: str) -> Any:
        # encoding, errors, closed, line_buffering, name and friends.
        return getattr(self._stream, name)


class InstallHandle:
    """The removable result of :func:`install`."""

    def __init__(
        self,
        handler: _LogRecordHandler,
        stdout_tee: _Tee,
        stderr_tee: _Tee,
    ) -> None:
        self._handler = handler
        self._stdout_tee = stdout_tee
        self._stderr_tee = stderr_tee
        self._removed = False
        self._lock = threading.Lock()

    def remove(self) -> None:
        """Restore the streams and detach the handler; safe to call twice."""
        with self._lock:
            if self._removed:
                return
            self._removed = True

        logging.getLogger().removeHandler(self._handler)
        self._handler.close()
        # Only restore a stream that is still ours: a later install (or the
        # test framework) may already have replaced it.
        if sys.stdout is self._stdout_tee:
            sys.stdout = self._stdout_tee._stream
        if sys.stderr is self._stderr_tee:
            sys.stderr = self._stderr_tee._stream
        self._stdout_tee.flush_remainder()
        self._stderr_tee.flush_remainder()

    def __enter__(self) -> InstallHandle:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.remove()


def install(buffer: LogBuffer) -> InstallHandle:
    """Capture root-logger records and stdout/stderr lines into ``buffer``."""
    handler = _LogRecordHandler(buffer)
    logging.getLogger().addHandler(handler)

    stdout_tee = _Tee(sys.stdout, buffer, "stdout")
    stderr_tee = _Tee(sys.stderr, buffer, "stderr")
    sys.stdout = stdout_tee
    sys.stderr = stderr_tee

    return InstallHandle(handler, stdout_tee, stderr_tee)

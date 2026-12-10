"""Bounded, thread-safe log ring buffer behind the GUI's log view.

The operator tails two kinds of output: ``logging`` records and the plain
``print()`` lines in ``app/main.py`` (``Update started``, ``Summary: ...``).
``install()`` feeds both into one :class:`LogBuffer`:

* :class:`_LogRecordHandler` captures every record reaching the root logger,
* :class:`_Tee` wraps ``sys.stdout``/``sys.stderr``, writes everything through
  unchanged and appends each completed line from ``stdout`` as ``INFO`` and
  from ``stderr`` as ``ERROR`` (so a warning/error filter keeps tracebacks).

Both feeds are best effort: a failure inside the buffer is swallowed so the
application and the terminal keep working.
"""

from __future__ import annotations

import logging
import sys
import threading
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from types import TracebackType
from typing import Any, TextIO

DEFAULT_MAXLEN = 2000
# A stream that never emits a newline must not grow without bound. On overflow
# the oldest half of the partial line is dropped (see _Tee._buffer_text).
MAX_PENDING_CHARS = 64 * 1024

Entry = dict[str, Any]

# Severity order for the ``level`` query parameter. The filter is a *minimum*,
# not an exact match: ``level="WARNING"`` returns WARNING, ERROR and CRITICAL.
LEVEL_RANK: dict[str, int] = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}
# An entry whose level is outside that hierarchy (a custom logging level, or a
# name a caller invented) is treated as informational rather than hidden.
_FALLBACK_RANK = logging.INFO

# Identifies this process's ring. Entry ids restart at 1 when the container
# restarts, so a client must compare the epoch before trusting a cursor: an id
# it read from a previous process means nothing to this one. Created once per
# process, at import, and never mutated.
EPOCH = uuid.uuid4().hex


@dataclass(frozen=True)
class LogWindow:
    """One page of the ring plus the reason it may not be the whole tail.

    ``dropped``: the caller's cursor is older than the oldest retained entry,
    so lines were lost from the ring itself. ``limited``: more matches were
    pending than the page limit, so only the newest ``limit`` are here.
    ``truncated`` is the single flag the SPA reads ("replace the tail"); it is
    true for either reason and is kept as a derived property so the two causes
    cannot drift apart.
    """

    entries: list[Entry]
    dropped: bool
    limited: bool

    @property
    def truncated(self) -> bool:
        return self.dropped or self.limited


# install() is process-wide: a second call returns the live handle rather than
# nesting a second tee chain (which would buffer every line twice).
_LIVE_LOCK = threading.Lock()
_live_handle: InstallHandle | None = None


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

    @property
    def epoch(self) -> str:
        """The process-wide epoch; identical for every buffer in this process."""
        return EPOCH

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    @property
    def oldest_id(self) -> int | None:
        """Id of the oldest retained entry, or ``None`` when the buffer is empty.

        A client whose cursor fell out of the ring resets to this id instead of
        to 0, so it does not re-request ids that are no longer retained.
        """
        with self._lock:
            return self._entries[0]["id"] if self._entries else None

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
    ) -> LogWindow:
        """Return the entries newer than ``after_id`` and why the page is short.

        ``level`` is a **minimum severity**, not an exact match: ``"WARNING"``
        returns WARNING, ERROR and CRITICAL, because an operator filtering for
        warnings wants to see the errors too. The name is case-insensitive and
        an unrecognised one matches nothing.

        Ids are contiguous, so "dropped after ``after_id``" is exactly
        ``after_id < oldest - 1``: those lines are gone from the ring. With more
        than ``limit`` matches the newest ``limit`` are returned (``limited``),
        so the view shows the current tail and raising ``limit`` is the
        caller's way to page further back.
        """
        with self._lock:
            oldest_id = self._entries[0]["id"] if self._entries else None
            entries = [dict(entry) for entry in self._entries if entry["id"] > after_id]

        dropped = oldest_id is not None and after_id < oldest_id - 1
        if level is not None:
            threshold = LEVEL_RANK.get(level.strip().upper())
            if threshold is None:
                return LogWindow([], dropped, False)
            entries = [
                entry
                for entry in entries
                if LEVEL_RANK.get(str(entry["level"]).upper(), _FALLBACK_RANK)
                >= threshold
            ]
        limited = limit is not None and len(entries) > limit
        if limited:
            entries = entries[-limit:] if limit > 0 else []
        return LogWindow(entries, dropped, limited)


class _ReentryGuard:
    """A per-thread "we are inside the buffer" flag shared by all feeds.

    ``logging.Handler.emit`` and ``_Tee.write`` both call ``LogBuffer.add``; an
    ``add`` implementation may log or print, which would re-enter one of them.
    While the flag is set the nested event is dropped from the buffer: a
    nested ``emit`` returns immediately and a nested ``write`` only mirrors to
    the original stream. The flag is thread-local, so other threads keep
    buffering their own events normally.
    """

    def __init__(self) -> None:
        self._local = threading.local()

    def busy(self) -> bool:
        return getattr(self._local, "depth", 0) > 0

    def __enter__(self) -> None:
        self._local.depth = getattr(self._local, "depth", 0) + 1

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._local.depth -= 1


class _LogRecordHandler(logging.Handler):
    """Route ``logging`` records into a :class:`LogBuffer`."""

    def __init__(self, buffer: LogBuffer, guard: _ReentryGuard) -> None:
        # NOTSET so the logger hierarchy's own level decides what reaches us.
        super().__init__(level=logging.NOTSET)
        self._buffer = buffer
        self._guard = guard

    def emit(self, record: logging.LogRecord) -> None:
        if self._guard.busy():
            # Logged from inside add (or from a write) on this thread: drop it
            # instead of feeding the buffer back into itself.
            return
        try:
            with self._guard:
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
    its newline arrives or :meth:`flush_remainder` is called. Lines from
    stderr are filed as ``ERROR`` so a warning/error filter keeps tracebacks.

    Re-entrancy: ``add`` may itself write to a tee'd stream (for example a
    logging handler that prints). The :class:`_ReentryGuard` shared with the
    logging handler marks "already inside the buffer", so the nested write is
    passed through without being buffered; the guard is thread-local, so
    another thread is never blocked from buffering its own lines.
    """

    def __init__(
        self,
        stream: TextIO,
        buffer: LogBuffer,
        stream_name: str,
        guard: _ReentryGuard,
    ) -> None:
        self._stream = stream
        self._buffer = buffer
        self._stream_name = stream_name
        self._line_level = "ERROR" if stream_name == "stderr" else "INFO"
        self._guard = guard
        self._pending = ""
        self._lock = threading.Lock()

    def write(self, text: str) -> int:
        if self._guard.busy():
            # Called from inside LogBuffer.add on this thread: mirror only.
            return self._stream.write(text)

        with self._guard:
            written = self._stream.write(text)
            try:
                self._buffer_text(text)
            except Exception:  # noqa: BLE001 - the buffer must never break print()
                pass
            return written

    def _buffer_text(self, text: str) -> None:
        # Hold the lock only to reassemble the partial line: add() runs with
        # the lock released so a slow buffer cannot stall every print().
        with self._lock:
            data = self._pending + text
            *lines, self._pending = data.split("\n")
            while len(self._pending) > MAX_PENDING_CHARS:
                self._pending = self._pending[len(self._pending) // 2 :]
        for line in lines:
            self._buffer.add(
                self._line_level, self._stream_name, line.removesuffix("\r"), None
            )

    def flush_remainder(self) -> None:
        """Buffer a trailing line that never received its newline."""
        with self._lock:
            pending, self._pending = self._pending, ""
        if not pending:
            return
        try:
            self._buffer.add(
                self._line_level, self._stream_name, pending.removesuffix("\r"), None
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
        _clear_live(self)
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


def _clear_live(handle: InstallHandle) -> None:
    """Forget ``handle`` as the live install, if it still is."""
    global _live_handle
    with _LIVE_LOCK:
        if _live_handle is handle:
            _live_handle = None


def install(buffer: LogBuffer) -> InstallHandle:
    """Capture root-logger records and stdout/stderr lines into ``buffer``.

    Idempotent: while an install is live this returns the live handle instead
    of wrapping another tee around the current streams, which would buffer
    every line twice. Call ``remove()`` before installing a different buffer.
    """
    global _live_handle
    with _LIVE_LOCK:
        if _live_handle is not None:
            return _live_handle

        guard = _ReentryGuard()
        handler = _LogRecordHandler(buffer, guard)
        logging.getLogger().addHandler(handler)

        stdout_tee = _Tee(sys.stdout, buffer, "stdout", guard)
        stderr_tee = _Tee(sys.stderr, buffer, "stderr", guard)
        sys.stdout = stdout_tee
        sys.stderr = stderr_tee

        _live_handle = InstallHandle(handler, stdout_tee, stderr_tee)
        return _live_handle

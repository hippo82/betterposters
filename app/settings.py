"""The settings snapshot, its validation and the live-apply swap.

The database holds a single row. A process reads it once into an immutable
:class:`Settings` snapshot; :func:`current` returns that snapshot, and every
caller that needs configuration takes it from there. A run captures the
snapshot at its start, so a save from the GUI while the run is in flight
changes the next run and not this one.

:func:`save` is the only writer. It validates first (nothing is written when a
field is invalid), writes only the keys it was given, bumps ``revision`` in the
same statement, **commits**, and only then rebinds the module reference in one
assignment. A reader therefore sees either the old snapshot or the new one -
never a mix of the two, and never a value the database refused. Passed a
connection with an open transaction, it writes inside a savepoint and leaves
the commit to the caller: someone else's pending work is never committed as a
side effect of saving settings.

Before the first :func:`load`, :func:`current` answers with the values a fresh
row would hold (``db.SETTINGS_DEFAULTS``) instead of raising: the process needs
a coherent configuration before the first request has been served. Those
defaults are read, never written, so ``current()`` opens no connection.

The row is written only by :func:`save`, which validates every value first, so
:func:`load` trusts the column types. Seed-time leniency lives in :mod:`app.db`
and covers untrusted ``.env`` input; a hand-edited, corrupt row fails loudly
here instead of producing a snapshot that is only half valid.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass, field, fields
from urllib.parse import urlparse

from . import config, db
from .posters import LANGUAGES, RATING_SOURCES, PosterOptions

logger = logging.getLogger(__name__)

# Stored as 0/1, exposed as real booleans: a JSON ``0`` is not accepted for
# these, because the form sends buttons, not numbers.
_FLAG_FIELDS = frozenset(
    {
        "poster_trend_tags",
        "poster_quality_tags",
        "poster_show_genre",
        "poster_show_rating",
        "poster_age_rating",
        "update_seasons",
    }
)

_INT_FLOORS: dict[str, int] = {
    "check_workers": 1,
    "run_interval_minutes": 1,
    "api_rate_limit": 1,
    "api_global_refresh_limit": 1,
    "api_status_rate_limit": 1,
    "auth_fail_limit": 1,
    "auth_lockout_minutes": 1,
}

_INT_CEILINGS: dict[str, int] = {"check_workers": 50}

# Write-only column: a blank value means "leave the stored key alone", so it is
# neither an error nor written.
_API_KEY = "jellyfin_api_key"

_SECRET_FIELDS = frozenset({_API_KEY})


@dataclass(frozen=True)
class Settings:
    """One immutable read of the settings row.

    The field order is the column order, which is also the ``SELECT`` order in
    :func:`load`. ``id`` is left out: the row is enforced to ``id = 1``, so it
    carries no information. ``revision`` is read here but is not patchable.
    """

    jellyfin_url: str
    # A secret: keep it out of repr()/str(), which end up in logs and tracebacks.
    # ``dataclasses.asdict`` still includes it, because the writer needs it.
    jellyfin_api_key: str = field(repr=False)
    poster_lang: str
    poster_trend_tags: bool
    poster_quality_tags: bool
    poster_show_genre: bool
    poster_show_rating: bool
    poster_age_rating: bool
    poster_rating_source: str
    update_seasons: bool
    check_workers: int
    run_interval_minutes: int
    api_rate_limit: int
    api_global_refresh_limit: int
    api_status_rate_limit: int
    auth_fail_limit: int
    auth_lockout_minutes: int
    revision: int

    def poster_options(self) -> PosterOptions:
        """The btttr.cc option set this snapshot asks for."""
        return PosterOptions(
            lang=self.poster_lang,
            trend_tags=self.poster_trend_tags,
            quality_tags=self.poster_quality_tags,
            show_genre=self.poster_show_genre,
            show_rating=self.poster_show_rating,
            age_rating=self.poster_age_rating,
            rating_source=self.poster_rating_source,
        )


class SettingsError(ValueError):
    """A patch that cannot be stored, with the per-field messages.

    A ``ValueError`` so a caller that only guards against bad input still sees
    it; ``errors`` is what the API layer turns into ``422 {"errors": {...}}``.
    """

    def __init__(self, errors: dict[str, str]) -> None:
        self.errors = dict(errors)
        super().__init__(
            "invalid settings: "
            + ", ".join(f"{k}: {v}" for k, v in self.errors.items())
        )


_COLUMNS: tuple[str, ...] = tuple(field.name for field in fields(Settings))
_PATCHABLE: frozenset[str] = frozenset(_COLUMNS) - {"revision"}
_SELECT = f"SELECT {', '.join(_COLUMNS)} FROM settings WHERE id = 1"

# Serialises the read-commit-swap section of save() and the read-and-publish of
# load(). Readers need no lock: the module reference is read and written in one
# assignment.
_lock = threading.Lock()
_SAVEPOINT = "settings_write"
_current: Settings | None = None


def current() -> Settings:
    """The live snapshot, or the seeded defaults before the first ``load``."""
    snapshot = _current
    return _defaults() if snapshot is None else snapshot


def load(conn: sqlite3.Connection | None = None) -> Settings:
    """Read row 1, publish it as the current snapshot and return it.

    ``init_db()`` must have run: a missing table is a programmer error and
    raises. A missing *row* is not - an unseeded database still gets a coherent
    answer - and is logged, because ``init_db()`` normally inserts the row.

    The caller's connection (when given) is left open and its transaction
    untouched; without one, a short-lived connection is opened and closed.
    """
    if conn is not None:
        return _load(conn)
    with closing(_connect()) as own:
        return _load(own)


def save(
    patch: Mapping[str, object], conn: sqlite3.Connection | None = None
) -> Settings:
    """Validate ``patch``, write the provided keys, bump ``revision``, publish.

    Only the keys in ``patch`` are written; a key with its current value still
    bumps the revision, because the caller asked for a save. The secret is the
    exception: ``{"jellyfin_api_key": ""}`` means "unchanged", so a patch that
    carries nothing else is a no-op - nothing is written or bumped and the
    stored row is returned.

    Raises :class:`SettingsError` (nothing written) for an invalid value or an
    unknown key. The new snapshot replaces the module reference only after the
    commit succeeded, so ``current()`` never points at rejected data.

    Transaction ownership: ``save`` commits only when nobody else has a
    transaction open. Passed a connection that already holds one, the write
    joins it inside a savepoint and is left for the caller to commit - their
    pending work is never committed as a side effect. The snapshot then shows a
    write the caller's transaction can still roll back; a later ``load()``
    re-reads the row and is the authority.
    """
    errors = validate(patch)
    if errors:
        raise SettingsError(errors)

    values = {
        name: value
        for name, value in patch.items()
        if not (name == _API_KEY and value == "")
    }
    if not values:
        # Nothing to write, so nothing to bump. The answer is still the stored
        # configuration, read from the row: "unchanged" is a fact about the
        # database, not about this module's last snapshot.
        return load(conn)

    if conn is not None:
        return _save(conn, values)
    with closing(_connect()) as own:
        return _save(own, values)


def validate(patch: Mapping[str, object]) -> dict[str, str]:
    """Field name -> message for every value that cannot be stored.

    An empty map means the patch is acceptable. Every field is checked, so a
    form shows all its errors at once. Values are not coerced: a JSON ``0`` is
    not a boolean and a ``"10"`` is not an integer, because the caller that
    received the request is the one that should be explicit about it.
    """
    errors: dict[str, str] = {}
    for name, value in patch.items():
        message = _field_error(name, value)
        if message is not None:
            errors[name] = message
    return errors


def secret_set(name: str = _API_KEY) -> bool:
    """Whether a secret is stored; default ``jellyfin_api_key``.

    The value itself never leaves this module for a caller that only needs to
    render "configured" / "not configured".
    """
    if name not in _SECRET_FIELDS:
        raise ValueError(f"not a secret setting: {name!r}")
    return bool(getattr(current(), name))


def _field_error(name: str, value: object) -> str | None:
    if name not in _PATCHABLE:
        return "unknown setting"
    if name in _FLAG_FIELDS:
        return None if isinstance(value, bool) else "must be true or false"
    if name in _INT_FLOORS:
        return _int_error(name, value)
    if not isinstance(value, str):
        return "must be text"
    if name == "jellyfin_url":
        return _url_error(value)
    if name == "poster_lang":
        return None if value in LANGUAGES else "must be a supported language"
    if name == "poster_rating_source":
        return None if value in RATING_SOURCES else "must be a supported rating source"
    if name == _API_KEY:
        return _api_key_error(value)
    # Any other text field accepts any text.
    return None


def _api_key_error(value: str) -> str | None:
    """Reject a key ``requests`` would quote back, and an HTTP header cannot carry.

    ``requests`` raises ``InvalidHeader`` with the offending *header value* in
    its message, and the console's connection probe turns an exception into
    ``{"error": ...}`` - so a key holding a control character would be echoed to
    the browser and into the log. Refusing it at the boundary, before it can be
    stored, is what closes that path. A tab or a newline here is never part of a
    real Jellyfin key; ``""`` still means "leave the stored key alone".
    """
    if not value.isprintable():
        return "must not contain control characters"
    return None


def _int_error(name: str, value: object) -> str | None:
    # bool is an int subclass, and a checkbox is not a worker count.
    if isinstance(value, bool) or not isinstance(value, int):
        return "must be a whole number"
    lowest = _INT_FLOORS[name]
    highest = _INT_CEILINGS.get(name)
    if value < lowest:
        return f"must be at least {lowest}"
    if highest is not None and value > highest:
        return f"must be at most {highest}"
    return None


def _url_error(value: str) -> str | None:
    """``http(s)`` with a host, no whitespace, no trailing slash; empty = unset.

    ``urlparse`` is not total: an unbalanced IPv6 bracket raises
    ``ValueError``. Validation must answer with a field message, never with an
    exception - a 500 in place of the form's 422.
    """
    if value == "":
        return None
    if any(char.isspace() for char in value):
        return "must not contain spaces"
    try:
        parsed = urlparse(value)
    except ValueError:
        return "must be an http(s) URL"
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "must be an http(s) URL"
    if value.endswith("/"):
        return "must not end with a slash"
    return None


def _load(conn: sqlite3.Connection) -> Settings:
    global _current
    with _lock:
        snapshot = _read(conn)
        if snapshot is None:
            logger.warning(
                "no settings row; using the seeded defaults "
                "(init_db() should have created it)"
            )
            snapshot = _defaults()
        _current = snapshot
    return snapshot


def _save(conn: sqlite3.Connection, values: dict[str, object]) -> Settings:
    global _current
    with _lock:
        if conn.in_transaction:
            # The transaction the caller already has open is theirs: the write
            # joins it inside a savepoint and is left for them to commit. Their
            # pending work is never committed as a side effect of a save.
            _apply_in_savepoint(conn, values)
        else:
            _apply(conn, values)
            # Durable before the reference moves: a reader must never be handed
            # a snapshot the database did not accept. (No savepoint here: a
            # RELEASE of an outermost savepoint commits in SQLite, which would
            # move this commit to a place the code does not say it is.)
            conn.commit()
        snapshot = _read(conn)
        if snapshot is None:
            raise RuntimeError("the settings row disappeared during save")
        _current = snapshot
    return snapshot


def _apply(conn: sqlite3.Connection, values: dict[str, object]) -> None:
    if conn.execute("SELECT 1 FROM settings WHERE id = 1").fetchone() is None:
        _insert(conn, values)
    else:
        _update(conn, values)


def _apply_in_savepoint(conn: sqlite3.Connection, values: dict[str, object]) -> None:
    """Write atomically inside a transaction this module does not own.

    A savepoint, not a bare statement: the insert-or-update and the revision
    bump are all-or-nothing, and a failed statement rolls back only this write,
    leaving the caller's transaction exactly as it found it.
    """
    conn.execute(f"SAVEPOINT {_SAVEPOINT}")
    try:
        _apply(conn, values)
    except Exception:
        conn.execute(f"ROLLBACK TO SAVEPOINT {_SAVEPOINT}")
        conn.execute(f"RELEASE SAVEPOINT {_SAVEPOINT}")
        raise
    conn.execute(f"RELEASE SAVEPOINT {_SAVEPOINT}")


def _update(conn: sqlite3.Connection, values: dict[str, object]) -> None:
    # The names are the validated, patchable columns - never request input - so
    # interpolating them cannot inject anything.
    assignments = ", ".join(f"{name} = ?" for name in values)
    conn.execute(
        f"UPDATE settings SET {assignments}, revision = revision + 1 WHERE id = 1",
        [*values.values()],
    )


def _insert(conn: sqlite3.Connection, values: dict[str, object]) -> None:
    """Create row 1 when ``save()`` runs on a database ``init_db`` never seeded."""
    row: dict[str, object] = {**db.SETTINGS_DEFAULTS, "revision": 1, **values}
    columns = ["id", *_COLUMNS]
    placeholders = ", ".join("?" for _ in columns)
    conn.execute(
        f"INSERT INTO settings ({', '.join(columns)}) VALUES ({placeholders})",
        [1, *(row[name] for name in _COLUMNS)],
    )


def _read(conn: sqlite3.Connection) -> Settings | None:
    row = conn.execute(_SELECT).fetchone()
    return None if row is None else _build(dict(zip(_COLUMNS, row)))


def _defaults() -> Settings:
    """The snapshot a fresh row would hold; ``revision`` starts at ``0``."""
    return _build({**db.SETTINGS_DEFAULTS, "revision": 0})


def _build(values: Mapping[str, object]) -> Settings:
    """Build a snapshot from column values, converting SQLite's 0/1 flags."""
    return Settings(
        jellyfin_url=_text(values["jellyfin_url"]),
        jellyfin_api_key=_text(values["jellyfin_api_key"]),
        poster_lang=_text(values["poster_lang"]),
        poster_trend_tags=_flag(values["poster_trend_tags"]),
        poster_quality_tags=_flag(values["poster_quality_tags"]),
        poster_show_genre=_flag(values["poster_show_genre"]),
        poster_show_rating=_flag(values["poster_show_rating"]),
        poster_age_rating=_flag(values["poster_age_rating"]),
        poster_rating_source=_text(values["poster_rating_source"]),
        update_seasons=_flag(values["update_seasons"]),
        check_workers=_count(values["check_workers"]),
        run_interval_minutes=_count(values["run_interval_minutes"]),
        api_rate_limit=_count(values["api_rate_limit"]),
        api_global_refresh_limit=_count(values["api_global_refresh_limit"]),
        api_status_rate_limit=_count(values["api_status_rate_limit"]),
        auth_fail_limit=_count(values["auth_fail_limit"]),
        auth_lockout_minutes=_count(values["auth_lockout_minutes"]),
        revision=_count(values["revision"]),
    )


def _text(value: object) -> str:
    return "" if value is None else str(value)


def _flag(value: object) -> bool:
    return bool(value)


def _count(value: object) -> int:
    # NOT NULL INTEGER columns, so anything else is a hand-edited row: fail
    # loudly rather than serve a snapshot with a bool or a string in it.
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"settings column is not an integer: {value!r}")
    return value


def _connect() -> sqlite3.Connection:
    """A connection for a caller that passed none (short-lived, closed by it).

    ``config.DB_PATH`` is read here, not at import time, so a caller that
    re-points the path (tests, ``DB_PATH`` in a re-exec) is honoured.
    """
    return sqlite3.connect(config.DB_PATH, timeout=10)

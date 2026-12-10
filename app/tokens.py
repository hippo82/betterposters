"""API tokens: issue them once, verify them by hash, revoke them for good.

The store is the ``api_tokens`` table (``app/db.py``). A token is 32 random
bytes, base64url-encoded; only its ``sha256`` hex digest is written, so the
plaintext exists exactly once - in the value ``create`` returns to the caller.
The first eight characters are stored separately as ``prefix``: they are what
the GUI and the logs can show to tell two tokens apart.

Verification is timing-safe over the whole table: every stored digest is
compared with :func:`hmac.compare_digest`, and the number of comparisons does
not depend on which row matched. Revocation is applied to the *result* of that
comparison, not to the query: rows of revoked tokens are fetched and compared
like any other, and their match is then discarded. Do not add
``WHERE revoked_at IS NULL`` to the lookup - it is what keeps the timing uniform
between a revoked token, a wrong token and an absent one.

Two operational rules live here rather than in the routes:

* **The legacy environment token is a fallback for an empty store only.** When
  the table holds no rows at all - a deployment that has not been migrated to
  GUI-issued tokens - ``verify`` compares against ``config.API_TOKEN`` exactly
  as the API did before the store existed. One row is enough to make the store
  authoritative, and a store whose tokens have all been revoked stays
  authoritative: falling back there would resurrect a token the operator
  revoked.
* **``last_used_at`` is written at most once per token per 60 s.** The API polls
  ``/status``; without the gate every authenticated request would be a database
  write. The gate is process memory keyed by token id, so a restart writes the
  column once more - which is exact enough for an audit field.

A database error during verification fails closed: ``verify`` logs a warning and
returns ``False`` rather than propagating into the request handler.
"""

import contextlib
import hmac
import logging
import secrets
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator
from datetime import datetime, timezone
from hashlib import sha256

from . import config

logger = logging.getLogger(__name__)

#: How often ``last_used_at`` may be written for one token.
LAST_USED_INTERVAL = 60.0

#: Columns a caller may see. ``token_hash`` is deliberately absent: no route
#: can leak it by serialising a row it was handed.
PUBLIC_COLUMNS = "id, name, prefix, source, created_at, last_used_at, revoked_at"

_TOKEN_BYTES = 32
_PREFIX_LENGTH = 8
# Bound on the in-memory gate: dropping a stale entry only costs one extra write.
_LAST_USED_MAX_KEYS = 1000

_last_used_lock = threading.Lock()
_last_used_writes: dict[str, float] = {}


def _now() -> str:
    """UTC, offset included, so the value sorts and parses without a locale."""
    return datetime.now(timezone.utc).isoformat()


def _digest(token: str) -> str:
    return sha256(token.encode("utf-8")).hexdigest()


@contextlib.contextmanager
def _connection(conn: sqlite3.Connection | None) -> Iterator[sqlite3.Connection]:
    """Use the caller's connection, or open a short-lived one on ``DB_PATH``.

    The API verifies from request threads, where sharing a connection would be
    a threading bug, so opening one per request is the default; passing a
    connection is for a caller that already holds one (a route, a test).
    """
    if conn is not None:
        yield conn
        return
    own = sqlite3.connect(config.DB_PATH, timeout=10)
    try:
        yield own
    finally:
        own.close()


def _as_dicts(cursor: sqlite3.Cursor) -> list[dict[str, str | None]]:
    columns = [column[0] for column in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def create(conn: sqlite3.Connection, name: str) -> tuple[dict[str, str | None], str]:
    """Issue a token and return ``(public_row, plaintext)``.

    The plaintext is returned once and never stored or logged; ``name`` is
    whatever the caller wants to recognise the token by (the route validates
    it, the store does not invent a policy). The row has exactly the
    :data:`PUBLIC_COLUMNS` keys, so it can be handed to a response untouched.
    """
    plaintext = secrets.token_urlsafe(_TOKEN_BYTES)
    row: dict[str, str | None] = {
        "id": uuid.uuid4().hex,
        "name": name,
        "prefix": plaintext[:_PREFIX_LENGTH],
        "source": "gui",
        "created_at": _now(),
        "last_used_at": None,
        "revoked_at": None,
    }
    conn.execute(
        """
        INSERT INTO api_tokens (id, name, prefix, token_hash, source, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            row["id"],
            row["name"],
            row["prefix"],
            _digest(plaintext),
            row["source"],
            row["created_at"],
        ),
    )
    conn.commit()
    return row, plaintext


def verify(token: str, conn: sqlite3.Connection | None = None) -> bool:
    """True when ``token`` is a live token, or the legacy env token on an empty store.

    A store that cannot be read is a reason to refuse the request, not to break
    the handler: the verification fails closed instead of raising.
    """
    if not token:
        return False
    try:
        with _connection(conn) as active:
            return _verify(active, token)
    except sqlite3.Error as exc:
        logger.warning("API token rejected: the token store is unreadable (%s)", exc)
        return False


def _verify(conn: sqlite3.Connection, token: str) -> bool:
    digest = _digest(token).encode("utf-8")
    rows = conn.execute("SELECT id, token_hash, revoked_at FROM api_tokens").fetchall()
    if not rows:
        # No token has ever been stored: the deployment still runs on the
        # environment token, exactly as it did before the store existed.
        return _matches_env(token)

    matched = None
    for token_id, stored_hash, revoked_at in rows:
        # Every row is compared: the loop must not get cheaper for a token that
        # matches, and it must not reveal whether a close guess exists.
        if not hmac.compare_digest(digest, stored_hash.encode("utf-8")):
            continue
        if revoked_at is None:
            matched = token_id
    if matched is None:
        return False

    # The audit write is best effort: the token has already authenticated, so a
    # database that refuses the write must not turn this into a denial.
    _touch(conn, matched)
    return True


def _matches_env(token: str) -> bool:
    expected = config.API_TOKEN
    if not expected:
        return False
    return hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))


def _touch(conn: sqlite3.Connection, token_id: str) -> None:
    """Record the use, at most once per :data:`LAST_USED_INTERVAL` per token.

    The stamp is a reservation, taken before the write so two concurrent
    requests cannot both decide to write. A failed write releases it again:
    otherwise one failure would suppress the audit record for a full minute.

    Called for a token that has already authenticated, so a refused write is
    logged and otherwise ignored - the request stands, and the next one tries
    the write again instead of trusting a stamp for a write that never landed.
    """
    now = time.monotonic()
    with _last_used_lock:
        last = _last_used_writes.get(token_id)
        if last is not None and now - last < LAST_USED_INTERVAL:
            return
        _last_used_writes[token_id] = now
        if len(_last_used_writes) > _LAST_USED_MAX_KEYS:
            for key in [
                key
                for key, written in _last_used_writes.items()
                if now - written >= LAST_USED_INTERVAL
            ]:
                del _last_used_writes[key]
    # Outside the lock: the decision is made, and holding it across the write
    # would serialise every authenticated request behind the database.
    try:
        # ``WHERE revoked_at IS NULL`` is about the audit column, not about
        # authentication: a revoke that lands between the lookup and this write
        # must not stamp a row that no longer counts as used.
        conn.execute(
            "UPDATE api_tokens SET last_used_at = ? "
            "WHERE id = ? AND revoked_at IS NULL",
            (_now(), token_id),
        )
        conn.commit()
    except sqlite3.Error as exc:
        with _last_used_lock:
            _last_used_writes.pop(token_id, None)
        logger.warning(
            "could not record last_used_at for API token %s: %s", token_id, exc
        )


def revoke(token_id: str, conn: sqlite3.Connection | None = None) -> bool:
    """Revoke a token. ``True`` only when a live token was actually revoked.

    The ``revoked_at`` timestamp is the record; the row stays, because the list
    is how the operator sees what used to exist.
    """
    with _connection(conn) as active:
        cursor = active.execute(
            "UPDATE api_tokens SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
            (_now(), token_id),
        )
        active.commit()
        return cursor.rowcount > 0


def list_tokens(conn: sqlite3.Connection | None = None) -> list[dict[str, str | None]]:
    """Every token, newest first, without a hash anywhere in the result."""
    with _connection(conn) as active:
        cursor = active.execute(
            f"SELECT {PUBLIC_COLUMNS} FROM api_tokens "
            "ORDER BY created_at DESC, rowid DESC"
        )
        return _as_dicts(cursor)


def has_any(conn: sqlite3.Connection | None = None) -> bool:
    """Whether the store holds at least one token, revoked ones included.

    Included on purpose: this is the question "is the store authoritative yet",
    and one revoked row is enough to answer yes.
    """
    with _connection(conn) as active:
        return active.execute("SELECT 1 FROM api_tokens LIMIT 1").fetchone() is not None

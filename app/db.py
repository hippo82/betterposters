"""SQLite persistence: posters, request aggregates, settings and API tokens."""

import logging
import os
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from hashlib import sha256

from . import config
from .posters import LANGUAGES, PosterOptions, options_hash

logger = logging.getLogger(__name__)

API_STATS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS api_stats (
        endpoint   TEXT,
        method     TEXT,
        status     INTEGER,
        count      INTEGER NOT NULL DEFAULT 1,
        updated_at TEXT,
        PRIMARY KEY (endpoint, method, status)
    )
"""

# One row, enforced by the CHECK: the application reads a snapshot of it and
# writes whole rows back, so a second row could only ever be a stale copy.
SETTINGS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS settings (
        id                       INTEGER PRIMARY KEY CHECK (id = 1),
        jellyfin_url             TEXT,
        jellyfin_api_key         TEXT,
        poster_lang              TEXT NOT NULL DEFAULT 'en',
        poster_trend_tags        INTEGER NOT NULL DEFAULT 1,
        poster_quality_tags      INTEGER NOT NULL DEFAULT 0,
        poster_show_genre        INTEGER NOT NULL DEFAULT 1,
        poster_show_rating       INTEGER NOT NULL DEFAULT 1,
        poster_age_rating        INTEGER NOT NULL DEFAULT 0,
        poster_rating_source     TEXT NOT NULL DEFAULT 'avg',
        update_seasons           INTEGER NOT NULL DEFAULT 1,
        check_workers            INTEGER NOT NULL DEFAULT 10,
        run_interval_minutes     INTEGER NOT NULL DEFAULT 60,
        api_rate_limit           INTEGER NOT NULL DEFAULT 5,
        api_global_refresh_limit INTEGER NOT NULL DEFAULT 20,
        api_status_rate_limit    INTEGER NOT NULL DEFAULT 30,
        auth_fail_limit          INTEGER NOT NULL DEFAULT 5,
        auth_lockout_minutes     INTEGER NOT NULL DEFAULT 10,
        revision                 INTEGER NOT NULL DEFAULT 0
    )
"""

API_TOKENS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS api_tokens (
        id           TEXT PRIMARY KEY,
        name         TEXT NOT NULL,
        prefix       TEXT NOT NULL,
        token_hash   TEXT NOT NULL UNIQUE,
        source       TEXT NOT NULL DEFAULT 'gui',
        created_at   TEXT NOT NULL,
        last_used_at TEXT,
        revoked_at   TEXT
    )
"""

# Key/value bookkeeping for migrations that must happen exactly once.
META_SCHEMA = """
    CREATE TABLE IF NOT EXISTS meta (
        key   TEXT PRIMARY KEY,
        value TEXT
    )
"""

# The row a fresh install starts with. The poster options are the legacy
# btttr.cc set - trend tags on, genre and rating in the path, no quality tags,
# no age rating, ``rs=avg`` - so seeding reproduces the URL the application
# built before the options existed, and an upgrade changes no poster. The
# language is the exception: it comes from ``POSTER_LANG``.
SETTINGS_DEFAULTS: dict[str, str | int] = {
    "jellyfin_url": "",
    "jellyfin_api_key": "",
    "poster_lang": "en",
    "poster_trend_tags": 1,
    "poster_quality_tags": 0,
    "poster_show_genre": 1,
    "poster_show_rating": 1,
    "poster_age_rating": 0,
    "poster_rating_source": "avg",
    "update_seasons": 1,
    "check_workers": 10,
    "run_interval_minutes": 60,
    "api_rate_limit": 5,
    "api_global_refresh_limit": 20,
    "api_status_rate_limit": 30,
    "auth_fail_limit": 5,
    "auth_lockout_minutes": 10,
}

ENV_TOKEN_NAME = "env-import"
_ENV_TOKEN_MARKER = "env_token_imported"
_OPTIONS_BACKFILLED_MARKER = "options_hash_backfilled"


def init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DB_PATH)
    # SQLite creates the file with the process umask (0644 typically) and the
    # settings row - which holds the Jellyfin key - is written further down, so
    # the mode is tightened before the first row is stored, not after.
    _restrict_db_file(config.DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS posters (
            item_id     TEXT PRIMARY KEY,
            imdb_id     TEXT,
            image_tag   TEXT,
            source_etag TEXT,
            updated_at  TEXT
        )
    """)
    for column in (
        "source_etag",
        "name",
        "type",
        "last_error",
        "error_at",
        "options_hash",
    ):
        try:
            conn.execute(f"ALTER TABLE posters ADD COLUMN {column} TEXT")
        except sqlite3.OperationalError:
            pass  # column already exists
    conn.execute(API_STATS_SCHEMA)
    conn.execute(SETTINGS_SCHEMA)
    conn.execute(API_TOKENS_SCHEMA)
    conn.execute(META_SCHEMA)
    conn.commit()

    # Order matters: the backfill hashes the options the seeding just stored.
    # Every step is a no-op once it has run, because ``init_db`` is called on
    # every start and on every retry.
    seed_settings(conn)
    import_env_token(conn)
    backfill_options_hash(conn)

    # Repeated after the migration: the mode is the invariant, so a file
    # replaced or recreated by the steps above ends up restricted as well.
    _restrict_db_file(config.DB_PATH)
    return conn


def seed_settings(conn: sqlite3.Connection) -> bool:
    """Copy the environment into the settings row, once.

    Returns ``True`` when the row was inserted. It is inserted only when absent:
    values saved from the GUI must survive every later start and retry.
    ``INSERT OR IGNORE`` additionally keeps two simultaneous boots from
    colliding on the single allowed ``id``; the reported result is what the
    statement actually wrote, not what was attempted.

    Seeding is lenient - a value outside a closed set or below a floor falls
    back to the default with a warning - so an old ``.env`` can never stop the
    application from booting.
    """
    if conn.execute("SELECT 1 FROM settings WHERE id = 1").fetchone():
        return False
    values = _settings_values()
    cursor = conn.execute(
        """
        INSERT OR IGNORE INTO settings (
            id, jellyfin_url, jellyfin_api_key, poster_lang, poster_trend_tags,
            poster_quality_tags, poster_show_genre, poster_show_rating,
            poster_age_rating, poster_rating_source, update_seasons,
            check_workers, run_interval_minutes, api_rate_limit,
            api_global_refresh_limit, api_status_rate_limit, auth_fail_limit,
            auth_lockout_minutes
        ) VALUES (
            1, :jellyfin_url, :jellyfin_api_key, :poster_lang,
            :poster_trend_tags, :poster_quality_tags, :poster_show_genre,
            :poster_show_rating, :poster_age_rating, :poster_rating_source,
            :update_seasons, :check_workers, :run_interval_minutes,
            :api_rate_limit, :api_global_refresh_limit, :api_status_rate_limit,
            :auth_fail_limit, :auth_lockout_minutes
        )
        """,
        values,
    )
    conn.commit()
    if cursor.rowcount <= 0:
        # Another process won the race between the check and the insert.
        logger.info("settings row already present; nothing was seeded")
        return False
    logger.info(
        "seeded settings from the environment (jellyfin_url=%s, poster_lang=%s)",
        values["jellyfin_url"] or "<unset>",
        values["poster_lang"],
    )
    return True


def import_env_token(conn: sqlite3.Connection) -> bool:
    """Import ``API_TOKEN`` as an ordinary, revocable token row, once.

    The ``meta`` marker is the guard, not the presence of the token: the
    environment value is never read again, so a token revoked from the GUI is
    not resurrected by the next start. An empty ``API_TOKEN`` imports nothing
    and leaves the marker unset, so a deployment that sets it later still gets
    the import.

    Returns ``True`` only when a token row was actually written. A row that
    already exists (a lost marker) is reported as not imported while the marker
    is still recorded, which makes the guard hold again on the next start.
    """
    token = config.API_TOKEN or ""
    if not token:
        return False
    if conn.execute(
        "SELECT 1 FROM meta WHERE key = ?", (_ENV_TOKEN_MARKER,)
    ).fetchone():
        return False

    # The timestamp comes from SQLite's clock: ``init_db`` runs on every start,
    # and ``save_poster``'s ``updated_at`` is pinned by patching this module's
    # ``datetime``, which the migration must not consume.
    cursor = conn.execute(
        """
        INSERT OR IGNORE INTO api_tokens
            (id, name, prefix, token_hash, source, created_at)
        SELECT ?, ?, ?, ?, 'env', strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
        """,
        (
            uuid.uuid4().hex,
            ENV_TOKEN_NAME,
            token[:8],
            sha256(token.encode("utf-8")).hexdigest(),
        ),
    )
    conn.execute(
        """
        INSERT OR REPLACE INTO meta (key, value)
        SELECT ?, strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
        """,
        (_ENV_TOKEN_MARKER,),
    )
    conn.commit()
    if cursor.rowcount <= 0:
        logger.info(
            "the %r API token already existed; recorded the import marker",
            ENV_TOKEN_NAME,
        )
        return False
    logger.info("imported API_TOKEN as the %r API token", ENV_TOKEN_NAME)
    return True


def backfill_options_hash(conn: sqlite3.Connection) -> int:
    """Stamp rows that predate the poster options with the hash they used.

    A row is stamped when it has a hash of ``NULL`` *and* an ``image_tag``: the
    tag means a poster was actually fetched under the legacy options, so the
    hash belongs to that image. Without the second condition ``upsert_items``
    rows - the item is known, its poster was never fetched - would be stamped
    with the current options and then skipped by the run forever, because
    "hash equals current" is the skip condition.

    The ``meta`` marker makes this a one-off. A row written *after* the
    migration keeps its ``NULL`` hash and is healed by the run itself: the run
    compares the stored hash against the current one (added with the btttr
    switch), and ``NULL`` differs, so the row counts as generated with other
    options and is refetched once. Re-running the backfill instead would stamp
    such a row as current and skip it - the very bug the predicate prevents - so
    the marker, not the absence of ``NULL`` rows, is what ends the migration.

    The hash is taken from the seeded options, including the seeded language, so
    an installation that does not use ``en`` does not re-upload its library on
    upgrade. Returns the number of rows stamped.
    """
    if conn.execute(
        "SELECT 1 FROM meta WHERE key = ?", (_OPTIONS_BACKFILLED_MARKER,)
    ).fetchone():
        return 0
    cursor = conn.execute(
        "UPDATE posters SET options_hash = ? "
        "WHERE options_hash IS NULL AND image_tag IS NOT NULL",
        (options_hash(_stored_options(conn)),),
    )
    # Recorded even when nothing matched: an empty table has nothing to
    # backfill, and rows added later must not be stamped by a later start.
    conn.execute(
        """
        INSERT OR REPLACE INTO meta (key, value)
        SELECT ?, strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
        """,
        (_OPTIONS_BACKFILLED_MARKER,),
    )
    conn.commit()
    if cursor.rowcount > 0:
        logger.info("backfilled options_hash on %d poster row(s)", cursor.rowcount)
    return cursor.rowcount


def _settings_values() -> dict[str, str | int]:
    """The defaults, overlaid with the environment values that still apply."""
    values: dict[str, str | int] = dict(SETTINGS_DEFAULTS)
    values.update(
        jellyfin_url=config.SERVER_URL or "",
        jellyfin_api_key=config.API_KEY or "",
        poster_lang=_lang_setting(config.POSTER_LANG),
        update_seasons=int(bool(config.UPDATE_SEASONS)),
        check_workers=_int_setting(
            "CHECK_WORKERS", config.CHECK_WORKERS, "check_workers", lowest=1, highest=50
        ),
        run_interval_minutes=_interval_setting(config.RUN_INTERVAL_MINUTES),
        api_rate_limit=_int_setting(
            "API_RATE_LIMIT", config.API_RATE_LIMIT, "api_rate_limit", lowest=1
        ),
        api_global_refresh_limit=_int_setting(
            "API_GLOBAL_REFRESH_LIMIT",
            config.API_GLOBAL_REFRESH_LIMIT,
            "api_global_refresh_limit",
            lowest=1,
        ),
        api_status_rate_limit=_int_setting(
            "API_STATUS_RATE_LIMIT",
            config.API_STATUS_RATE_LIMIT,
            "api_status_rate_limit",
            lowest=1,
        ),
        auth_fail_limit=_int_setting(
            "AUTH_FAIL_LIMIT", config.AUTH_FAIL_LIMIT, "auth_fail_limit", lowest=1
        ),
        auth_lockout_minutes=_int_setting(
            "AUTH_LOCKOUT_MINUTES",
            config.AUTH_LOCKOUT_MINUTES,
            "auth_lockout_minutes",
            lowest=1,
        ),
    )
    return values


def _lang_setting(value: object) -> str:
    """``POSTER_LANG`` as a language btttr.cc knows, or ``en``.

    Lowercase is part of the contract (the service compares the value as sent),
    so ``PL`` is accepted as ``pl``. Anything outside the closed set falls back
    to ``en`` with a warning instead of refusing to boot.
    """
    candidate = str(value or "").strip().lower()
    default = str(SETTINGS_DEFAULTS["poster_lang"])
    if not candidate:
        return default
    if candidate in LANGUAGES:
        return candidate
    logger.warning(
        "ignoring POSTER_LANG=%r from the environment; using %r", value, default
    )
    return default


def _int_setting(
    env_name: str,
    value: object,
    column: str,
    *,
    lowest: int,
    highest: int | None = None,
) -> int:
    """A bounded integer from the environment, or the column default.

    An unparsable or out-of-range value is a warning, never an error: a rate
    limit of ``0`` in an old ``.env`` must not keep the application down.
    """
    default = int(SETTINGS_DEFAULTS[column])
    try:
        # An environment value arrives as text, a config default as int.
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        number = None
    if number is None or number < lowest or (highest is not None and number > highest):
        logger.warning(
            "ignoring %s=%r from the environment; using %d", env_name, value, default
        )
        return default
    return number


def _interval_setting(value: object) -> int:
    """``RUN_INTERVAL_MINUTES`` as a settings value.

    ``0`` is one-shot mode: it decides whether the process keeps looping, which
    a web form cannot do, so it stays a deployment concern and the row keeps its
    default. Anything else below ``1`` is a typo and falls back loudly.
    """
    if value == 0:
        return int(SETTINGS_DEFAULTS["run_interval_minutes"])
    return _int_setting("RUN_INTERVAL_MINUTES", value, "run_interval_minutes", lowest=1)


def _stored_options(conn: sqlite3.Connection) -> PosterOptions:
    """The poster options stored in the settings row, else the defaults.

    A hand-edited row that fails validation must not break every run, so the
    closed sets are checked here and a bad row logs and falls back.
    """
    row = conn.execute(
        """
        SELECT poster_lang, poster_trend_tags, poster_quality_tags,
               poster_show_genre, poster_show_rating, poster_age_rating,
               poster_rating_source
        FROM settings WHERE id = 1
        """
    ).fetchone()
    if row is None:
        return PosterOptions()
    try:
        return PosterOptions(
            lang=row[0],
            trend_tags=bool(row[1]),
            quality_tags=bool(row[2]),
            show_genre=bool(row[3]),
            show_rating=bool(row[4]),
            age_rating=bool(row[5]),
            rating_source=row[6],
        )
    except ValueError:
        logger.warning("stored poster options %r are invalid; using the defaults", row)
        return PosterOptions()


def _restrict_db_file(path: str) -> None:
    """``0600`` on the database: it holds the Jellyfin key and token hashes.

    Best effort on purpose: a bind mount or a filesystem without POSIX modes
    refuses, and that is a deployment detail, not a reason to refuse the boot.
    """
    try:
        os.chmod(path, 0o600)
    except OSError as exc:
        logger.warning("could not restrict %s to 0600: %s", path, exc)


def log_api_request(endpoint, method, status):
    """Best-effort aggregate count of an API request (never raises)."""
    try:
        conn = sqlite3.connect(config.DB_PATH, timeout=10)
        try:
            conn.execute(API_STATS_SCHEMA)
            conn.execute(
                """
                INSERT INTO api_stats (endpoint, method, status, count, updated_at)
                VALUES (?, ?, ?, 1, ?)
                ON CONFLICT(endpoint, method, status) DO UPDATE SET
                    count      = count + 1,
                    updated_at = excluded.updated_at
                """,
                (endpoint, method, status, datetime.now(timezone.utc).isoformat()),
            )
            _prune_api_stats(conn)
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error:
        pass


# ``api_stats`` is written by an unauthenticated surface, so it needs a horizon.
# Pruning happens on write, at most once an hour per process: the table is an
# aggregate nobody joins, and paying for a scan on every request would just move
# the cost from disk to CPU.
_STATS_RETENTION_DAYS = 30
_STATS_PRUNE_INTERVAL = 3600.0
_stats_last_prune = 0.0


def _prune_api_stats(conn):
    """Drop aggregates older than the retention horizon (best effort).

    Called inside the writer's transaction, so a failure rolls back with the
    write it accompanied; the timestamp is only advanced once the statement ran.
    """
    global _stats_last_prune
    now = time.monotonic()
    if now - _stats_last_prune < _STATS_PRUNE_INTERVAL:
        return
    cutoff = (
        datetime.now(timezone.utc) - timedelta(days=_STATS_RETENTION_DAYS)
    ).isoformat()
    conn.execute("DELETE FROM api_stats WHERE updated_at < ?", (cutoff,))
    _stats_last_prune = now


def save_poster(
    conn,
    item_id,
    imdb_id,
    image_tag,
    source_etag,
    name=None,
    type=None,
    options_hash=None,
):
    """Record an uploaded poster and the option set it was generated with.

    ``options_hash`` is what makes an option change reach Jellyfin: the next run
    compares it with the current one and refetches when they differ. A caller
    that does not know the hash (a forced retry of an old row, a test seeding
    state) passes ``None``, which keeps whatever the row already carries rather
    than erasing it.
    """
    conn.execute(
        """
        INSERT INTO posters (
            item_id, imdb_id, image_tag, source_etag, updated_at, name, type,
            options_hash
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(item_id) DO UPDATE SET
            imdb_id      = excluded.imdb_id,
            image_tag    = excluded.image_tag,
            source_etag  = excluded.source_etag,
            updated_at   = excluded.updated_at,
            name         = COALESCE(excluded.name, posters.name),
            type         = COALESCE(excluded.type, posters.type),
            options_hash = COALESCE(excluded.options_hash, posters.options_hash),
            last_error   = CASE WHEN excluded.name IS NOT NULL OR excluded.type IS NOT NULL
                                THEN NULL ELSE posters.last_error END,
            error_at     = CASE WHEN excluded.name IS NOT NULL OR excluded.type IS NOT NULL
                                THEN NULL ELSE posters.error_at END
        """,
        (
            item_id,
            imdb_id,
            image_tag,
            source_etag,
            datetime.now(timezone.utc).isoformat(),
            name,
            type,
            options_hash,
        ),
    )
    conn.commit()


def upsert_items(conn, items):
    """Write item metadata for a whole library run in a single transaction.

    Existing rows keep their image_tag, source_etag, updated_at, last_error,
    error_at and options_hash; new rows start with those columns NULL. An item
    without an ``Id`` cannot be keyed at all and is skipped rather than aborting
    the run; a missing ``Name``/``Type`` is stored as an empty string.
    """
    rows = []
    for item in items:
        item_id = item.get("Id")
        if not item_id:
            continue
        rows.append(
            (
                item_id,
                (item.get("ProviderIds") or {}).get("Imdb") or None,
                item.get("Name") or "",
                item.get("Type") or "",
            )
        )
    if not rows:
        return
    conn.executemany(
        """
        INSERT INTO posters (item_id, imdb_id, name, type)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(item_id) DO UPDATE SET
            imdb_id = excluded.imdb_id,
            name    = excluded.name,
            type    = excluded.type
        """,
        rows,
    )
    conn.commit()


def mark_error(conn, item_id, reason, keep_at=False):
    """Record a download failure for an already-known item; never inserts.

    ``keep_at`` leaves an ``error_at`` that is already set alone, but only when
    the row already carries this same reason: a poster that is permanently
    absent at the source keeps the moment it was first seen missing instead of
    looking like it failed again on every run. Anything else keeps the default
    and moves the timestamp, because the row is now saying something new - a
    write last time and "no poster at source" now is a different moment.
    """
    now = datetime.now(timezone.utc).isoformat()
    if keep_at:
        conn.execute(
            """
            UPDATE posters SET last_error = ?,
                   error_at = CASE WHEN last_error = ? THEN COALESCE(error_at, ?)
                                   ELSE ? END
             WHERE item_id = ?
            """,
            (reason, reason, now, now, item_id),
        )
    else:
        conn.execute(
            "UPDATE posters SET last_error = ?, error_at = ? WHERE item_id = ?",
            (reason, now, item_id),
        )
    conn.commit()


def clear_error(conn, item_id):
    """Clear a recorded failure for an item that is demonstrably fine again.

    The skip path is a success the row would otherwise never record: it writes
    no poster, so ``save_poster``'s clearing branch does not run and yesterday's
    error would stay red forever. Like :func:`mark_error`, this never inserts -
    an item with no row has nothing to clear.
    """
    conn.execute(
        "UPDATE posters SET last_error = NULL, error_at = NULL WHERE item_id = ?",
        (item_id,),
    )
    conn.commit()


def _as_dicts(cursor):
    columns = [description[0] for description in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def list_items(conn, offset, limit, q, type_, state):
    """Return (rows, total) for the poster listing.

    Rows are plain dicts. Every value is bound; ``state`` selects all rows
    (``"all"``), successes (``"ok"``) or failures (``"error"``).
    """
    where = []
    params = []
    if q:
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where.append("name LIKE ? ESCAPE '\\'")
        params.append(f"%{escaped}%")
    if type_:
        where.append("type = ?")
        params.append(type_)
    if state == "ok":
        where.append("last_error IS NULL")
    elif state == "error":
        where.append("last_error IS NOT NULL")
    clause = f" WHERE {' AND '.join(where)}" if where else ""

    total = conn.execute(f"SELECT COUNT(*) FROM posters{clause}", params).fetchone()[0]
    rows = _as_dicts(
        conn.execute(
            f"SELECT * FROM posters{clause} "
            "ORDER BY name COLLATE NOCASE, item_id LIMIT ? OFFSET ?",
            [*params, limit, offset],
        )
    )
    return rows, total

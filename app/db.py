"""SQLite persistence."""

import sqlite3
from datetime import datetime, timezone

from . import config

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


def init_db():
    conn = sqlite3.connect(config.DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS posters (
            item_id     TEXT PRIMARY KEY,
            imdb_id     TEXT,
            image_tag   TEXT,
            source_etag TEXT,
            updated_at  TEXT
        )
    """)
    for column in ("source_etag", "name", "type", "last_error", "error_at"):
        try:
            conn.execute(f"ALTER TABLE posters ADD COLUMN {column} TEXT")
        except sqlite3.OperationalError:
            pass  # column already exists
    conn.execute(API_STATS_SCHEMA)
    conn.commit()
    return conn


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
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error:
        pass


def save_poster(conn, item_id, imdb_id, image_tag, source_etag, name=None, type=None):
    conn.execute(
        """
        INSERT INTO posters (item_id, imdb_id, image_tag, source_etag, updated_at, name, type)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(item_id) DO UPDATE SET
            imdb_id     = excluded.imdb_id,
            image_tag   = excluded.image_tag,
            source_etag = excluded.source_etag,
            updated_at  = excluded.updated_at,
            name        = COALESCE(excluded.name, posters.name),
            type        = COALESCE(excluded.type, posters.type),
            last_error  = CASE WHEN excluded.name IS NOT NULL OR excluded.type IS NOT NULL
                               THEN NULL ELSE posters.last_error END,
            error_at    = CASE WHEN excluded.name IS NOT NULL OR excluded.type IS NOT NULL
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
        ),
    )
    conn.commit()


def upsert_items(conn, items):
    """Write item metadata for a whole library run in a single transaction.

    Existing rows keep their image_tag, source_etag, updated_at, last_error and
    error_at; new rows start with those columns NULL. An item without an ``Id``
    cannot be keyed at all and is skipped rather than aborting the run; a
    missing ``Name``/``Type`` is stored as an empty string.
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


def mark_error(conn, item_id, reason):
    """Record a download failure for an already-known item; never inserts."""
    conn.execute(
        "UPDATE posters SET last_error = ?, error_at = ? WHERE item_id = ?",
        (reason, datetime.now(timezone.utc).isoformat(), item_id),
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

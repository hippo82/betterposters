"""Tests for app.db: schema creation, migration and aggregates."""

import sqlite3
from datetime import datetime, timezone

from app import config, db

from tests.support import fetch_all


def test_init_db_creates_posters_table(db_path):
    conn = db.init_db()
    conn.close()
    cols = [r[1] for r in fetch_all(db_path, "PRAGMA table_info(posters)")]
    assert cols == [
        "item_id",
        "imdb_id",
        "image_tag",
        "source_etag",
        "updated_at",
        "name",
        "type",
        "last_error",
        "error_at",
        "options_hash",
    ]


def test_init_db_migrates_legacy_table_without_source_etag(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE posters (item_id TEXT PRIMARY KEY, imdb_id TEXT, "
        "image_tag TEXT, updated_at TEXT)"
    )
    conn.commit()
    conn.close()
    db.init_db().close()
    assert "source_etag" in [
        r[1] for r in fetch_all(db_path, "PRAGMA table_info(posters)")
    ]


def test_save_poster_upserts_single_row(db_path):
    conn = db.init_db()
    db.save_poster(conn, "a", "tt1", "tag1", '"e1"')
    db.save_poster(conn, "a", "tt1", "tag2", '"e2"')
    conn.close()
    rows = fetch_all(db_path, "SELECT item_id, image_tag, source_etag FROM posters")
    assert rows == [("a", "tag2", '"e2"')]


def test_save_poster_refreshes_updated_at(db_path, monkeypatch):
    class StubDatetime:
        _dates = iter([(2020, 1, 1), (2021, 1, 1)])

        @classmethod
        def now(cls, tz=None):
            # Honour tz: a naive datetime.now() call must produce a value
            # without an offset, which the ISO assertion below then rejects.
            return datetime(*next(cls._dates), tzinfo=tz)

    monkeypatch.setattr(db, "datetime", StubDatetime)
    conn = db.init_db()
    db.save_poster(conn, "a", "tt1", "tag1", None)
    first = fetch_all(db_path, "SELECT updated_at FROM posters")[0][0]
    db.save_poster(conn, "a", "tt1", "tag1", None)
    second = fetch_all(db_path, "SELECT updated_at FROM posters")[0][0]
    conn.close()
    assert first == "2020-01-01T00:00:00+00:00"
    assert second == "2021-01-01T00:00:00+00:00"


def test_log_api_request_increments_existing_aggregate(db_path):
    db.log_api_request("/status", "GET", 200)
    db.log_api_request("/status", "GET", 200)
    assert fetch_all(db_path, "SELECT count FROM api_stats") == [(2,)]


def test_log_api_request_separates_rows_and_swallows_errors(
    db_path, tmp_path, monkeypatch
):
    db.log_api_request("/status", "GET", 200)
    db.log_api_request("/status", "POST", 202)
    db.log_api_request("/status", "GET", 500)
    assert fetch_all(
        db_path, "SELECT method, status, count FROM api_stats ORDER BY method, status"
    ) == [
        ("GET", 200, 1),
        ("GET", 500, 1),
        ("POST", 202, 1),
    ]
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path))  # a directory, not a file
    db.log_api_request("/status", "GET", 200)  # must not raise


def test_init_db_adds_metadata_columns(db_path):
    db.init_db().close()
    cols = [r[1] for r in fetch_all(db_path, "PRAGMA table_info(posters)")]
    assert {"name", "type", "last_error", "error_at"} <= set(cols)


def test_upsert_items_inserts_metadata_and_preserves_state(db_path):
    conn = db.init_db()
    db.save_poster(conn, "a", "tt1", "tag1", '"e1"')
    db.upsert_items(
        conn,
        [
            {
                "Id": "a",
                "Name": "Alien",
                "Type": "Movie",
                "ProviderIds": {"Imdb": "tt1"},
            },
            {"Id": "b", "Name": "Babe", "Type": "Movie", "ProviderIds": {}},
        ],
    )
    rows = fetch_all(
        db_path,
        "SELECT item_id, name, type, imdb_id, image_tag, source_etag "
        "FROM posters ORDER BY item_id",
    )
    assert rows == [
        ("a", "Alien", "Movie", "tt1", "tag1", '"e1"'),
        ("b", "Babe", "Movie", None, None, None),
    ]


def test_upsert_items_skips_an_item_without_an_id(db_path):
    """One malformed library entry must not abort the whole run's metadata."""
    conn = db.init_db()
    db.upsert_items(
        conn,
        [
            {"Id": "a", "ProviderIds": {}},
            {"Name": "No id", "Type": "Movie", "ProviderIds": {}},
            {"Id": "c", "Name": "C", "Type": "Series", "ProviderIds": {}},
        ],
    )
    conn.close()
    rows = fetch_all(
        db_path, "SELECT item_id, name, type FROM posters ORDER BY item_id"
    )

    assert rows == [("a", "", ""), ("c", "C", "Series")]


def test_mark_error_and_save_poster_clear_it(db_path):
    conn = db.init_db()
    db.upsert_items(
        conn, [{"Id": "a", "Name": "A", "Type": "Movie", "ProviderIds": {}}]
    )
    db.mark_error(conn, "a", "btttr.cc source returned an error")
    err, at = fetch_all(db_path, "SELECT last_error, error_at FROM posters")[0]
    assert err == "btttr.cc source returned an error" and at.endswith("+00:00")
    db.save_poster(conn, "a", None, "tag", None, name="A", type="Movie")
    assert fetch_all(db_path, "SELECT last_error, error_at FROM posters")[0] == (
        None,
        None,
    )


def test_mark_error_can_keep_the_first_timestamp(db_path):
    """A permanently missing poster keeps when it was first seen missing."""
    conn = db.init_db()
    db.upsert_items(
        conn, [{"Id": "a", "Name": "A", "Type": "Movie", "ProviderIds": {}}]
    )
    db.mark_error(conn, "a", "no poster at source", keep_at=True)
    first = fetch_all(db_path, "SELECT error_at FROM posters")[0][0]
    assert first.endswith("+00:00")

    db.mark_error(conn, "a", "no poster at source", keep_at=True)

    assert fetch_all(db_path, "SELECT last_error, error_at FROM posters")[0] == (
        "no poster at source",
        first,
    )


def test_keep_at_does_not_keep_the_timestamp_of_another_reason(db_path):
    """``keep_at`` preserves ``error_at`` only for the same reason.

    A row that failed to upload at T1 and is merely missing at T2 must not date
    "no poster at source" to T1: the GUI shows ``error_at`` as the last attempt.
    """
    old = "2000-01-01T00:00:00+00:00"
    conn = db.init_db()
    db.upsert_items(
        conn, [{"Id": "a", "Name": "A", "Type": "Movie", "ProviderIds": {}}]
    )
    db.mark_error(conn, "a", "Jellyfin upload failed")
    conn.execute("UPDATE posters SET error_at = ? WHERE item_id = 'a'", (old,))
    conn.commit()

    db.mark_error(conn, "a", "no poster at source", keep_at=True)

    reason, moved = fetch_all(db_path, "SELECT last_error, error_at FROM posters")[0]
    assert reason == "no poster at source"
    assert moved != old and moved.endswith("+00:00")

    # the same reason from then on is what ``keep_at`` is for
    db.mark_error(conn, "a", "no poster at source", keep_at=True)

    assert fetch_all(db_path, "SELECT last_error, error_at FROM posters")[0] == (
        "no poster at source",
        moved,
    )


def test_list_items_filters_and_paginates(db_path):
    conn = db.init_db()
    db.upsert_items(
        conn,
        [
            {"Id": "1", "Name": "Zulu", "Type": "Movie", "ProviderIds": {}},
            {"Id": "2", "Name": "alfa", "Type": "Series", "ProviderIds": {}},
            {"Id": "3", "Name": "Mike", "Type": "Movie", "ProviderIds": {}},
        ],
    )
    db.mark_error(conn, "3", "boom")
    rows, total = db.list_items(
        conn, offset=0, limit=2, q=None, type_=None, state="all"
    )
    assert total == 3 and [r["item_id"] for r in rows] == [
        "2",
        "3",
    ]  # name order, case-insensitive
    rows, total = db.list_items(
        conn, offset=0, limit=10, q="mik", type_="Movie", state="error"
    )
    assert total == 1 and rows[0]["item_id"] == "3"
    rows, total = db.list_items(
        conn, offset=2, limit=10, q=None, type_=None, state="all"
    )
    assert total == 3 and [r["item_id"] for r in rows] == ["1"]


def test_log_api_request_prunes_rows_older_than_the_retention_horizon(
    db_path, monkeypatch
):
    """``api_stats`` is written by an unauthenticated surface, so it ages out."""
    recent = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(db.API_STATS_SCHEMA)
        conn.execute(
            """
            INSERT INTO api_stats (endpoint, method, status, count, updated_at)
            VALUES ('/refresh', 'POST', 202, 99, '2020-01-01T00:00:00+00:00')
            """
        )
        conn.execute(
            """
            INSERT INTO api_stats (endpoint, method, status, count, updated_at)
            VALUES ('/status', 'GET', 200, 7, ?)
            """,
            (recent,),
        )
        conn.commit()
    finally:
        conn.close()
    # a fresh process would prune on its first write; the fixture's clock must
    # not be advanced by a request this test does not make. A sentinel of -inf
    # is "never pruned" regardless of where time.monotonic() starts, so the test
    # does not depend on host uptime the way 0.0 did on a freshly booted runner.
    monkeypatch.setattr(db, "_stats_last_prune", float("-inf"))

    db.log_api_request("/metrics", "GET", 200)

    rows = fetch_all(db_path, "SELECT endpoint, count FROM api_stats ORDER BY endpoint")
    assert ("/refresh", 99) not in rows
    assert ("/metrics", 1) in rows
    assert ("/status", 7) in rows


def test_log_api_request_skips_the_prune_within_the_hour(db_path, monkeypatch):
    """The retention check is hourly state, not a scan on every write."""
    monkeypatch.setattr(db, "_stats_last_prune", float("inf"))

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(db.API_STATS_SCHEMA)
        conn.execute(
            """
            INSERT INTO api_stats (endpoint, method, status, count, updated_at)
            VALUES ('/refresh', 'POST', 202, 1, '2020-01-01T00:00:00+00:00')
            """
        )
        conn.commit()
    finally:
        conn.close()

    db.log_api_request("/status", "GET", 200)

    assert fetch_all(
        db_path, "SELECT count FROM api_stats WHERE endpoint = '/refresh'"
    ) == [(1,)]

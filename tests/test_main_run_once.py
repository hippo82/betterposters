"""Tests for app.main.run_once: the update decision table.

Each test drives the real run_once loop with every collaborator replaced by a
recording stub (the ``run_env`` factory). Assertions are on the observable
outcome: the return code, the recordings, the SQLite rows and last_result.
"""

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from app import btttr, config, db, jellyfin, main, posters, settings

from tests.support import FakeResponse, FakeSession, fetch_all


def item(item_id, itype="Movie", imdb=None, name="Item"):
    provider_ids = {} if imdb is None else {"Imdb": imdb}
    return {
        "Id": item_id,
        "Type": itype,
        "Name": name,
        "ProviderIds": provider_ids,
    }


def seed(db_path, item_id, imdb_id, image_tag, etag):
    """A row as a previous run left it: fetched with the configured options.

    The hash is part of the row's state, and a row without one is deliberately
    treated as "generated with other options, refresh it" - so a fixture that
    wants the ordinary ETag path has to record the hash it was fetched with.
    """
    # Guard the fixture wiring: db.init_db() reads config.DB_PATH, so a row must
    # land in the path this test later queries.
    assert config.DB_PATH == db_path
    conn = db.init_db()
    try:
        options_hash = posters.options_hash(settings.load(conn).poster_options())
        db.save_poster(
            conn, item_id, imdb_id, image_tag, etag, options_hash=options_hash
        )
    finally:
        conn.close()


def fixed(status, data=None, etag=None):
    """A btttr response that ignores the request and always returns the same."""
    return lambda imdb_id, requested_etag: (status, data, etag)


def test_new_item_is_uploaded(run_env, db_path):
    env = run_env(
        items=[item("m1", imdb="tt1")],
        fresh_tags={"m1": "t1"},
        posters=fixed("changed", b"jpg", '"e1"'),
    )

    assert main.run_once(False) == 0

    assert env.calls["upload"] == [("m1", b"jpg")]
    assert fetch_all(db_path, "SELECT imdb_id, source_etag FROM posters") == [
        ("tt1", '"e1"')
    ]
    assert main.last_result["updated"] == 1
    assert main.last_result["updated_movies"] == 1


def test_new_item_records_fresh_tag(run_env, db_path):
    run_env(
        items=[item("m1", imdb="tt1")],
        fresh_tags={"m1": "tag1"},
        posters=fixed("changed", b"jpg", '"e1"'),
        fresh_tag="tag2",
    )

    assert main.run_once(False) == 0

    assert fetch_all(db_path, "SELECT image_tag FROM posters") == [("tag2",)]


def test_unchanged_and_same_tag_is_skipped(run_env, db_path):
    seed(db_path, "m1", "tt1", "t1", "e1")
    env = run_env(
        items=[item("m1", imdb="tt1")],
        fresh_tags={"m1": "t1"},
        posters=fixed("unchanged"),
    )

    assert main.run_once(False) == 0

    assert env.calls["upload"] == []
    assert main.last_result["skipped"] == 1
    assert main.last_result["updated"] == 0
    assert main.last_result["skipped_movies"] == 1


def test_unchanged_but_tag_changed_is_restored(run_env, db_path):
    seed(db_path, "m1", "tt1", "t1", '"e1"')
    responses = iter(
        [
            ("unchanged", None, '"e1"'),
            ("changed", b"restored", '"e2"'),
        ]
    )
    env = run_env(
        items=[item("m1", imdb="tt1")],
        fresh_tags={"m1": "t9"},
        posters=lambda imdb_id, etag: next(responses),
    )

    assert main.run_once(False) == 0

    assert env.calls["fetch"] == [("tt1", '"e1"'), ("tt1", None)]
    assert env.calls["upload"] == [("m1", b"restored")]
    assert main.last_result["updated"] == 1
    # The restore branch must persist the new Jellyfin tag, otherwise every
    # later run sees db_tag != current_tag and restores the same poster again.
    # The ETag stays db_etag ('"e1"'): the first request returned 304 for that
    # exact ETag, so the source had not changed; the unconditional refetch
    # cannot return a different ETag except under a race.
    assert fetch_all(db_path, "SELECT image_tag, source_etag FROM posters") == [
        ("t9", '"e1"')
    ]


def test_restore_upload_failure_keeps_the_row_unchanged(run_env, db_path, caplog):
    seed(db_path, "m1", "tt1", "t1", '"e1"')
    responses = iter(
        [
            ("unchanged", None, '"e1"'),
            ("changed", b"restored", '"e2"'),
        ]
    )
    run_env(
        items=[item("m1", imdb="tt1")],
        fresh_tags={"m1": "t9"},
        posters=lambda imdb_id, etag: next(responses),
        upload_ok=False,
    )

    with caplog.at_level(logging.ERROR):
        assert main.run_once(False) == 1

    assert main.last_result["errors"] == 1
    # A restore that never reached Jellyfin must not be recorded.
    assert fetch_all(
        db_path, "SELECT imdb_id, image_tag, source_etag FROM posters"
    ) == [("tt1", "t1", '"e1"')]
    assert "restore upload failed" in caplog.text


def test_source_error_counts_as_error_for_movie(run_env, caplog):
    env = run_env(
        items=[item("m1", imdb="tt1")],
        fresh_tags={"m1": "t1"},
        posters=fixed("error"),
    )

    with caplog.at_level(logging.ERROR):
        assert main.run_once(False) == 1

    assert env.calls["upload"] == []
    assert main.last_result["errors"] == 1
    assert main.last_result["errors_movies"] == 1
    assert "Update failed: Movie" in caplog.text


def test_source_error_counts_as_skipped_for_season(run_env, caplog):
    run_env(
        items=[item("s1", itype="Season", imdb="tt1")],
        fresh_tags={"s1": "t1"},
        posters=fixed("error"),
    )

    assert main.run_once(False) == 0

    assert main.last_result["skipped"] == 1
    assert main.last_result["errors"] == 0
    assert "Update failed" not in caplog.text


@pytest.mark.parametrize(
    ("itype", "row_error", "warnings"),
    [
        ("Movie", "no poster at source", 1),
        ("Series", "no poster at source", 1),
        # A season reuses its series poster, so the series row explains it and
        # the season row must not join the error list - nor repeat the log line.
        ("Season", None, 0),
    ],
)
def test_missing_source_poster_is_skipped_not_an_error(
    run_env, db_path, caplog, itype, row_error, warnings
):
    """No poster at the source is the library's state, not a failure.

    btttr.cc redirects to metahub for an id it has no poster for, and metahub
    answers 404. Nothing was uploadable, so every type skips, the run reports no
    errors, and the row that owns the poster records why it was skipped.
    """
    run_env(
        items=[item("m1", itype=itype, imdb="tt1", name="M1")],
        fresh_tags={"m1": "t1"},
        posters=fixed("missing"),
    )

    with caplog.at_level(logging.WARNING):
        assert main.run_once(False) == 0

    assert main.last_result["errors"] == 0
    assert main.last_result["skipped"] == 1
    assert main.MISSING_SOURCE == "no poster at source"
    assert fetch_all(db_path, "SELECT last_error FROM posters") == [(row_error,)]
    # one WARNING per missing poster, and no ERROR at all
    records = [r for r in caplog.records if "No poster at source" in r.getMessage()]
    assert [r.levelno for r in records] == [logging.WARNING] * warnings
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


def test_one_series_with_a_missing_poster_leaves_one_explained_row(run_env, db_path):
    """A series and its seasons share one missing poster: one row, not 1+N."""
    run_env(
        items=[
            item("s1", itype="Series", imdb="tt1", name="Show"),
            item("s1e1", itype="Season", imdb="tt1", name="Show S1"),
            item("s1e2", itype="Season", imdb="tt1", name="Show S2"),
        ],
        fresh_tags={"s1": "t1", "s1e1": "t1", "s1e2": "t1"},
        posters=fixed("missing"),
    )

    assert main.run_once(False) == 0

    assert main.last_result["errors"] == 0
    assert main.last_result["skipped"] == 3
    assert fetch_all(
        db_path, "SELECT item_id FROM posters WHERE last_error IS NOT NULL"
    ) == [("s1",)]


def test_one_series_with_a_missing_poster_logs_one_warning(run_env, caplog):
    """One log line per missing poster: the series owns it, its seasons repeat it.

    Every season inherits the series' IMDb id, so they all hit the same missing
    poster. Only the row that carries the explanation may report it.
    """
    run_env(
        items=[
            item("s1", itype="Series", imdb="tt1", name="Show"),
            item("s1e1", itype="Season", imdb="tt1", name="Show S1"),
            item("s1e2", itype="Season", imdb="tt1", name="Show S2"),
        ],
        fresh_tags={"s1": "t1", "s1e1": "t1", "s1e2": "t1"},
        posters=fixed("missing"),
    )

    with caplog.at_level(logging.WARNING):
        assert main.run_once(False) == 0

    records = [r for r in caplog.records if "No poster at source" in r.getMessage()]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert "Series 'Show'" in records[0].getMessage()
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


def test_a_repeat_run_keeps_the_first_missing_timestamp(run_env, db_path):
    """A permanently absent poster must not look like it failed again today."""
    run_env(
        items=[item("m1", imdb="tt1")],
        fresh_tags={"m1": "t1"},
        posters=fixed("missing"),
    )

    assert main.run_once(False) == 0
    first = fetch_all(db_path, "SELECT error_at FROM posters")[0][0]
    assert first.endswith("+00:00")

    assert main.run_once(False) == 0

    assert fetch_all(db_path, "SELECT error_at FROM posters")[0][0] == first


def test_a_run_whose_only_problem_is_a_missing_poster_reports_no_errors(
    run_env, db_path
):
    run_env(
        items=[item("m1", imdb="tt1"), item("m2", imdb="tt2")],
        fresh_tags={"m1": "t1", "m2": "t2"},
        posters=lambda imdb_id, etag: (
            ("missing", None, None) if imdb_id == "tt1" else ("changed", b"jpg", '"e2"')
        ),
    )

    assert main.run_once(False) == 0

    assert main.last_result["errors"] == 0
    assert main.last_result["updated"] == 1
    assert main.last_result["skipped"] == 1
    assert fetch_all(
        db_path, "SELECT item_id, last_error FROM posters ORDER BY item_id"
    ) == [("m1", "no poster at source"), ("m2", None)]


def test_update_item_skips_a_missing_source_poster(run_env, db_path, caplog):
    """The decision table alone: ``missing`` is a skip, never an error."""
    env = run_env()
    record = item("m1", imdb="tt1", name="M1")
    conn = db.init_db()
    try:
        db.upsert_items(conn, [record])
        with caplog.at_level(logging.WARNING):
            outcome = main.update_item(
                conn, record, "tt1", None, None, "missing", None, None, "t1"
            )
    finally:
        conn.close()

    assert outcome == "skipped"
    assert env.calls["upload"] == []
    assert fetch_all(db_path, "SELECT last_error FROM posters") == [
        ("no poster at source",)
    ]
    assert "No poster at source" in caplog.text
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


def test_update_item_skips_a_missing_poster_on_a_forced_retry(run_env, db_path, caplog):
    """A forced retry (the GUI button) must not turn ``missing`` into an error."""
    env = run_env()
    record = item("m1", imdb="tt1", name="M1")
    conn = db.init_db()
    try:
        db.upsert_items(conn, [record])
        with caplog.at_level(logging.WARNING):
            outcome = main.update_item(
                conn, record, "tt1", None, None, "missing", None, None, "t1", force=True
            )
    finally:
        conn.close()

    assert outcome == "skipped"
    assert env.calls["upload"] == []
    assert fetch_all(db_path, "SELECT last_error FROM posters") == [
        ("no poster at source",)
    ]
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


def test_retry_item_reports_a_missing_poster_as_skipped(run_env, db_path, caplog):
    """The other force entry point: the GUI's retry button, driven directly."""
    env = run_env(
        items=[item("m1", imdb="tt1", name="M1")],
        fresh_tags={"m1": "t1"},
        posters=fixed("missing"),
    )
    conn = db.init_db()
    try:
        db.upsert_items(conn, [item("m1", imdb="tt1", name="M1")])
    finally:
        conn.close()

    with caplog.at_level(logging.WARNING):
        result = main.retry_item("m1")

    assert result == {"status": "skipped"}
    assert env.calls["upload"] == []
    assert fetch_all(db_path, "SELECT last_error FROM posters") == [
        ("no poster at source",)
    ]
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


def test_restore_that_finds_no_source_poster_is_a_skip(run_env, db_path, caplog):
    """304 then 404 on the refetch: nothing to restore, and nothing failed."""
    seed(db_path, "m1", "tt1", "t1", '"e1"')
    responses = iter(
        [
            ("unchanged", None, '"e1"'),
            ("missing", None, None),
        ]
    )
    env = run_env(
        items=[item("m1", imdb="tt1")],
        fresh_tags={"m1": "t9"},
        posters=lambda imdb_id, etag: next(responses),
    )

    with caplog.at_level(logging.WARNING):
        assert main.run_once(False) == 0

    assert env.calls["upload"] == []
    assert main.last_result["errors"] == 0
    assert main.last_result["skipped"] == 1
    assert fetch_all(db_path, "SELECT last_error FROM posters") == [
        ("no poster at source",)
    ]
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


def test_a_restore_missing_for_a_season_does_not_mark_the_season(run_env, db_path):
    """Nothing is recorded for the season - and an older error does not survive."""
    seed(db_path, "s1e1", "tt1", "t1", '"e1"')
    conn = db.init_db()
    db.mark_error(conn, "s1e1", "restore upload failed (source status: error)")
    conn.close()
    responses = iter(
        [
            ("unchanged", None, '"e1"'),
            ("missing", None, None),
        ]
    )
    run_env(
        items=[item("s1e1", itype="Season", imdb="tt1")],
        fresh_tags={"s1e1": "t9"},
        posters=lambda imdb_id, etag: next(responses),
    )

    assert main.run_once(False) == 0

    assert main.last_result["errors"] == 0
    assert fetch_all(db_path, "SELECT last_error, error_at FROM posters") == [
        (None, None)
    ]


@pytest.mark.parametrize("status", ["missing", "error"])
def test_a_season_skip_clears_an_error_from_an_earlier_run(run_env, db_path, status):
    """A season row writes nothing, so a stale error must be cleared instead.

    The season reuses its series poster and records no reason of its own; while
    the poster stays absent nothing else touches the row, so without the clear
    it would sit in ``state=error`` forever with a reason no later run supports.
    """
    record = item("s1e1", itype="Season", imdb="tt1", name="Show S1")
    conn = db.init_db()
    db.upsert_items(conn, [record])
    db.mark_error(conn, "s1e1", "Jellyfin upload failed")
    conn.close()

    run_env(
        items=[record],
        fresh_tags={"s1e1": "t1"},
        posters=fixed(status),
    )

    assert main.run_once(False) == 0

    assert fetch_all(db_path, "SELECT last_error, error_at FROM posters") == [
        (None, None)
    ]
    conn = db.init_db()
    try:
        rows, total = db.list_items(
            conn, offset=0, limit=10, q=None, type_=None, state="error"
        )
    finally:
        conn.close()
    assert (rows, total) == ([], 0)


def test_series_type_counters_are_reported(run_env, db_path):
    seed(db_path, "s2", "tt2", "t2", '"e2"')
    run_env(
        items=[
            item("s1", itype="Series", imdb="tt1"),
            item("s2", itype="Series", imdb="tt2"),
            item("s3", itype="Series", imdb="tt3"),
        ],
        fresh_tags={"s1": "v1", "s2": "t2", "s3": "v3"},
        posters=lambda imdb_id, etag: {
            "tt1": ("changed", b"new", '"e1"'),
            "tt2": ("unchanged", None, etag),
            "tt3": ("error", None, None),
        }[imdb_id],
    )

    assert main.run_once(False) == 1

    assert main.last_result["updated_series"] == 1
    assert main.last_result["skipped_series"] == 1
    assert main.last_result["errors_series"] == 1
    assert main.last_result["updated"] == 1
    assert main.last_result["skipped"] == 1
    assert main.last_result["errors"] == 1


def test_item_without_imdb_is_ignored(run_env, db_path):
    seed(db_path, "m1", "tt1", "t1", "e1")
    env = run_env(
        items=[item("m1", imdb="")],
        fresh_tags={"m1": "t1"},
    )

    assert main.run_once(False) == 0

    assert env.calls["fetch"] == []
    assert main.last_result["updated"] == 0
    assert main.last_result["skipped"] == 0
    assert main.last_result["errors"] == 0
    assert fetch_all(db_path, "SELECT item_id FROM posters") == [("m1",)]


def test_force_fetches_without_etag(run_env, db_path):
    seed(db_path, "m1", "tt1", "t1", "e1")
    env = run_env(
        items=[item("m1", imdb="tt1")],
        fresh_tags={"m1": "t1"},
        posters=fixed("changed", b"x", '"e2"'),
    )

    assert main.run_once(True) == 0

    assert env.calls["fetch"] == [("tt1", None)]
    assert env.calls["upload"] == [("m1", b"x")]
    assert main.last_result["updated"] == 1
    assert fetch_all(db_path, "SELECT image_tag, source_etag FROM posters") == [
        ("t1", '"e2"')
    ]


def test_force_logs_error_when_upload_fails(run_env, db_path, caplog):
    seed(db_path, "m1", "tt1", "t1", "e1")
    run_env(
        items=[item("m1", imdb="tt1")],
        fresh_tags={"m1": "t1"},
        posters=fixed("changed", b"x", '"e2"'),
        upload_ok=False,
    )

    with caplog.at_level(logging.ERROR):
        assert main.run_once(True) == 1

    assert main.last_result["errors"] == 1
    assert fetch_all(
        db_path, "SELECT imdb_id, image_tag, source_etag FROM posters"
    ) == [("tt1", "t1", "e1")]
    assert "Jellyfin upload failed" in caplog.text


def test_upload_failure_on_changed_source_counts_as_error(run_env, db_path):
    run_env(
        items=[item("m1", imdb="tt1")],
        fresh_tags={"m1": "t1"},
        posters=fixed("changed", b"x", '"e1"'),
        upload_ok=False,
    )

    assert main.run_once(False) == 1

    assert main.last_result["errors"] == 1
    # The row exists because every library item is upserted before processing.
    assert fetch_all(db_path, "SELECT image_tag FROM posters") == [(None,)]
    assert fetch_all(db_path, "SELECT last_error FROM posters") == [("upload failed",)]


def test_missing_etag_keeps_previous_etag(run_env, db_path):
    seed(db_path, "m1", "tt1", "t1", "e1")
    run_env(
        items=[item("m1", imdb="tt1")],
        fresh_tags={"m1": "t1"},
        posters=fixed("changed", b"x", None),
    )

    assert main.run_once(False) == 0

    assert fetch_all(db_path, "SELECT source_etag FROM posters") == [("e1",)]


def test_empty_body_is_still_uploaded(run_env):
    env = run_env(
        items=[item("m1", imdb="tt1")],
        fresh_tags={"m1": "t1"},
        posters=fixed("changed", b"", None),
    )

    assert main.run_once(False) == 0

    assert env.calls["upload"] == [("m1", b"")]
    assert main.last_result["updated"] == 1


def test_jellyfin_unreachable_returns_1_without_pruning(run_env, db_path):
    seed(db_path, "m9", "tt9", "t9", "e9")
    run_env(items=None)

    assert main.run_once(False) == 1

    assert fetch_all(db_path, "SELECT item_id FROM posters") == [("m9",)]
    # No item failed: the run never reached one. The reason is the result's, so
    # it outlives the run, which the console only renders while one is running.
    assert main.last_result["errors"] == 0
    assert main.last_result["error_reason"] == "Jellyfin library unreachable"


def test_a_rejected_key_returns_1_and_leaves_the_database_alone(
    run_env, db_path, monkeypatch
):
    """A wrong key is a configuration error: same shape as "not configured"."""
    seed(db_path, "m9", "tt9", "t9", "e9")
    rows_before = fetch_all(db_path, "SELECT * FROM posters")
    run_env(items=[])

    def rejected(cfg=None):
        raise jellyfin.JellyfinAuthError("Jellyfin rejected the API key (HTTP 401)")

    monkeypatch.setattr(jellyfin, "get_media_items", rejected)

    assert main.run_once(False) == 1

    assert main.last_result["errors"] == 0
    assert main.last_result["updated"] == 0
    assert main.last_result["skipped"] == 0
    assert main.last_result["error_reason"] == "Jellyfin rejected the API key"
    assert main.progress["reason"] == "Jellyfin rejected the API key"
    assert main.progress["running"] is False
    # the library was never read, so nothing is upserted and nothing is pruned
    assert fetch_all(db_path, "SELECT * FROM posters") == rows_before


def test_tag_fetch_failure_returns_1_without_pruning(run_env, db_path):
    seed(db_path, "m9", "tt9", "t9", "e9")
    run_env(items=[item("m1", imdb="tt1")], fresh_tags=None)

    assert main.run_once(False) == 1

    assert fetch_all(db_path, "SELECT item_id FROM posters") == [("m9",)]
    assert main.last_result["errors"] == 0
    assert main.last_result["error_reason"] == "Jellyfin tag fetch failed"


def test_prunes_rows_missing_from_library(run_env, db_path):
    seed(db_path, "m1", "tt1", "t1", "e1")
    seed(db_path, "m2", "tt2", "t2", "e2")
    run_env(
        items=[item("m1", imdb="tt1")],
        fresh_tags={"m1": "t1"},
        posters=fixed("unchanged"),
    )

    assert main.run_once(False) == 0

    assert fetch_all(db_path, "SELECT item_id FROM posters") == [("m1",)]


def test_shutdown_stops_processing_but_still_prunes(run_env, db_path):
    seed(db_path, "m9", "tt9", "t9", "e9")
    env = run_env(
        items=[item("m1", imdb="tt1")],
        fresh_tags={"m1": "t1"},
        posters=fixed("changed", b"x", '"e1"'),
    )
    main.shutdown_event.set()

    assert main.run_once(False) == 0

    assert env.calls["upload"] == []
    # The stale row is pruned; the live item keeps a metadata-only row.
    assert fetch_all(db_path, "SELECT item_id, name, type, image_tag FROM posters") == [
        ("m1", "Item", "Movie", None)
    ]


def test_last_result_reports_totals_and_next_run(run_env, db_path):
    seed(db_path, "m2", "tt2", "t2", "e2")
    run_env(
        items=[item("m1", imdb="tt1"), item("m2", imdb="tt2")],
        fresh_tags={"m1": "t1", "m2": "t2"},
        posters=lambda imdb_id, etag: {
            "tt1": ("changed", b"jpg", '"e1"'),
            "tt2": ("unchanged", None, etag),
        }[imdb_id],
        run_interval_minutes=0,
    )

    assert main.run_once(False) == 0

    assert main.last_result["updated"] == 1
    assert main.last_result["skipped"] == 1
    assert main.last_result["errors"] == 0
    assert main.last_result["error_reason"] is None
    assert main.last_result["next_run_at"] is None
    assert isinstance(main.last_result["duration_seconds"], int)
    parsed = datetime.fromisoformat(main.last_result["last_run"])
    assert parsed.tzinfo is not None


def test_a_successful_run_clears_the_previous_failure_reason(run_env):
    """The status page must stop saying "unreachable" once a run gets through."""
    run_env(items=None)
    assert main.run_once(False) == 1
    assert main.last_result["error_reason"] == "Jellyfin library unreachable"

    run_env(items=[], fresh_tags={})

    assert main.run_once(False) == 0

    assert main.last_result["error_reason"] is None
    assert main.last_result["errors"] == 0


def test_next_run_at_is_set_in_continuous_mode(run_env):
    run_env(items=[], fresh_tags={}, run_interval_minutes=60)

    assert main.run_once(False) == 0

    next_run = main.last_result["next_run_at"]
    assert isinstance(next_run, str)
    assert datetime.fromisoformat(next_run) > datetime.now(timezone.utc)


def test_unicode_item_name_logs_without_error(run_env, caplog):
    run_env(
        items=[item("m1", imdb="tt1", name="Żółć 日本語")],
        fresh_tags={"m1": "t1"},
        posters=fixed("error"),
    )

    with caplog.at_level(logging.ERROR):
        assert main.run_once(False) == 1

    assert "Żółć" in caplog.text
    assert "日本語" in caplog.text


def test_seasons_only_library_is_a_noop(run_env):
    env = run_env(
        items=[item("s1", itype="Season")],
        fresh_tags={"s1": "t1"},
    )

    assert main.run_once(False) == 0

    assert env.calls["fetch"] == []
    assert env.calls["upload"] == []
    assert main.last_result["updated"] == 0


def test_run_once_clears_the_source_cache(run_env, monkeypatch):
    """A cached (imdb_id, etag) result must not survive into the next run.

    The cache is per-run state: a stale 'unchanged' entry would hide a poster
    that changed at the source between two scheduled runs.
    """
    cleared = []
    real_clear_cache = btttr.clear_cache

    def counting_clear_cache():
        cleared.append(None)
        real_clear_cache()

    monkeypatch.setattr(btttr, "clear_cache", counting_clear_cache)
    run_env(items=[], fresh_tags={})

    assert main.run_once(False) == 0

    assert len(cleared) == 1


def test_failed_first_fetch_still_appears_in_the_table(run_env, db_path):
    """A brand-new item whose very first fetch fails must still be listed.

    Before the run the item has no row at all; the failure must be recorded on
    the row the run creates, name/type included, so the GUI can show and retry
    it without waiting for a successful download.
    """
    run_env(
        items=[item("m1", imdb="tt1", name="M1")],
        fresh_tags={"m1": "t1"},
        posters=fixed("error"),
    )

    assert main.run_once(False) == 1

    row = fetch_all(db_path, "SELECT name, type, last_error FROM posters")[0]
    assert row[0] == "M1"
    assert row[1] == "Movie"
    assert row[2]


def test_progress_ends_at_total(report_progress, run_env):
    run_env(
        items=[item("m1", imdb="tt1"), item("m2", imdb="tt2")],
        fresh_tags={"m1": "t1", "m2": "t2"},
        posters=fixed("changed", b"jpg", '"e1"'),
    )

    assert main.run_once(False) == 0

    seen = report_progress.values
    # A run starts in the checking phase with every item still to check...
    assert seen[0]["running"] is True
    assert seen[0]["phase"] == "checking"
    assert seen[0]["total"] == 2
    assert [p["processed"] for p in seen if p["phase"] == "checking"] == [0, 1, 2]
    # ...restarts its counter when uploading begins, advancing per item...
    uploading = [p for p in seen if p["phase"] == "uploading"]
    assert uploading[0]["total"] == 2
    assert uploading[0]["processed"] == 0
    assert [p["processed"] for p in uploading] == [0, 1, 2]
    # ...and ends not running, with every item accounted for.
    assert seen[-1]["running"] is False
    assert seen[-1]["phase"] is None
    assert seen[-1]["processed"] == seen[-1]["total"] == 2


def test_progress_is_reset_when_a_collaborator_raises(run_env, monkeypatch):
    """An escaping exception must not leave the snapshot stuck at running."""
    run_env(
        items=[item("m1", imdb="tt1")],
        fresh_tags={"m1": "t1"},
        posters=fixed("changed", b"x", '"e1"'),
    )

    def explode(item_id, data, cfg=None):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(jellyfin, "upload_image", explode)

    with pytest.raises(RuntimeError):
        main.run_once(False)

    assert main.progress["running"] is False
    assert main.progress["phase"] is None


@pytest.mark.parametrize(
    ("status", "db_tag", "db_etag", "current_tag", "posters", "expected"),
    [
        ("changed", None, None, "t1", None, "updated"),
        ("unchanged", "t1", '"e1"', "t1", None, "skipped"),
        (
            "unchanged",
            "t1",
            '"e1"',
            "t9",
            fixed("changed", b"restored", '"e2"'),
            "updated",
        ),
        ("error", None, None, "t1", None, "error"),
    ],
    ids=["new", "unchanged-same-tag", "unchanged-tag-changed", "source-error"],
)
def test_update_item_returns_the_same_outcomes_as_run_once(
    run_env, db_path, status, db_tag, db_etag, current_tag, posters, expected
):
    """update_item classifies one item exactly as the old inline loop did."""
    env = run_env(posters=posters)
    assert config.DB_PATH == db_path
    conn = db.init_db()
    try:
        record = item("m1", imdb="tt1", name="M1")
        db.upsert_items(conn, [record])
        outcome = main.update_item(
            conn,
            record,
            "tt1",
            db_tag,
            db_etag,
            status,
            b"jpg" if status == "changed" else None,
            '"e2"',
            current_tag,
        )
    finally:
        conn.close()

    assert outcome == expected

    if expected == "updated":
        assert env.calls["upload"] == [
            ("m1", b"jpg" if status == "changed" else b"restored")
        ]
        assert fetch_all(db_path, "SELECT image_tag FROM posters") == [(current_tag,)]
        assert fetch_all(db_path, "SELECT last_error FROM posters") == [(None,)]
    elif expected == "skipped":
        assert env.calls["upload"] == []
        assert fetch_all(db_path, "SELECT image_tag, last_error FROM posters") == [
            (None, None)
        ]
    else:
        assert env.calls["upload"] == []
        assert fetch_all(db_path, "SELECT last_error FROM posters") == [
            ("btttr.cc source returned an error",)
        ]

    if status == "unchanged" and db_tag != current_tag:
        # the restore branch refetches the current source version unconditionally
        assert env.calls["fetch"] == [("tt1", None)]


@pytest.mark.parametrize(
    ("force", "status", "posters", "expected_etag", "options_hash", "expected_hash"),
    [
        (True, "changed", None, '"e2"', "x" * 16, "x" * 16),
        (False, "unchanged", fixed("changed", b"restored", '"e2"'), '"e1"', None, None),
        (False, "changed", None, '"e2"', "y" * 16, "y" * 16),
    ],
    ids=["force", "restore", "changed"],
)
def test_success_clears_a_previous_error(
    run_env, db_path, force, status, posters, expected_etag, options_hash, expected_hash
):
    """Every successful update path must clear the GUI's error state.

    save_poster only clears last_error/error_at when name/type are supplied,
    so all three success call sites pass them.

    Each path also stores the hash of the options it fetched with. A forced
    retry carries a different one here, because that is what a retry after an
    option change looks like; the restore path passes none, so the row keeps the
    hash it already had.
    """
    seed(db_path, "m1", "tt1", "old", '"e1"')
    conn = db.init_db()
    db.mark_error(conn, "m1", "boom")
    conn.close()
    assert fetch_all(db_path, "SELECT last_error FROM posters") == [("boom",)]

    env = run_env(posters=posters)
    conn = db.init_db()
    try:
        record = item("m1", imdb="tt1", name="M1")
        outcome = main.update_item(
            conn,
            record,
            "tt1",
            "t1",
            '"e1"',
            status,
            b"jpg",
            '"e2"',
            "t9",
            force=force,
            options_hash=options_hash,
        )
    finally:
        conn.close()

    assert outcome == "updated"
    assert env.calls["upload"] == [
        ("m1", b"restored" if status == "unchanged" else b"jpg")
    ]
    assert fetch_all(
        db_path, "SELECT last_error, error_at, image_tag, source_etag FROM posters"
    ) == [(None, None, "t9", expected_etag)]
    stored_hash = fetch_all(db_path, "SELECT options_hash FROM posters")
    if expected_hash is None:
        # ``None`` means "leave the stored hash alone", not "erase it"
        assert stored_hash == [(current_hash(),)]
    else:
        assert stored_hash == [(expected_hash,)]


def test_an_unchanged_item_loses_yesterdays_error(run_env, db_path):
    """A skip is a success the row must record, or the red state never clears.

    The item errored, the next run finds the source unchanged and Jellyfin
    showing our poster, so it uploads nothing - and without an explicit clear the
    row would keep ``last_error`` (and the console's red row) forever.
    """
    seed(db_path, "m1", "tt1", "t1", "e1")
    conn = db.init_db()
    db.mark_error(conn, "m1", "btttr.cc source returned an error")
    conn.close()
    assert fetch_all(db_path, "SELECT last_error FROM posters") == [
        ("btttr.cc source returned an error",)
    ]

    env = run_env(
        items=[item("m1", imdb="tt1")],
        fresh_tags={"m1": "t1"},
        posters=fixed("unchanged"),
    )

    assert main.run_once(False) == 0

    assert env.calls["upload"] == []
    assert main.last_result["skipped"] == 1
    assert fetch_all(db_path, "SELECT last_error, error_at FROM posters") == [
        (None, None)
    ]


# --- poster options: the stored hash decides whether to refresh ------------


def current_hash():
    """The hash of the options the settings row holds right now."""
    return posters.options_hash(settings.current().poster_options())


def test_options_changed_refreshes_a_poster_the_source_would_call_unchanged(
    run_env, db_path
):
    """A row generated with other options is refreshed, ETag or no ETag.

    Changing e.g. Quality Tags produces a different image at btttr.cc, but the
    row still holds the ETag of the old one. The request therefore carries no
    ``If-None-Match``: a 304 would carry no bytes to upload, and the poster on
    the server would stay wrong forever.
    """
    seed(db_path, "m1", "tt1", "t1", '"e1"')
    conn = db.init_db()
    conn.execute(
        "UPDATE posters SET options_hash = ? WHERE item_id = 'm1'", ("0" * 16,)
    )
    conn.commit()
    conn.close()
    env = run_env(
        items=[item("m1", imdb="tt1")],
        fresh_tags={"m1": "t1"},
        # the same ETag: the source believes nothing changed
        posters=fixed("changed", b"new", '"e1"'),
    )

    assert main.run_once(False) == 0

    assert env.calls["fetch"] == [("tt1", None)]
    assert env.calls["upload"] == [("m1", b"new")]
    assert fetch_all(db_path, "SELECT options_hash FROM posters") == [(current_hash(),)]
    assert main.last_result["updated"] == 1


def test_the_same_options_keep_the_conditional_fetch_and_skip(run_env, db_path):
    seed(db_path, "m1", "tt1", "t1", '"e1"')
    env = run_env(
        items=[item("m1", imdb="tt1")],
        fresh_tags={"m1": "t1"},
        posters=fixed("unchanged"),
    )

    assert main.run_once(False) == 0

    # the row was fetched with exactly these options, so its ETag still speaks
    assert env.calls["fetch"] == [("tt1", '"e1"')]
    assert env.calls["upload"] == []
    assert main.last_result["skipped"] == 1
    assert fetch_all(db_path, "SELECT options_hash FROM posters") == [(current_hash(),)]


def test_a_poster_fetched_with_the_run_options_records_their_hash(run_env, db_path):
    env = run_env(
        items=[item("m1", imdb="tt1")],
        fresh_tags={"m1": "t1"},
        posters=fixed("changed", b"jpg", '"e1"'),
    )

    assert main.run_once(False) == 0

    assert env.opts == [settings.current().poster_options()]
    assert fetch_all(db_path, "SELECT options_hash FROM posters") == [(current_hash(),)]


# --- a run keeps the snapshot it started with ------------------------------


def test_a_save_during_a_run_does_not_change_that_run(db_path, monkeypatch):
    """The run captured its snapshot first; the save reaches the next run."""
    conn = db.init_db()
    try:
        settings.save(
            {"jellyfin_url": "https://old.example", "jellyfin_api_key": "old-key"},
            conn,
        )
    finally:
        conn.close()

    fake = FakeSession([], post_responses=[FakeResponse(204)])
    monkeypatch.setattr(jellyfin, "SESSION", fake)
    monkeypatch.setattr(
        jellyfin, "get_media_items", lambda cfg=None: [item("m1", imdb="tt1")]
    )
    monkeypatch.setattr(
        jellyfin, "fetch_fresh_tags", lambda ids, cfg=None: {"m1": "t1"}
    )
    monkeypatch.setattr(
        jellyfin, "get_fresh_tag", lambda item_id, previous_tag=None, cfg=None: None
    )
    monkeypatch.setattr(config, "RUN_INTERVAL_MINUTES", 0)

    # The URL the run must ask for, taken before the save below can change it.
    run_url = posters.poster_url("tt1", settings.current().poster_options())
    run_hash = posters.options_hash(settings.current().poster_options())

    blocked = threading.Event()
    release = threading.Event()
    requested = []

    def blocked_fetch(imdb_id, etag=None, opts=None):
        blocked.set()
        assert release.wait(5), "the test never released the run"
        requested.append(posters.poster_url(imdb_id, opts))
        return "changed", b"jpg", '"e1"'

    monkeypatch.setattr(btttr, "fetch_poster", blocked_fetch)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(main.run_once, False)
        assert blocked.wait(5), "the run never reached the source"
        # a save lands while the run is in flight
        settings.save(
            {"poster_quality_tags": True, "jellyfin_url": "https://new.example"}
        )
        release.set()
        assert future.result(timeout=5) == 0

    # the save is live for the next run...
    assert settings.current().poster_quality_tags is True
    assert settings.current().jellyfin_url == "https://new.example"
    # ...and the run in flight asked for the old poster and the old server
    next_run_url = posters.poster_url("tt1", settings.current().poster_options())
    assert requested == [run_url]
    assert requested != [next_run_url]
    assert [call["url"] for call in fake.calls] == [
        "https://old.example/Items/m1/Images/Primary"
    ]
    # it stored the hash of the options it really used, so the next run refreshes
    stored = fetch_all(db_path, "SELECT options_hash FROM posters")
    assert stored == [(run_hash,)]
    assert stored != [(current_hash(),)]


# --- an unconfigured install ------------------------------------------------


def test_run_once_without_jellyfin_configuration_reports_and_writes_nothing(
    db_path, monkeypatch
):
    """A console install boots unconfigured: a run says so and leaves the DB alone."""
    monkeypatch.setattr(config, "RUN_INTERVAL_MINUTES", 0)
    conn = db.init_db()
    try:
        db.save_poster(conn, "m9", "tt9", "t9", '"e9"')
        settings.save({"jellyfin_url": ""}, conn)
    finally:
        conn.close()
    rows_before = fetch_all(db_path, "SELECT * FROM posters")

    def unreachable(*args, **kwargs):
        pytest.fail("an unconfigured run must not reach Jellyfin")

    monkeypatch.setattr(jellyfin, "get_media_items", unreachable)
    monkeypatch.setattr(jellyfin, "fetch_fresh_tags", unreachable)

    assert main.run_once(False) == 1

    assert main.last_result["errors"] == 0
    assert main.last_result["error_reason"] == "Jellyfin is not configured"
    assert main.last_result["updated"] == 0
    assert main.last_result["skipped"] == 0
    assert main.progress["reason"] == "Jellyfin is not configured"
    assert main.progress["running"] is False
    # the row is neither pruned (the library was never read) nor rewritten
    assert fetch_all(db_path, "SELECT * FROM posters") == rows_before


# --- the boot guard ---------------------------------------------------------


def unconfigured():
    return replace(settings.current(), jellyfin_url="", jellyfin_api_key="")


def test_a_cli_start_without_credentials_exits(db_path, monkeypatch):
    """No console to type the address into: the process has nothing to do."""
    conn = db.init_db()
    conn.execute(
        "UPDATE settings SET jellyfin_url = '', jellyfin_api_key = '' WHERE id = 1"
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(config, "GUI_PORT", "")

    def recording_exit(code=0):
        raise SystemExit(code)

    monkeypatch.setattr(main.sys, "exit", recording_exit)

    with pytest.raises(SystemExit) as raised:
        main.main()

    assert raised.value.code == 1


def test_a_console_start_without_credentials_warns_once_and_continues(
    monkeypatch, caplog
):
    monkeypatch.setattr(config, "GUI_PORT", "8081")

    with caplog.at_level(logging.WARNING):
        assert main._check_configuration(unconfigured()) is True

    warnings = [
        record for record in caplog.records if record.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert "Jellyfin is not configured" in caplog.text


def test_a_configured_install_says_nothing(monkeypatch, caplog):
    monkeypatch.setattr(config, "GUI_PORT", "")
    configured = replace(
        settings.current(),
        jellyfin_url="https://jelly.example/jellyfin",
        jellyfin_api_key="key",
    )

    with caplog.at_level(logging.WARNING):
        assert main._check_configuration(configured) is True

    assert caplog.records == []


# --- the editable interval ---------------------------------------------------


def test_a_hand_edited_zero_interval_cannot_spin_the_loop(run_env, db_path):
    """``save()`` refuses 0, so a 0 in the row means someone bypassed it.

    The sleep has to stay finite, and the published ``next_run_at`` has to be
    the time the loop will really wake up - the two read the same clamped value.
    """
    run_env(items=[], fresh_tags={}, run_interval_minutes=60)
    conn = db.init_db()
    conn.execute("UPDATE settings SET run_interval_minutes = 0 WHERE id = 1")
    conn.commit()
    conn.close()

    assert main.run_once(False) == 0

    assert main._interval_minutes() == 1
    next_run = datetime.fromisoformat(main.last_result["next_run_at"])
    remaining = (next_run - datetime.now(timezone.utc)).total_seconds()
    assert 0 < remaining <= 60


def test_a_forced_retry_fetches_and_records_the_same_options(run_env, db_path):
    """The retry must not read ``current()`` twice: one read feeds both calls.

    Otherwise a save landing between the fetch and the row write would pair this
    poster with the hash of an image it never requested.
    """
    seed(db_path, "m1", "tt1", "t1", '"e1"')
    env = run_env(
        items=[item("m1", imdb="tt1")],
        fresh_tags={"m1": "t1"},
        posters=fixed("changed", b"jpg", '"e2"'),
    )

    assert main.retry_item("m1") == {"status": "updated"}

    assert env.calls["upload"] == [("m1", b"jpg")]
    assert env.opts and env.opts[0] is not None, "the retry fetched without options"
    assert fetch_all(db_path, "SELECT options_hash FROM posters") == [
        (posters.options_hash(env.opts[0]),)
    ]

"""Tests for app.main.run_once: the update decision table.

Each test drives the real run_once loop with every collaborator replaced by a
recording stub (the ``run_env`` factory). Assertions are on the observable
outcome: the return code, the recordings, the SQLite rows and last_result.
"""

import logging
from datetime import datetime, timezone

from app import btttr, config, db, main

from tests.support import fetch_all


def item(item_id, itype="Movie", imdb=None, name="Item"):
    provider_ids = {} if imdb is None else {"Imdb": imdb}
    return {
        "Id": item_id,
        "Type": itype,
        "Name": name,
        "ProviderIds": provider_ids,
    }


def seed(db_path, item_id, imdb_id, image_tag, etag):
    # Guard the fixture wiring: db.init_db() reads config.DB_PATH, so a row must
    # land in the path this test later queries.
    assert config.DB_PATH == db_path
    conn = db.init_db()
    db.save_poster(conn, item_id, imdb_id, image_tag, etag)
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
    assert "force upload failed" in caplog.text


def test_upload_failure_on_changed_source_counts_as_error(run_env, db_path):
    run_env(
        items=[item("m1", imdb="tt1")],
        fresh_tags={"m1": "t1"},
        posters=fixed("changed", b"x", '"e1"'),
        upload_ok=False,
    )

    assert main.run_once(False) == 1

    assert main.last_result["errors"] == 1
    assert fetch_all(db_path, "SELECT item_id FROM posters") == []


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
    assert main.last_result["errors"] == 1


def test_tag_fetch_failure_returns_1_without_pruning(run_env, db_path):
    seed(db_path, "m9", "tt9", "t9", "e9")
    run_env(items=[item("m1", imdb="tt1")], fresh_tags=None)

    assert main.run_once(False) == 1

    assert fetch_all(db_path, "SELECT item_id FROM posters") == [("m9",)]
    assert main.last_result["errors"] == 1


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
    assert fetch_all(db_path, "SELECT item_id FROM posters") == []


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
    assert main.last_result["next_run_at"] is None
    assert isinstance(main.last_result["duration_seconds"], int)
    parsed = datetime.fromisoformat(main.last_result["last_run"])
    assert parsed.tzinfo is not None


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

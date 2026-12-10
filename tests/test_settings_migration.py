"""Tests for the phase-2 schema: settings, api tokens and the migration.

Everything here runs through ``init_db()``, because that is the only caller in
production: it runs on every start and on every retry, so each migration step
has to be safe to repeat. The tests therefore assert the *second* call as much
as the first.
"""

import logging
import os
import sqlite3
import stat
from hashlib import sha256

import pytest

from app import config, db, posters

from tests.support import fetch_all

SETTINGS_COLUMNS = [
    "id",
    "jellyfin_url",
    "jellyfin_api_key",
    "poster_lang",
    "poster_trend_tags",
    "poster_quality_tags",
    "poster_show_genre",
    "poster_show_rating",
    "poster_age_rating",
    "poster_rating_source",
    "update_seasons",
    "check_workers",
    "run_interval_minutes",
    "api_rate_limit",
    "api_global_refresh_limit",
    "api_status_rate_limit",
    "auth_fail_limit",
    "auth_lockout_minutes",
    "revision",
]

TOKEN_COLUMNS = [
    "id",
    "name",
    "prefix",
    "token_hash",
    "source",
    "created_at",
    "last_used_at",
    "revoked_at",
]


def _settings(db_file):
    """The single settings row as a dict; fails loudly when it is missing."""
    conn = sqlite3.connect(db_file)
    conn.row_factory = sqlite3.Row
    try:
        return dict(conn.execute("SELECT * FROM settings").fetchone())
    finally:
        conn.close()


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


def test_init_db_creates_the_settings_api_tokens_and_meta_tables(db_path):
    db.init_db().close()

    assert [r[1] for r in fetch_all(db_path, "PRAGMA table_info(settings)")] == (
        SETTINGS_COLUMNS
    )
    assert [r[1] for r in fetch_all(db_path, "PRAGMA table_info(api_tokens)")] == (
        TOKEN_COLUMNS
    )
    assert [r[1] for r in fetch_all(db_path, "PRAGMA table_info(meta)")] == [
        "key",
        "value",
    ]


def test_the_settings_row_is_the_legacy_options_by_default(db_path, monkeypatch):
    """Defaults must reproduce the pre-options URL: no quality, no age, ``avg``.

    The language is the one seeded from ``POSTER_LANG``, never a hardcoded
    ``en``; here it is pinned so a developer's .env cannot decide the result.
    """
    monkeypatch.setattr(config, "POSTER_LANG", "en")
    db.init_db().close()

    row = _settings(db_path)
    assert row["id"] == 1
    assert row["poster_lang"] == "en"
    assert row["poster_trend_tags"] == 1
    assert row["poster_quality_tags"] == 0
    assert row["poster_show_genre"] == 1
    assert row["poster_show_rating"] == 1
    assert row["poster_age_rating"] == 0
    assert row["poster_rating_source"] == "avg"
    assert row["revision"] == 0


def test_seeding_takes_its_values_from_the_environment(db_path, monkeypatch):
    monkeypatch.setattr(config, "SERVER_URL", "https://jelly.example/jellyfin")
    monkeypatch.setattr(config, "API_KEY", "key-from-env")
    monkeypatch.setattr(config, "POSTER_LANG", "pl")
    monkeypatch.setattr(config, "UPDATE_SEASONS", False)
    monkeypatch.setattr(config, "CHECK_WORKERS", 7)
    monkeypatch.setattr(config, "RUN_INTERVAL_MINUTES", 30)
    monkeypatch.setattr(config, "API_RATE_LIMIT", 9)
    monkeypatch.setattr(config, "API_GLOBAL_REFRESH_LIMIT", 19)
    monkeypatch.setattr(config, "API_STATUS_RATE_LIMIT", 29)
    monkeypatch.setattr(config, "AUTH_FAIL_LIMIT", 4)
    monkeypatch.setattr(config, "AUTH_LOCKOUT_MINUTES", 15)

    db.init_db().close()

    assert _settings(db_path) == {
        "id": 1,
        "jellyfin_url": "https://jelly.example/jellyfin",
        "jellyfin_api_key": "key-from-env",
        "poster_lang": "pl",
        "poster_trend_tags": 1,
        "poster_quality_tags": 0,
        "poster_show_genre": 1,
        "poster_show_rating": 1,
        "poster_age_rating": 0,
        "poster_rating_source": "avg",
        "update_seasons": 0,
        "check_workers": 7,
        "run_interval_minutes": 30,
        "api_rate_limit": 9,
        "api_global_refresh_limit": 19,
        "api_status_rate_limit": 29,
        "auth_fail_limit": 4,
        "auth_lockout_minutes": 15,
        "revision": 0,
    }


def test_seeding_runs_once_and_never_overwrites_a_saved_row(db_path, monkeypatch):
    """``init_db`` runs on every start and retry: a saved value must survive."""
    monkeypatch.setattr(config, "SERVER_URL", "https://first.example")
    db.init_db().close()

    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE settings SET jellyfin_url = ?, revision = 3 WHERE id = 1",
        ("https://edited.example",),
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(config, "SERVER_URL", "https://second.example")
    db.init_db().close()

    assert fetch_all(db_path, "SELECT COUNT(*) FROM settings") == [(1,)]
    row = _settings(db_path)
    assert row["jellyfin_url"] == "https://edited.example"
    assert row["revision"] == 3


def test_an_unknown_poster_lang_falls_back_to_en_with_a_warning(
    db_path, monkeypatch, caplog
):
    monkeypatch.setattr(config, "POSTER_LANG", "xx")

    with caplog.at_level(logging.WARNING, logger="app.db"):
        db.init_db().close()

    assert _settings(db_path)["poster_lang"] == "en"
    assert any("POSTER_LANG" in message for message in _warnings(caplog))


def test_a_known_language_is_stored_lowercase(db_path, monkeypatch):
    monkeypatch.setattr(config, "POSTER_LANG", "PL")

    db.init_db().close()

    assert _settings(db_path)["poster_lang"] == "pl"


@pytest.mark.parametrize(
    ("attribute", "value", "column", "expected"),
    [
        ("CHECK_WORKERS", 0, "check_workers", 10),
        ("CHECK_WORKERS", 51, "check_workers", 10),
        ("API_RATE_LIMIT", 0, "api_rate_limit", 5),
        ("API_GLOBAL_REFRESH_LIMIT", 0, "api_global_refresh_limit", 20),
        ("API_STATUS_RATE_LIMIT", 0, "api_status_rate_limit", 30),
        ("AUTH_FAIL_LIMIT", 0, "auth_fail_limit", 5),
        ("AUTH_LOCKOUT_MINUTES", 0, "auth_lockout_minutes", 10),
        ("RUN_INTERVAL_MINUTES", -5, "run_interval_minutes", 60),
    ],
)
def test_a_value_below_or_above_its_range_falls_back_to_the_default(
    db_path, monkeypatch, caplog, attribute, value, column, expected
):
    monkeypatch.setattr(config, attribute, value)

    with caplog.at_level(logging.WARNING, logger="app.db"):
        db.init_db().close()

    assert _settings(db_path)[column] == expected
    assert any(attribute in message for message in _warnings(caplog))


def test_the_one_shot_interval_is_kept_out_of_the_settings_row(db_path, monkeypatch):
    """``0`` selects one-shot mode; it is a process lifetime, not a setting."""
    monkeypatch.setattr(config, "RUN_INTERVAL_MINUTES", 0)

    db.init_db().close()

    assert _settings(db_path)["run_interval_minutes"] == 60


def test_the_env_token_is_imported_once(db_path, monkeypatch):
    monkeypatch.setattr(config, "API_TOKEN", "abc12345-xyz")

    db.init_db().close()
    db.init_db().close()

    assert fetch_all(
        db_path, "SELECT name, prefix, token_hash, source, revoked_at FROM api_tokens"
    ) == [
        (
            "env-import",
            "abc12345",
            sha256(b"abc12345-xyz").hexdigest(),
            "env",
            None,
        )
    ]
    assert (
        fetch_all(db_path, "SELECT value FROM meta WHERE key = 'env_token_imported'")
        != []
    )


def test_a_revoked_env_token_is_not_resurrected(db_path, monkeypatch):
    monkeypatch.setattr(config, "API_TOKEN", "abc12345-xyz")
    db.init_db().close()

    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE api_tokens SET revoked_at = '2026-01-01T00:00:00+00:00'")
    conn.commit()
    conn.close()

    db.init_db().close()

    assert fetch_all(db_path, "SELECT COUNT(*) FROM api_tokens") == [(1,)]
    assert fetch_all(db_path, "SELECT revoked_at FROM api_tokens") == [
        ("2026-01-01T00:00:00+00:00",)
    ]


def test_without_an_env_token_nothing_is_imported_or_marked(db_path, monkeypatch):
    """An empty ``API_TOKEN`` leaves the import open for a later deployment."""
    monkeypatch.setattr(config, "API_TOKEN", "")

    db.init_db().close()

    assert fetch_all(db_path, "SELECT * FROM api_tokens") == []
    assert (
        fetch_all(db_path, "SELECT * FROM meta WHERE key = 'env_token_imported'") == []
    )


def test_an_env_token_set_after_the_first_boot_is_imported_once(db_path, monkeypatch):
    """The absent marker is what keeps a later deployment's token importable."""
    monkeypatch.setattr(config, "API_TOKEN", "")
    db.init_db().close()
    assert fetch_all(db_path, "SELECT * FROM api_tokens") == []

    monkeypatch.setattr(config, "API_TOKEN", "abc12345-xyz")
    db.init_db().close()
    db.init_db().close()

    assert fetch_all(db_path, "SELECT name, source FROM api_tokens") == [
        ("env-import", "env")
    ]
    assert (
        fetch_all(db_path, "SELECT * FROM meta WHERE key = 'env_token_imported'") != []
    )


def test_a_lost_marker_cannot_duplicate_the_env_token(db_path, monkeypatch):
    """``INSERT OR IGNORE`` reports zero rows, so the marker is still set once."""
    monkeypatch.setattr(config, "API_TOKEN", "abc12345-xyz")
    conn = db.init_db()
    conn.execute("DELETE FROM meta WHERE key = 'env_token_imported'")
    conn.commit()

    assert db.import_env_token(conn) is False

    assert fetch_all(db_path, "SELECT COUNT(*) FROM api_tokens") == [(1,)]
    assert (
        fetch_all(db_path, "SELECT * FROM meta WHERE key = 'env_token_imported'") != []
    )
    conn.close()


def test_backfill_stamps_only_the_rows_without_a_hash(db_path, monkeypatch):
    monkeypatch.setattr(config, "POSTER_LANG", "en")
    conn = db.init_db()
    conn.execute("DELETE FROM meta WHERE key = 'options_hash_backfilled'")
    conn.executemany(
        "INSERT INTO posters (item_id, imdb_id, image_tag, options_hash) "
        "VALUES (?, ?, ?, ?)",
        [("old", "tt1", "tag1", None), ("done", "tt2", "tag2", "deadbeefdeadbeef")],
    )
    conn.commit()
    conn.close()

    db.init_db().close()

    assert dict(fetch_all(db_path, "SELECT item_id, options_hash FROM posters")) == {
        "old": posters.options_hash(posters.PosterOptions()),
        "done": "deadbeefdeadbeef",
    }


def test_the_backfill_skips_rows_whose_poster_was_never_fetched(db_path, monkeypatch):
    """A pre-upgrade row without an ``image_tag`` has no poster to re-upload.

    Stamping it would make the first run treat the row as already generated
    with the current options and skip it forever.
    """
    monkeypatch.setattr(config, "POSTER_LANG", "en")
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE posters (item_id TEXT PRIMARY KEY, imdb_id TEXT, "
        "image_tag TEXT, source_etag TEXT, updated_at TEXT)"
    )
    conn.executemany(
        "INSERT INTO posters (item_id, imdb_id, image_tag) VALUES (?, ?, ?)",
        [("fetched", "tt1", "tag1"), ("never", "tt2", None)],
    )
    conn.commit()
    conn.close()

    db.init_db().close()

    assert dict(fetch_all(db_path, "SELECT item_id, options_hash FROM posters")) == {
        "fetched": posters.options_hash(posters.PosterOptions()),
        "never": None,
    }


def test_a_fetched_row_added_after_the_backfill_is_left_for_the_run(
    db_path, monkeypatch
):
    """The marker makes the backfill a one-off; a later ``NULL`` hash heals in the run.

    A row written after the migration has no hash, so the run's ``row hash !=
    current hash`` comparison already treats it as "generated with other
    options" and refetches it once - re-running the backfill would instead
    stamp it as current and skip it.
    """
    monkeypatch.setattr(config, "POSTER_LANG", "en")
    conn = db.init_db()
    conn.execute("INSERT INTO posters (item_id, image_tag) VALUES ('late', 'tag1')")
    conn.commit()
    conn.close()

    db.init_db().close()

    assert fetch_all(db_path, "SELECT options_hash FROM posters") == [(None,)]
    assert (
        fetch_all(db_path, "SELECT * FROM meta WHERE key = 'options_hash_backfilled'")
        != []
    )


def test_the_backfilled_hash_uses_the_seeded_language(db_path, monkeypatch):
    """A Polish install must not re-upload its library: the hash carries ``pl``."""
    monkeypatch.setattr(config, "POSTER_LANG", "pl")
    conn = db.init_db()
    conn.execute("DELETE FROM meta WHERE key = 'options_hash_backfilled'")
    conn.execute("INSERT INTO posters (item_id, image_tag) VALUES ('old', 'tag1')")
    conn.commit()
    conn.close()

    db.init_db().close()

    assert fetch_all(db_path, "SELECT options_hash FROM posters") == [
        (posters.options_hash(posters.PosterOptions(lang="pl")),)
    ]


def test_the_database_file_is_readable_by_its_owner_only(db_path):
    db.init_db().close()

    assert stat.S_IMODE(os.stat(db_path).st_mode) == 0o600


def test_the_database_is_private_before_the_key_is_written(db_path, monkeypatch):
    """``sqlite3.connect`` creates 0644; the mode must be fixed before seeding."""
    seen = []
    seed_settings = db.seed_settings

    def observe(conn):
        seen.append(stat.S_IMODE(os.stat(db_path).st_mode))
        return seed_settings(conn)

    monkeypatch.setattr(db, "seed_settings", observe)

    db.init_db().close()

    assert seen == [0o600]


def test_an_unwritable_path_does_not_stop_the_boot(tmp_path, monkeypatch):
    """The volume may be a bind mount that refuses ``chmod``; boot anyway."""

    def refuse(path, mode):
        raise PermissionError(1, "Operation not permitted", path)

    path = str(tmp_path / "test.db")
    monkeypatch.setattr(config, "DB_PATH", path)
    monkeypatch.setattr(db.os, "chmod", refuse)

    db.init_db().close()

    assert os.path.isfile(path)

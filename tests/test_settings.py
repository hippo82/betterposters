"""Tests for app.settings: the immutable snapshot, validation and live apply.

The behavioural pins are the three that a later refactor could quietly break:
``current()`` before ``load()`` answers with the seeded defaults, ``save()``
bumps the revision and swaps in exactly one new object, and a snapshot captured
before a save is still the old configuration afterwards. Everything else here
is the per-field validation table and the "nothing is written" guarantees.
"""

import dataclasses
import logging
import sqlite3
from dataclasses import fields

import pytest

from app import config, db, settings
from app.posters import PosterOptions

from tests.support import fetch_all

# Every value the seed reads from the environment, pinned to the column default
# so a developer's .env (POSTER_LANG, SERVER_URL, API_KEY) cannot decide what a
# test asserts.
_FRESH_INSTALL_ENV = {
    "SERVER_URL": db.SETTINGS_DEFAULTS["jellyfin_url"],
    "API_KEY": db.SETTINGS_DEFAULTS["jellyfin_api_key"],
    "POSTER_LANG": db.SETTINGS_DEFAULTS["poster_lang"],
    "UPDATE_SEASONS": bool(db.SETTINGS_DEFAULTS["update_seasons"]),
    "CHECK_WORKERS": db.SETTINGS_DEFAULTS["check_workers"],
    "RUN_INTERVAL_MINUTES": db.SETTINGS_DEFAULTS["run_interval_minutes"],
    "API_RATE_LIMIT": db.SETTINGS_DEFAULTS["api_rate_limit"],
    "API_GLOBAL_REFRESH_LIMIT": db.SETTINGS_DEFAULTS["api_global_refresh_limit"],
    "API_STATUS_RATE_LIMIT": db.SETTINGS_DEFAULTS["api_status_rate_limit"],
    "AUTH_FAIL_LIMIT": db.SETTINGS_DEFAULTS["auth_fail_limit"],
    "AUTH_LOCKOUT_MINUTES": db.SETTINGS_DEFAULTS["auth_lockout_minutes"],
    "API_TOKEN": "",
}


@pytest.fixture(autouse=True)
def before_the_first_load(monkeypatch):
    """Every test starts the way a fresh process does: no snapshot loaded yet."""
    monkeypatch.setattr(settings, "_current", None)


@pytest.fixture
def seeded(db_path, monkeypatch):
    """A freshly seeded database on a pinned "fresh install" environment."""
    for name, value in _FRESH_INSTALL_ENV.items():
        monkeypatch.setattr(config, name, value)
    db.init_db().close()
    return db_path


def _row(db_file):
    """The single settings row as a dict, for the assertions on stored data."""
    conn = sqlite3.connect(db_file)
    conn.row_factory = sqlite3.Row
    try:
        return dict(conn.execute("SELECT * FROM settings WHERE id = 1").fetchone())
    finally:
        conn.close()


# --- the snapshot before and after load() ---------------------------------


def test_current_before_load_returns_the_seeded_defaults():
    cfg = settings.current()

    assert cfg.jellyfin_url == db.SETTINGS_DEFAULTS["jellyfin_url"]
    assert cfg.jellyfin_api_key == db.SETTINGS_DEFAULTS["jellyfin_api_key"]
    assert cfg.poster_lang == db.SETTINGS_DEFAULTS["poster_lang"]
    assert cfg.check_workers == db.SETTINGS_DEFAULTS["check_workers"]
    assert cfg.revision == 0


def test_the_snapshot_flags_are_real_booleans_not_stored_ints():
    cfg = settings.current()

    for name in (
        "poster_trend_tags",
        "poster_quality_tags",
        "poster_show_genre",
        "poster_show_rating",
        "poster_age_rating",
        "update_seasons",
    ):
        assert isinstance(getattr(cfg, name), bool), name


def test_current_does_not_open_the_database(tmp_path, monkeypatch):
    """The defaults are answered from the seed table, never from a connection."""
    path = tmp_path / "absent.db"
    monkeypatch.setattr(config, "DB_PATH", str(path))

    assert settings.current().revision == 0
    assert not path.exists()


def test_the_dataclass_is_exactly_the_settings_row(db_path, seeded):
    columns = [row[1] for row in fetch_all(db_path, "PRAGMA table_info(settings)")]

    assert [field.name for field in fields(settings.Settings)] == [
        column for column in columns if column != "id"
    ]


def test_a_snapshot_cannot_be_modified():
    cfg = settings.current()

    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.poster_lang = "pl"  # type: ignore[misc]


def test_the_api_key_is_kept_out_of_repr_and_str():
    """A snapshot ends up in a log or a traceback; the secret must not."""
    cfg = dataclasses.replace(settings.current(), jellyfin_api_key="sample-key-value")

    assert "sample-key-value" not in repr(cfg)
    assert "sample-key-value" not in str(cfg)
    # the writer still needs the value: only the displayed form omits it
    assert dataclasses.asdict(cfg)["jellyfin_api_key"] == "sample-key-value"


def test_load_reads_the_seeded_row(db_path, monkeypatch):
    monkeypatch.setattr(config, "SERVER_URL", "https://jelly.example/jellyfin")
    monkeypatch.setattr(config, "API_KEY", "key-from-the-environment")
    monkeypatch.setattr(config, "POSTER_LANG", "pl")
    monkeypatch.setattr(config, "CHECK_WORKERS", 7)
    db.init_db().close()

    cfg = settings.load()

    assert cfg.jellyfin_url == "https://jelly.example/jellyfin"
    assert cfg.jellyfin_api_key == "key-from-the-environment"
    assert cfg.poster_lang == "pl"
    assert cfg.check_workers == 7
    assert cfg.revision == 0


def test_load_is_idempotent_and_publishes_the_snapshot(db_path, seeded):
    first = settings.load()
    second = settings.load()

    assert first == second
    assert settings.current() is second


def test_load_leaves_a_caller_connection_open(db_path, seeded):
    conn = db.init_db()

    cfg = settings.load(conn)

    assert conn.execute("SELECT 1").fetchone() == (1,)
    assert cfg == settings.current()
    conn.close()


def test_load_without_a_row_returns_the_defaults_and_warns(db_path, seeded, caplog):
    conn = sqlite3.connect(db_path)
    conn.execute("DELETE FROM settings")
    conn.commit()
    conn.close()

    with caplog.at_level(logging.WARNING, logger="app.settings"):
        cfg = settings.load()

    assert cfg == settings.current()
    assert cfg.revision == 0
    assert cfg.poster_lang == db.SETTINGS_DEFAULTS["poster_lang"]
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


# --- save(): revision, persistence, the swap ------------------------------


def test_save_bumps_the_revision_and_current_reflects_it(db_path, seeded):
    saved = settings.save({"poster_lang": "pl"})

    assert saved.poster_lang == "pl"
    assert saved.revision == 1
    assert settings.current() is saved
    row = _row(db_path)
    assert row["poster_lang"] == "pl"
    assert row["revision"] == 1


def test_every_save_bumps_the_revision_by_exactly_one(db_path, seeded):
    settings.save({"poster_lang": "pl"})
    saved = settings.save({"poster_lang": "de"})

    assert saved.revision == 2
    assert _row(db_path)["revision"] == 2


def test_save_writes_only_the_keys_it_is_given(db_path, seeded):
    before = _row(db_path)

    settings.save({"check_workers": 3})

    after = _row(db_path)
    assert {key for key in before if before[key] != after[key]} == {
        "check_workers",
        "revision",
    }


def test_save_without_a_connection_uses_the_configured_path(db_path, seeded):
    settings.save({"poster_lang": "de"})

    assert _row(db_path)["poster_lang"] == "de"


def test_save_leaves_a_caller_connection_open(db_path, seeded):
    conn = db.init_db()

    settings.save({"poster_lang": "pl"}, conn)

    assert conn.execute("SELECT 1").fetchone() == (1,)
    assert _row(db_path)["poster_lang"] == "pl"
    conn.close()


def test_save_before_the_row_exists_creates_it(db_path, seeded):
    """``save()`` on an unseeded database writes the row instead of no-op."""
    conn = sqlite3.connect(db_path)
    conn.execute("DELETE FROM settings")
    conn.commit()
    conn.close()

    saved = settings.save({"poster_lang": "pl", "check_workers": 2})

    row = _row(db_path)
    assert saved.revision == 1
    assert row["poster_lang"] == "pl"
    assert row["check_workers"] == 2
    assert row["api_rate_limit"] == db.SETTINGS_DEFAULTS["api_rate_limit"]


def test_an_empty_patch_writes_nothing(db_path, seeded):
    before = _row(db_path)

    assert settings.save({}) == settings.current()
    assert _row(db_path) == before


def test_an_empty_patch_reads_the_row_not_a_stale_snapshot(seeded, monkeypatch):
    """A patch with nothing to write must still answer from the database.

    ``current()`` is the defaults before the first ``load()``; a PATCH that
    changes nothing (the GUI sends one when only the blank secret field was
    touched) has to report the stored values, not those defaults.
    """
    settings.save({"poster_lang": "pl"})
    monkeypatch.setattr(settings, "_current", None)  # a process that never loaded

    returned = settings.save({"jellyfin_api_key": ""})

    assert returned.poster_lang == "pl"
    assert returned.revision == 1


def test_a_blank_api_key_keeps_the_stored_one_and_writes_nothing(db_path, seeded):
    """Blank means "unchanged" (the API layer's rule, honoured here): a form
    that leaves the secret field empty must not wipe or rewrite it."""
    settings.save({"jellyfin_api_key": "stored-key"})
    before = _row(db_path)

    saved = settings.save({"jellyfin_api_key": ""})

    assert saved.jellyfin_api_key == "stored-key"
    assert _row(db_path) == before
    assert saved.revision == before["revision"]


def test_save_can_replace_the_api_key(db_path, seeded):
    settings.load()

    saved = settings.save({"jellyfin_api_key": "replacement-key"})

    assert saved.jellyfin_api_key == "replacement-key"
    assert _row(db_path)["jellyfin_api_key"] == "replacement-key"


def test_a_captured_snapshot_survives_a_save(db_path, seeded):
    captured = settings.load()

    settings.save({"poster_lang": "pl", "check_workers": 3})

    assert captured.poster_lang == db.SETTINGS_DEFAULTS["poster_lang"]
    assert captured.check_workers == db.SETTINGS_DEFAULTS["check_workers"]
    assert captured.revision == 0
    assert settings.current() is not captured
    assert settings.current().poster_lang == "pl"


class _CommitFails:
    """Connection proxy whose ``commit`` fails, as a full disk would.

    ``sqlite3.Connection`` does not allow patching an attribute, and a real
    commit failure needs a real I/O fault; delegating everything else keeps the
    write path itself under test.
    """

    def __init__(self, conn):
        self._conn = conn

    @property
    def in_transaction(self):
        return self._conn.in_transaction

    def execute(self, sql, parameters=()):
        return self._conn.execute(sql, parameters)

    def commit(self):
        raise sqlite3.OperationalError("disk I/O error")


class _UpdateFails:
    """Connection proxy whose ``UPDATE`` fails, as a locked database would."""

    def __init__(self, conn):
        self._conn = conn

    @property
    def in_transaction(self):
        return self._conn.in_transaction

    def execute(self, sql, parameters=()):
        if sql.startswith("UPDATE"):
            raise sqlite3.OperationalError("database is locked")
        return self._conn.execute(sql, parameters)

    def commit(self):
        return self._conn.commit()


def test_a_failed_commit_does_not_swap_the_snapshot(db_path, seeded):
    """The reference moves after the commit, never before: ``current()`` must
    not point at data the database refused."""
    conn = db.init_db()
    captured = settings.load(conn)

    with pytest.raises(sqlite3.OperationalError):
        settings.save({"poster_lang": "pl"}, _CommitFails(conn))
    conn.close()  # rolls the uncommitted write back

    assert settings.current() is captured
    assert _row(db_path)["poster_lang"] == captured.poster_lang


def test_a_failed_write_inside_a_callers_transaction_rolls_back_only_itself(
    db_path, seeded
):
    """The savepoint is released on the way out: the caller's transaction is
    still theirs, and nothing of the failed save survives."""
    conn = db.init_db()
    conn.execute("INSERT INTO posters (item_id) VALUES ('pending')")
    captured = settings.load(conn)

    with pytest.raises(sqlite3.OperationalError):
        settings.save({"poster_lang": "pl"}, _UpdateFails(conn))

    assert conn.in_transaction
    assert settings.current() is captured

    conn.commit()

    assert fetch_all(db_path, "SELECT item_id FROM posters") == [("pending",)]
    assert _row(db_path)["poster_lang"] == captured.poster_lang
    conn.close()


def test_save_does_not_commit_a_callers_open_transaction(db_path, seeded):
    """A connection handed in with pending work keeps ownership of it.

    An uncommitted write on that connection must stay uncommitted, and the
    settings write joins it rather than committing it behind the caller's back.
    """
    conn = db.init_db()
    conn.execute("INSERT INTO posters (item_id) VALUES ('pending')")

    settings.save({"poster_lang": "pl"}, conn)

    assert conn.in_transaction
    assert fetch_all(db_path, "SELECT item_id FROM posters") == []
    assert _row(db_path)["poster_lang"] == db.SETTINGS_DEFAULTS["poster_lang"]

    conn.commit()

    assert fetch_all(db_path, "SELECT item_id FROM posters") == [("pending",)]
    assert _row(db_path)["poster_lang"] == "pl"
    conn.close()


# --- validation ------------------------------------------------------------


_VALID: dict[str, object] = {
    "jellyfin_url": "https://jelly.example",
    "jellyfin_api_key": "key",
    "poster_lang": "pl",
    "poster_trend_tags": False,
    "poster_quality_tags": True,
    "poster_show_genre": False,
    "poster_show_rating": False,
    "poster_age_rating": True,
    "poster_rating_source": "IM",
    "update_seasons": False,
    "check_workers": 1,
    "run_interval_minutes": 1,
    "api_rate_limit": 1,
    "api_global_refresh_limit": 1,
    "api_status_rate_limit": 1,
    "auth_fail_limit": 1,
    "auth_lockout_minutes": 1,
}


def test_every_patchable_column_has_a_valid_sample():
    """A column added without a sample fails here instead of escaping the table."""
    assert set(_VALID) == {
        field.name for field in fields(settings.Settings) if field.name != "revision"
    }


@pytest.mark.parametrize("name", sorted(_VALID))
def test_each_valid_value_passes_validation(name):
    assert settings.validate({name: _VALID[name]}) == {}


_INVALID: list[tuple[str, object]] = [
    ("jellyfin_url", "ftp://jelly.example"),
    ("jellyfin_url", "jelly.example"),
    ("jellyfin_url", "//jelly.example"),
    ("jellyfin_url", "https://jelly.example/"),
    # a host is required: an empty authority is not a server
    ("jellyfin_url", "https://@"),
    ("jellyfin_url", "https://:8080"),
    # spaces are percent-encoded in a URL, never literal
    ("jellyfin_url", "https://jelly.example "),
    ("jellyfin_url", " https://jelly.example"),
    ("jellyfin_url", "https://exa mple.com"),
    # urlparse itself raises here; validation must still answer with a message
    ("jellyfin_url", "http://[::1"),
    ("jellyfin_url", 5),
    ("jellyfin_api_key", None),
    ("jellyfin_api_key", 5),
    ("poster_lang", "xx"),
    ("poster_lang", "EN"),
    ("poster_lang", ""),
    ("poster_rating_source", "im"),
    ("poster_rating_source", "avg "),
    ("poster_rating_source", ""),
    ("poster_trend_tags", 0),
    ("poster_quality_tags", "true"),
    ("update_seasons", None),
    ("check_workers", 0),
    ("check_workers", 51),
    ("check_workers", "10"),
    ("check_workers", True),
    ("run_interval_minutes", 0),
    ("run_interval_minutes", -5),
    ("api_rate_limit", 0),
    ("api_global_refresh_limit", 0),
    ("api_status_rate_limit", 0),
    ("auth_fail_limit", 0),
    ("auth_lockout_minutes", 0),
]


@pytest.mark.parametrize(("name", "value"), _INVALID, ids=lambda v: repr(v))
def test_an_invalid_value_is_reported_against_its_field(name, value):
    errors = settings.validate({name: value})

    assert set(errors) == {name}
    assert errors[name]


def test_every_bad_field_is_reported_in_one_pass():
    errors = settings.validate(
        {"check_workers": 0, "poster_lang": "xx", "run_interval_minutes": 0}
    )

    assert set(errors) == {"check_workers", "poster_lang", "run_interval_minutes"}


def test_an_empty_url_and_a_blank_key_are_allowed():
    assert settings.validate({"jellyfin_url": "", "jellyfin_api_key": ""}) == {}


_CONTROL_CHARACTER_KEYS = [
    "key\nwith-a-newline",
    "key\rwith-a-carriage-return",
    "key\twith-a-tab",
    "key\x00with-a-nul",
    "key\x7fwith-a-delete",
]


@pytest.mark.parametrize("value", _CONTROL_CHARACTER_KEYS, ids=lambda v: repr(v))
def test_a_key_with_a_control_character_is_rejected(value):
    """``requests`` puts the header value into ``InvalidHeader``'s message.

    A key holding a control character would therefore be echoed by the console's
    connection probe and end up in the log: it is refused at the boundary.
    """
    assert settings.validate({"jellyfin_api_key": value}) == {
        "jellyfin_api_key": "must not contain control characters"
    }


@pytest.mark.parametrize("value", _CONTROL_CHARACTER_KEYS, ids=lambda v: repr(v))
def test_a_hostile_key_cannot_be_saved_over_the_stored_one(db_path, seeded, value):
    settings.save({"jellyfin_api_key": "stored-key"})
    before = _row(db_path)

    with pytest.raises(settings.SettingsError) as excinfo:
        settings.save({"jellyfin_api_key": value, "check_workers": 3})

    assert excinfo.value.errors == {
        "jellyfin_api_key": "must not contain control characters"
    }
    # nothing was written, not even the other field in the same patch
    assert _row(db_path) == before
    assert settings.current().jellyfin_api_key == "stored-key"


@pytest.mark.parametrize(
    "url",
    [
        "http://jellyfin.local:8096",
        "https://jelly.example/jellyfin",
        "http://[::1]:8096",
        "https://jelly.example:8920/jellyfin",
    ],
)
def test_http_shaped_urls_are_accepted(url):
    assert settings.validate({"jellyfin_url": url}) == {}


def test_an_unparsable_url_is_a_field_error_not_an_exception():
    """``urlparse("http://[::1")`` raises; validation must not."""
    errors = settings.validate({"jellyfin_url": "http://[::1"})

    assert set(errors) == {"jellyfin_url"}


def test_an_unparsable_url_reaches_save_as_a_field_error(seeded):
    with pytest.raises(settings.SettingsError) as excinfo:
        settings.save({"jellyfin_url": "http://[::1"})

    assert set(excinfo.value.errors) == {"jellyfin_url"}


def test_turning_genre_and_rating_both_off_is_allowed():
    """Both off is the ``poster-n`` base, not an error."""
    assert (
        settings.validate({"poster_show_genre": False, "poster_show_rating": False})
        == {}
    )


def test_an_unknown_key_is_rejected(db_path, seeded):
    before = _row(db_path)

    with pytest.raises(settings.SettingsError) as excinfo:
        settings.save({"nope": 1})

    assert set(excinfo.value.errors) == {"nope"}
    assert _row(db_path) == before


def test_the_revision_is_not_settable(db_path, seeded):
    with pytest.raises(settings.SettingsError) as excinfo:
        settings.save({"revision": 9})

    assert set(excinfo.value.errors) == {"revision"}
    assert _row(db_path)["revision"] == 0


def test_an_invalid_patch_writes_nothing(db_path, seeded):
    before = _row(db_path)

    with pytest.raises(settings.SettingsError) as excinfo:
        settings.save({"check_workers": 0, "poster_lang": "pl"})

    assert set(excinfo.value.errors) == {"check_workers"}
    assert _row(db_path) == before
    assert settings.current().revision == 0
    assert settings.current().poster_lang == db.SETTINGS_DEFAULTS["poster_lang"]


# --- secrets and the poster options ---------------------------------------


def test_secret_set_is_false_without_a_stored_key(seeded):
    assert settings.secret_set() is False


def test_secret_set_tracks_the_stored_key(seeded):
    settings.load()
    assert settings.secret_set() is False

    settings.save({"jellyfin_api_key": "stored-key"})

    assert settings.secret_set() is True
    assert settings.secret_set("jellyfin_api_key") is True


@pytest.mark.parametrize("name", ["", "poster_lang", "api_token"])
def test_secret_set_rejects_a_field_that_is_not_a_secret(name):
    with pytest.raises(ValueError):
        settings.secret_set(name)


def test_the_default_snapshot_is_the_legacy_option_set():
    assert settings.current().poster_options() == PosterOptions()


def test_poster_options_are_taken_from_the_snapshot(seeded):
    saved = settings.save(
        {
            "poster_lang": "pl",
            "poster_quality_tags": True,
            "poster_show_rating": False,
            "poster_rating_source": "IM",
        }
    )

    assert saved.poster_options() == PosterOptions(
        lang="pl", quality_tags=True, show_rating=False, rating_source="IM"
    )

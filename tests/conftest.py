import dataclasses
import threading
import types

import pytest

from app import api, btttr, config, db, jellyfin, main, settings, tokens

from tests.support import RunEnv

_CONFIG_KEYS = [k for k in vars(config) if k.isupper()]
_LAST_RESULT_KEYS = tuple(main.last_result)
_PROGRESS_DEFAULT = dict(main.progress)
_UNSET = object()

# A run needs a configured Jellyfin before it will touch anything. The tests
# stub the client, so the address only has to be valid - but it has to be
# stored, because the settings row is what a run reads. Pinned here so neither a
# developer's .env (which may hold a real key) nor CI's empty environment can
# decide what a test exercises.
RUN_SERVER_URL = "http://jellyfin.test"
RUN_API_KEY = "test-api-key"

# app.api writes one row per request via db.log_api_request; the api_state
# fixture replaces it with this recorder so the repository database stays clean.
# The event is set *after* the call is recorded, giving tests a happens-before
# edge from a request to its log entry (and a bounded absence check for health).
API_LOG_CALLS = []
API_LOGGED = threading.Event()


def _unexpected_fetch(imdb_id, etag):
    """Default btttr stub: a test that did not expect a fetch fails loudly."""
    raise AssertionError(f"unexpected btttr fetch for {imdb_id!r} (etag={etag!r})")


@pytest.fixture(autouse=True)
def reset_config():
    """Snapshot and restore every upper-case config attribute."""
    saved = {k: getattr(config, k) for k in _CONFIG_KEYS}
    yield
    for key in [k for k in vars(config) if k.isupper() and k not in saved]:
        delattr(config, key)
    for k, v in saved.items():
        setattr(config, k, v)


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = str(tmp_path / "test.db")
    monkeypatch.setattr(config, "DB_PATH", path)
    return path


@pytest.fixture(autouse=True)
def api_state(monkeypatch):
    """Reset app.api's module-level state and redirect its request logging.

    app.api keeps rate-limit and auth-failure counters in module globals and
    calls db.log_api_request for every non-health request. Without this the
    counters leak between tests and /status writes to the repository database.
    """
    API_LOG_CALLS.clear()
    API_LOGGED.clear()
    for store in (
        api._auth_failures,
        api._refresh_hits,
        api._status_hits,
        api._refresh_global,
    ):
        store.clear()

    # Patch the name api.db, not db.log_api_request: app.db is the same module
    # object, so patching the attribute would break tests that exercise the
    # real db.log_api_request.
    def record_api_request(**kwargs):
        API_LOG_CALLS.append(kwargs)
        API_LOGGED.set()

    monkeypatch.setattr(
        api,
        "db",
        types.SimpleNamespace(log_api_request=record_api_request),
    )
    monkeypatch.setattr(config, "API_TOKEN", "secret")
    # The API's limits and lockout policy are read from the settings snapshot,
    # whose defaults are constants (not the environment). A test that needs
    # another value replaces fields with the ``live_settings`` fixture below.


@pytest.fixture
def api_log_calls():
    """The kwargs recorded for each api request instead of a database write."""
    return API_LOG_CALLS


@pytest.fixture(autouse=True)
def reset_token_throttle():
    """``tokens.verify`` gates the last_used_at write in process memory.

    A test that pins the clock would otherwise leave a timestamp behind and
    decide whether the next test's first request writes the column.
    """
    tokens._last_used_writes.clear()
    yield
    tokens._last_used_writes.clear()


@pytest.fixture(autouse=True)
def reset_api_stats_retention(monkeypatch):
    """``db`` prunes ``api_stats`` at most once an hour per process.

    The timestamp is process state, so a test that seeds an old row would be
    decided by whatever an earlier test happened to write. Reset it before every
    test, as a fresh process would have it.

    The sentinel is ``-inf`` rather than ``0.0``: ``monotonic()`` counts from an
    arbitrary origin, so on a freshly booted CI runner ``now - 0.0`` is smaller
    than the interval and the prune would be skipped. ``-inf`` is "never pruned"
    no matter where the clock starts.
    """
    monkeypatch.setattr(db, "_stats_last_prune", float("-inf"))


@pytest.fixture
def token_store(db_path, monkeypatch):
    """An empty token store on the test database, created as ``main()`` does.

    ``API_TOKEN`` is emptied for the ``init_db()`` call: the migration imports a
    non-empty token as a row, which would make every store start populated and
    hide the difference between the store and the legacy fallback. Tests that
    exercise the fallback set the value back on their own.
    """
    monkeypatch.setattr(config, "API_TOKEN", "")
    conn = db.init_db()
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def api_logged():
    """Event set after a request's kwargs have been appended to API_LOG_CALLS."""
    return API_LOGGED


@pytest.fixture(autouse=True)
def reset_btttr_cache():
    btttr.clear_cache()
    yield
    btttr.clear_cache()


@pytest.fixture(autouse=True)
def reset_settings_snapshot(monkeypatch):
    """Every test starts the way a fresh process does: no snapshot loaded.

    The snapshot is process state, so a run in one test would otherwise leak a
    captured configuration into the next one - and a test that seeds a database
    would see the previous test's row.
    """
    monkeypatch.setattr(settings, "_current", None)


@pytest.fixture
def live_settings(monkeypatch):
    """Replace fields of the live settings snapshot for one test.

    The API reads its rate limits and lockout policy from ``settings.current()``;
    ``config`` only seeds the row. A test that needs a value other than the
    default configures the snapshot here, and ``monkeypatch`` puts it back at
    teardown.
    """

    def replace_fields(**overrides):
        monkeypatch.setattr(
            settings, "_current", dataclasses.replace(settings.current(), **overrides)
        )

    return replace_fields


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """Keep retry loops (jellyfin.get_fresh_tag) instant in tests."""
    monkeypatch.setattr(jellyfin, "time", types.SimpleNamespace(sleep=lambda s: None))


@pytest.fixture(autouse=True)
def reset_run_state():
    """Restore app.main's module globals before every test."""
    main.shutdown_event.clear()
    main.last_result.clear()
    main.last_result.update({k: None for k in _LAST_RESULT_KEYS})
    main.progress = dict(_PROGRESS_DEFAULT)
    yield
    main.shutdown_event.clear()


@pytest.fixture
def report_progress(monkeypatch):
    """Record every dict published to main.progress, in assignment order.

    run_once publishes through main._publish_progress, so wrapping that helper
    captures each atomic rebind without touching the helper's own logic.
    """
    values = []
    real_publish = main._publish_progress

    def recording_publish(**fields):
        real_publish(**fields)
        values.append(main.progress)

    monkeypatch.setattr(main, "_publish_progress", recording_publish)
    return types.SimpleNamespace(values=values)


@pytest.fixture
def run_env(db_path, monkeypatch):
    """Factory that patches app.main's collaborators and returns a RunEnv.

    Depends on ``db_path`` so ``run_once`` always opens a tmp database. The
    factory also pins ``RUN_INTERVAL_MINUTES`` because the repository's .env
    sets 60, which would otherwise leak into every test, and stores a Jellyfin
    address in the settings row: a run refuses to start without one, and the
    row - not the environment - is what it reads.
    """

    def make(
        *,
        items=(),
        fresh_tags=_UNSET,
        posters=None,
        upload_ok=True,
        fresh_tag=None,
        run_interval_minutes=0,
    ):
        env = RunEnv(
            items=items,
            fresh_tags={} if fresh_tags is _UNSET else fresh_tags,
            posters=posters or _unexpected_fetch,
            upload_ok=upload_ok,
            fresh_tag=fresh_tag,
        )
        monkeypatch.setattr(jellyfin, "get_media_items", lambda cfg=None: env.items)
        monkeypatch.setattr(
            jellyfin, "fetch_fresh_tags", lambda ids, cfg=None: env.fresh_tags
        )
        monkeypatch.setattr(jellyfin, "upload_image", env.upload_image)
        monkeypatch.setattr(jellyfin, "get_fresh_tag", env.get_fresh_tag)
        monkeypatch.setattr(btttr, "fetch_poster", env.fetch_poster)
        monkeypatch.setattr(config, "RUN_INTERVAL_MINUTES", run_interval_minutes)
        conn = db.init_db()
        try:
            settings.save(
                {"jellyfin_url": RUN_SERVER_URL, "jellyfin_api_key": RUN_API_KEY},
                conn,
            )
        finally:
            conn.close()
        return env

    return make

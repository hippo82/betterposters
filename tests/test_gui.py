"""Tests for app.gui over real HTTP sockets on the loopback interface.

Level: integration. The unit of interest is the full handler stack - Host
guard, query parsing, SQLite reads, log-buffer windowing and static-file
serving - so the server runs for real and ``requests`` is the client. Only the
collaborators injected through ``GuiDeps`` are fakes; the database and the log
buffer are the real implementations over ``tmp_path``.
"""

import http.client
import http.server
import threading
import time
import types
from datetime import datetime, timezone

import pytest
import requests

from app import btttr, config, db, gui, jellyfin, logbuf, main, settings
from app.posters import options_hash

from tests.support import fetch_all

SECRET_KEY = "real-api-key"
SECRET_TOKEN = "real-api-token"
HDR = {"X-Requested-With": "betterposters-gui"}
REAL_FETCH_POSTER = btttr.fetch_poster


def now():
    return datetime.now(timezone.utc)


def new_client():
    """A requests session that never routes loopback traffic through a proxy."""
    session = requests.Session()
    session.trust_env = False
    return session


@pytest.fixture
def client():
    session = new_client()
    yield session
    session.close()


class RunRecorder:
    """Records run_once calls and lets a test wait for the worker thread."""

    def __init__(self):
        self.called = threading.Event()
        self.calls = []

    def __call__(self, force, reason="scheduled"):
        self.calls.append((force, reason))
        self.called.set()

    def wait(self, timeout=None):
        return self.called.wait(timeout)


def make_deps(db_path, dist_dir):
    run_recorder = RunRecorder()
    lock = threading.Lock()

    def retry(item_id, **kwargs):
        kwargs.setdefault("lock", lock)
        return main.retry_item(item_id, **kwargs)

    deps = gui.GuiDeps(
        run_once=run_recorder,
        # Production wires main.sync_lock into both slots; the fixture does the
        # same explicitly so the 409 test can hold the lock retry_item sees.
        retry_item=retry,
        sync_lock=lock,
        last_result={"updated": 2, "errors": 0},
        progress_getter=lambda: {
            "running": False,
            "phase": None,
            "total": 0,
            "processed": 0,
            "started_at": None,
            "reason": None,
        },
        start_time=time.monotonic(),
        db_path=db_path,
        log_buffer=logbuf.LogBuffer(),
        settings={
            "server_url": "http://jellyfin.invalid",
            "run_interval_minutes": 60,
            "poster_lang": "en",
            "update_seasons": True,
            "check_workers": 10,
            "api_port": None,
            "gui_port": 8081,
            "gui_bind": "127.0.0.1",
            "api_key": SECRET_KEY,
            "api_token": SECRET_TOKEN,
        },
        dist_dir=dist_dir,
    )
    deps.calls = run_recorder
    return deps


@pytest.fixture
def gui_server(db_path, tmp_path):
    """Run the real GUI handler on 127.0.0.1:<ephemeral port>."""
    assert config.DB_PATH == db_path
    deps = make_deps(db_path, str(tmp_path / "dist"))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), gui.GuiHandler)
    httpd.deps = deps
    # a short poll interval keeps shutdown() under 10 ms per test
    thread = threading.Thread(
        target=httpd.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    try:
        yield types.SimpleNamespace(
            url=f"http://127.0.0.1:{httpd.server_address[1]}",
            deps=deps,
        )
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def seed(db_path, *names):
    """Create the schema and write one named Movie row per name."""
    conn = db.init_db()
    try:
        db.upsert_items(
            conn,
            [
                {
                    "Id": f"id-{index}",
                    "Name": name,
                    "Type": "Movie",
                    "ProviderIds": {},
                }
                for index, name in enumerate(names)
            ],
        )
    finally:
        conn.close()


def jellyfin_item(item_id="m1", imdb="tt1", name="M1"):
    return {
        "Id": item_id,
        "Name": name,
        "Type": "Movie",
        "ProviderIds": {} if imdb is None else {"Imdb": imdb},
    }


def seed_retry_row(db_path, item_id="m1", imdb_id="tt1", tag="t1"):
    """A row the last scheduled run left with a matching tag and an error."""
    conn = db.init_db()
    try:
        db.save_poster(conn, item_id, imdb_id, tag, '"e1"')
        db.mark_error(conn, item_id, "btttr.cc source returned an error")
    finally:
        conn.close()


def wait_for_retry(timeout=3.0):
    """Wait until the background retry has published its final progress."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if main.progress["reason"] == "gui-retry" and not main.progress["running"]:
            return
        time.sleep(0.005)
    pytest.fail("the background retry did not finish")


def assert_lock_released(deps, timeout=1.0):
    """Prove the worker handed ``sync_lock`` back, not merely that it stopped.

    Neither ``RunRecorder.wait`` nor ``wait_for_retry`` orders the assertion
    after the worker's ``finally``: the progress flag flips to not-running
    inside ``retry_item``, before the GUI handler releases. A deleted
    ``lock.release()`` would otherwise ship silently and turn every later
    run/retry into "already running" / 409.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if deps.sync_lock.acquire(blocking=False):
            deps.sync_lock.release()
            return
        time.sleep(0.005)
    pytest.fail("the background worker did not release sync_lock")


class PosterSession:
    """Minimal requests session for the real btttr.fetch_poster code path."""

    def get(self, url, headers=None, timeout=None):
        return types.SimpleNamespace(
            status_code=200, content=b"jpg", headers={"ETag": '"e2"'}
        )


def fail_worker_threads(monkeypatch):
    """Fail only the GUI worker spawn, not the HTTP server's request thread."""
    real_thread = threading.Thread

    def selective(*args, **kwargs):
        target = kwargs.get("target") or (args[0] if args else None)
        if getattr(target, "__name__", "") == "worker":
            raise RuntimeError("thread budget exhausted")
        return real_thread(*args, **kwargs)

    monkeypatch.setattr(threading, "Thread", selective)


def test_server_header_does_not_disclose_the_python_version(client, gui_server):
    response = client.get(f"{gui_server.url}/api/status", timeout=5)

    assert response.headers["Server"].startswith("BetterPostersGUI/1.0")
    assert "Python" not in response.headers["Server"]


def test_status_shape_and_settings_redaction(client, gui_server):
    body = client.get(f"{gui_server.url}/api/status", timeout=5).json()

    assert set(body) == {"last_result", "progress", "gui_version", "uptime_seconds"}
    assert body["last_result"] == {"updated": 2, "errors": 0}
    assert isinstance(body["uptime_seconds"], int)
    assert body["gui_version"] == "dev"  # no built assets in this fixture

    response = client.get(f"{gui_server.url}/api/settings", timeout=5)
    settings = response.json()

    assert settings["api_key"] == "***"
    assert settings["api_token"] == "***"
    assert SECRET_KEY not in response.text
    assert SECRET_TOKEN not in response.text
    assert settings["server_url"] == "http://jellyfin.invalid"
    assert settings["run_interval_minutes"] == 60


def test_items_route_passes_filters(client, gui_server, db_path):
    seed(db_path, "Alien", "Zulu", "Mike")

    response = client.get(
        f"{gui_server.url}/api/items",
        params={"q": "al", "limit": 1},
        timeout=5,
    )
    body = response.json()

    assert response.headers["Content-Type"] == "application/json"
    assert body["total"] == 1
    assert len(body["items"]) == 1
    assert body["items"][0]["name"] == "Alien"
    assert body["offset"] == 0
    assert body["limit"] == 1


@pytest.mark.parametrize(
    "params,expected",
    [
        pytest.param({}, (0, 50), id="defaults"),
        pytest.param({"limit": "1000"}, (0, 200), id="limit-capped"),
        pytest.param({"limit": "0"}, (0, 1), id="limit-floor"),
        pytest.param({"offset": "-5"}, (0, 50), id="offset-floor"),
        pytest.param({"offset": "2"}, (2, 50), id="offset-passed"),
        pytest.param({"offset": str(10**20)}, (10**9, 50), id="offset-capped"),
        pytest.param({"limit": "nope"}, (0, 50), id="invalid-falls-back"),
    ],
)
def test_items_pagination_is_bounded(client, gui_server, db_path, params, expected):
    seed(db_path, "A", "B", "C")

    body = client.get(f"{gui_server.url}/api/items", params=params, timeout=5).json()

    assert (body["offset"], body["limit"]) == expected


def test_items_before_schema_returns_503_without_creating_db(
    client, gui_server, tmp_path
):
    missing = tmp_path / "missing.db"
    gui_server.deps.db_path = str(missing)

    response = client.get(f"{gui_server.url}/api/items", timeout=5)

    assert response.status_code == 503
    assert response.json() == {"error": "database unavailable"}
    assert missing.exists() is False


def test_status_uses_result_snapshot_getter(client, gui_server):
    gui_server.deps.result_snapshot = lambda: {"updated": 7}

    body = client.get(f"{gui_server.url}/api/status", timeout=5).json()

    assert body["last_result"] == {"updated": 7}


def test_result_snapshot_returns_isolated_copy():
    main.last_result.clear()
    main.last_result.update({"updated": 1})

    snapshot = main.result_snapshot()

    assert snapshot == {"updated": 1}
    snapshot["updated"] = 2
    assert main.last_result["updated"] == 1


def test_logs_route_tail_shape(client, gui_server):
    gui_server.deps.log_buffer.add("INFO", "stdout", "hello", now())

    body = client.get(
        f"{gui_server.url}/api/logs", params={"after": 0}, timeout=5
    ).json()

    assert body["entries"][0]["message"] == "hello"
    assert body["next_after"] > 0
    assert body["oldest_id"] == body["entries"][0]["id"]
    assert body["truncated"] is False
    assert body["dropped"] is False
    assert body["limited"] is False
    # entry ids are only meaningful within one process
    assert body["epoch"] == logbuf.EPOCH


def test_logs_empty_buffer_reports_no_oldest(client, gui_server):
    body = client.get(f"{gui_server.url}/api/logs", timeout=5).json()

    assert body == {
        "entries": [],
        "truncated": False,
        "dropped": False,
        "limited": False,
        "epoch": logbuf.EPOCH,
        "next_after": 0,
        "oldest_id": None,
    }


def test_logs_reports_oldest_and_reset_cursor_when_truncated(client, gui_server):
    gui_server.deps.log_buffer = logbuf.LogBuffer(maxlen=2)
    first = gui_server.deps.log_buffer.add("INFO", "stdout", "m0", now())
    for index in range(1, 3):
        gui_server.deps.log_buffer.add("INFO", "stdout", f"m{index}", now())

    body = client.get(
        f"{gui_server.url}/api/logs", params={"after": 0}, timeout=5
    ).json()

    assert body["truncated"] is True
    # evicted from the ring, not cut by the page limit
    assert body["dropped"] is True
    assert body["limited"] is False
    assert [entry["message"] for entry in body["entries"]] == ["m1", "m2"]
    # the cursor the SPA resets to is the oldest retained id, never 0
    assert body["oldest_id"] == first + 1
    assert body["next_after"] == first + 2


def test_logs_reports_a_page_limit_separately_from_a_ring_drop(client, gui_server):
    buffer = logbuf.LogBuffer(maxlen=1000)
    for index in range(501):
        buffer.add("INFO", "stdout", f"n{index}", now())
    gui_server.deps.log_buffer = buffer

    body = client.get(
        f"{gui_server.url}/api/logs", params={"after": 0}, timeout=5
    ).json()

    assert body["limited"] is True
    assert body["dropped"] is False
    assert body["truncated"] is True
    assert len(body["entries"]) == 500
    assert body["entries"][-1]["message"] == "n500"


def test_logs_passes_level_filter(client, gui_server):
    gui_server.deps.log_buffer.add("INFO", "stdout", "info", now())
    gui_server.deps.log_buffer.add("WARNING", "x", "warn", now())
    gui_server.deps.log_buffer.add("ERROR", "x", "boom", now())

    body = client.get(
        f"{gui_server.url}/api/logs", params={"level": "warning"}, timeout=5
    ).json()

    # a minimum severity, so the error survives the warning filter
    assert [entry["level"] for entry in body["entries"]] == ["WARNING", "ERROR"]


def test_health_is_ok_from_loopback(client, gui_server):
    """The container healthcheck: same JSON shape as the API's /health."""
    response = client.get(f"{gui_server.url}/health", timeout=5)

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert isinstance(body["uptime_seconds"], int)


def test_health_ignores_a_hostile_host_header(client, gui_server):
    """``/health`` sits outside the Host allowlist on purpose.

    The Docker healthcheck connects to 127.0.0.1 without controlling the Host
    header, and the route returns no data, so a rebound name must not make the
    container look unhealthy with a 421.
    """
    response = client.get(
        f"{gui_server.url}/health",
        headers={"Host": "attacker.example"},
        timeout=5,
    )

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_health_rejected_for_non_loopback(client, gui_server, monkeypatch):
    # A non-loopback peer cannot be produced without binding a second
    # interface, so the predicate is forced; the 200 side is covered above.
    monkeypatch.setattr(gui.GuiHandler, "_is_loopback", lambda self: False)

    response = client.get(f"{gui_server.url}/health", timeout=5)

    assert response.status_code == 403
    assert response.json() == {"error": "healthcheck is loopback only"}


@pytest.mark.parametrize("path", ["/api/status", "/items/anything", "/"])
def test_alien_host_is_rejected(client, gui_server, path):
    response = client.get(
        f"{gui_server.url}{path}",
        headers={"Host": "attacker.example"},
        timeout=5,
    )

    assert response.status_code == 421
    assert response.json() == {"error": "misdirected request"}


def test_alien_host_is_rejected_on_other_verbs(client, gui_server):
    response = client.post(
        f"{gui_server.url}/api/status",
        headers={"Host": "attacker.example"},
        timeout=5,
    )

    assert response.status_code == 421


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_allowed_hosts_accepted_with_port(client, gui_server, host):
    port = gui_server.url.rsplit(":", 1)[1]

    response = client.get(
        f"{gui_server.url}/api/status",
        headers={"Host": f"{host}:{port}"},
        timeout=5,
    )

    assert response.status_code == 200


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_allowed_hosts_accepted_without_port(client, gui_server, host):
    response = client.get(
        f"{gui_server.url}/api/status",
        headers={"Host": host},
        timeout=5,
    )

    assert response.status_code == 200


def test_missing_host_is_rejected(gui_server):
    port = int(gui_server.url.rsplit(":", 1)[1])
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.putrequest("GET", "/api/status", skip_host=True)
        connection.endheaders()
        response = connection.getresponse()
        body = response.read()
    finally:
        connection.close()

    assert response.status == 421
    assert b"misdirected request" in body


@pytest.mark.parametrize(
    "host",
    ["[::1]evil", "[::1]:8081.evil", "[::1]:80evil", "[::1]:", "[::1]:x"],
)
def test_malformed_bracketed_hosts_are_rejected(client, gui_server, host):
    response = client.get(
        f"{gui_server.url}/api/status",
        headers={"Host": host},
        timeout=5,
    )

    assert response.status_code == 421


def test_missing_dist_returns_503_with_build_hint(client, gui_server):
    gui_server.deps.dist_dir = "/nonexistent"

    response = client.get(f"{gui_server.url}/", timeout=5)

    assert response.status_code == 503
    assert "pnpm" in response.text
    # the JSON API is independent of the static build
    assert client.get(f"{gui_server.url}/api/status", timeout=5).status_code == 200


def test_static_asset_content_type_and_no_cache(client, gui_server, tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "app.js").write_text("console.log('hi')")
    gui_server.deps.dist_dir = str(tmp_path)

    response = client.get(f"{gui_server.url}/assets/app.js", timeout=5)

    assert response.status_code == 200
    assert response.text == "console.log('hi')"
    assert "javascript" in response.headers["Content-Type"]
    assert response.headers["Cache-Control"] == "no-store"


def test_spa_fallback_serves_index(client, gui_server, tmp_path):
    (tmp_path / "index.html").write_text("<div id=root>")
    gui_server.deps.dist_dir = str(tmp_path)

    assert "id=root" in client.get(f"{gui_server.url}/items/anything", timeout=5).text
    assert "id=root" in client.get(f"{gui_server.url}/", timeout=5).text


def test_unknown_api_path_returns_404_json(client, gui_server):
    response = client.get(f"{gui_server.url}/api/nope", timeout=5)

    assert response.status_code == 404
    assert response.json() == {"error": "not found"}
    assert response.headers["Content-Type"] == "application/json"


def test_unsupported_method_returns_405_and_closes(client, gui_server):
    response = client.post(
        f"{gui_server.url}/api/status",
        data=b'{"force": true}',
        timeout=5,
    )

    assert response.status_code == 405
    assert response.headers["Allow"] == "GET"
    # the request body was not read, so the connection must not be reused
    assert response.headers["Connection"].lower() == "close"


def test_static_paths_cannot_escape_dist(client, gui_server, tmp_path):
    (tmp_path / "index.html").write_text("<div id=root>")
    (tmp_path.parent / "secret.txt").write_text("outside")
    gui_server.deps.dist_dir = str(tmp_path)

    response = client.get(f"{gui_server.url}/%2e%2e/secret.txt", timeout=5)

    assert response.status_code == 200
    assert "outside" not in response.text


def test_symlink_inside_dist_cannot_serve_outside(client, gui_server, tmp_path):
    outside = tmp_path.parent / "outside-secret.txt"
    outside.write_text("outside-secret")
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<div id=root>")
    (dist / "link.txt").symlink_to(outside)
    gui_server.deps.dist_dir = str(dist)

    response = client.get(f"{gui_server.url}/link.txt", timeout=5)

    assert response.status_code == 200
    assert "outside-secret" not in response.text
    assert "id=root" in response.text


def test_settings_snapshot_reads_config(monkeypatch):
    monkeypatch.setattr(config, "SERVER_URL", "http://jellyfin.test")
    monkeypatch.setattr(config, "API_KEY", "key")
    monkeypatch.setattr(config, "GUI_PORT", "8081")

    snapshot = gui.settings_snapshot()

    assert snapshot["server_url"] == "http://jellyfin.test"
    assert snapshot["api_key"] == "key"
    assert snapshot["gui_port"] == 8081
    assert {
        "run_interval_minutes",
        "poster_lang",
        "update_seasons",
        "check_workers",
        "api_port",
        "api_key",
        "api_token",
    } <= set(snapshot)


def test_start_gui_server_serves_status(db_path, tmp_path):
    server = gui.start_gui_server(
        make_deps(db_path, str(tmp_path)), port=0, bind="127.0.0.1"
    )
    session = new_client()
    try:
        port = server.server_address[1]
        response = session.get(f"http://127.0.0.1:{port}/api/status", timeout=5)
    finally:
        session.close()
        server.shutdown()
        server.server_close()

    assert response.status_code == 200


# --- mutating routes -------------------------------------------------------


def test_run_requires_custom_header(client, gui_server):
    response = client.post(
        f"{gui_server.url}/api/run", json={"force": False}, timeout=5
    )

    assert response.status_code == 400
    assert gui_server.deps.calls.calls == []


def test_retry_requires_custom_header(client, gui_server, run_env):
    run_env(items=[])
    response = client.post(f"{gui_server.url}/api/items/m1/refresh", timeout=5)

    assert response.status_code == 400


def test_run_starts_once(client, gui_server):
    response = client.post(
        f"{gui_server.url}/api/run", json={"force": True}, headers=HDR, timeout=5
    )

    assert response.status_code == 202
    assert response.json() == {"status": "refresh started"}
    assert gui_server.deps.calls.wait(2)
    assert gui_server.deps.calls.calls == [(True, "gui")]
    assert_lock_released(gui_server.deps)


def test_run_reports_already_running(client, gui_server):
    gui_server.deps.sync_lock.acquire()
    try:
        response = client.post(
            f"{gui_server.url}/api/run", json={}, headers=HDR, timeout=5
        )
        body = response.json()
    finally:
        gui_server.deps.sync_lock.release()

    assert response.status_code == 202
    assert body["status"] == "already running"
    assert gui_server.deps.calls.calls == []


def test_run_rejects_foreign_origin(client, gui_server):
    response = client.post(
        f"{gui_server.url}/api/run",
        json={},
        headers={**HDR, "Origin": "http://attacker.example"},
        timeout=5,
    )

    assert response.status_code == 403
    assert gui_server.deps.calls.calls == []


def test_run_accepts_its_own_origin(client, gui_server):
    response = client.post(
        f"{gui_server.url}/api/run",
        json={},
        headers={**HDR, "Origin": gui_server.url},
        timeout=5,
    )

    assert response.status_code == 202
    assert gui_server.deps.calls.wait(2)


def test_run_accepts_the_configured_dev_origin(client, gui_server, monkeypatch):
    monkeypatch.setattr(config, "GUI_DEV_ORIGIN", "http://127.0.0.1:5173")

    response = client.post(
        f"{gui_server.url}/api/run",
        json={},
        headers={**HDR, "Origin": "http://127.0.0.1:5173"},
        timeout=5,
    )

    assert response.status_code == 202
    assert gui_server.deps.calls.wait(2)


def test_retry_rejects_foreign_origin(client, gui_server, run_env):
    run_env(items=[])
    response = client.post(
        f"{gui_server.url}/api/items/m1/refresh",
        headers={**HDR, "Origin": "http://attacker.example"},
        timeout=5,
    )

    assert response.status_code == 403


def test_retry_forces_upload_when_tag_matches(client, gui_server, run_env, db_path):
    seed_retry_row(db_path)
    env = run_env(
        items=[jellyfin_item()],
        fresh_tags={"m1": "t1"},
        posters=lambda imdb_id, etag: ("changed", b"jpg", '"e2"'),
    )

    response = client.post(
        f"{gui_server.url}/api/items/m1/refresh", headers=HDR, timeout=5
    )

    assert response.status_code == 202
    assert response.json() == {"status": "retry started"}
    wait_for_retry()
    assert_lock_released(gui_server.deps)
    assert env.calls["fetch"] == [("tt1", None)]
    assert env.calls["upload"] == [("m1", b"jpg")]
    # the success must clear the error state, so the retry built the item from
    # Jellyfin (Name/Type present) rather than from the lowercase DB row
    assert fetch_all(db_path, "SELECT last_error FROM posters") == [(None,)]
    # its own progress, and last_result is left untouched
    assert main.progress["total"] == 1
    assert main.progress["processed"] == 1
    assert main.progress["running"] is False
    assert main.progress["reason"] == "gui-retry"
    assert main.last_result["updated"] is None


def test_retry_returns_before_the_upload_finishes(
    client, gui_server, run_env, db_path, monkeypatch
):
    """The 202 must not wait for the slow part of the retry."""
    from concurrent.futures import ThreadPoolExecutor

    seed_retry_row(db_path)
    run_env(
        items=[jellyfin_item()],
        fresh_tags={"m1": "t1"},
        posters=lambda imdb_id, etag: ("changed", b"jpg", '"e2"'),
    )
    upload_started = threading.Event()
    upload_release = threading.Event()

    def blocking_upload(item_id, data):
        upload_started.set()
        upload_release.wait(5)
        return True

    monkeypatch.setattr(jellyfin, "upload_image", blocking_upload)

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                client.post,
                f"{gui_server.url}/api/items/m1/refresh",
                headers=HDR,
                timeout=5,
            )
            assert upload_started.wait(2)
            response = future.result(timeout=1)
            assert response.status_code == 202
            assert not upload_release.is_set()
    finally:
        upload_release.set()

    wait_for_retry()


def test_retry_clears_the_source_cache(
    client, gui_server, run_env, db_path, monkeypatch
):
    """A cached source error must not short-circuit a forced retry."""
    seed_retry_row(db_path)
    env = run_env(
        items=[jellyfin_item()],
        fresh_tags={"m1": "t1"},
    )
    # Exercise the real cache-aware fetch_poster (run_env replaced it), with a
    # fake transport behind it.
    monkeypatch.setattr(btttr, "fetch_poster", REAL_FETCH_POSTER)
    monkeypatch.setattr(btttr, "_session", lambda: PosterSession())
    # The cache is keyed by the options too, so the entry has to be seeded with
    # the key the retry will actually look up - otherwise this test would pass
    # with the clear removed, because the poisoned entry could never be hit.
    opts = settings.current().poster_options()
    with btttr._cache_lock:
        btttr._cache[("tt1", None, options_hash(opts))] = ("error", None, None)

    response = client.post(
        f"{gui_server.url}/api/items/m1/refresh", headers=HDR, timeout=5
    )

    assert response.status_code == 202
    wait_for_retry()
    assert env.calls["upload"] == [("m1", b"jpg")]
    assert fetch_all(db_path, "SELECT last_error FROM posters") == [(None,)]


def test_retry_jellyfin_unavailable_is_502(client, gui_server, run_env, db_path):
    seed_retry_row(db_path)
    run_env(items=None)
    gui_server.deps.retry_async = False

    response = client.post(
        f"{gui_server.url}/api/items/m1/refresh", headers=HDR, timeout=5
    )

    assert response.status_code == 502
    assert response.json() == {"error": "Jellyfin library unreachable"}


def test_retry_source_error_is_502_and_recorded(client, gui_server, run_env, db_path):
    seed_retry_row(db_path)
    run_env(
        items=[jellyfin_item()],
        fresh_tags={"m1": "t1"},
        posters=lambda imdb_id, etag: ("error", None, None),
    )
    gui_server.deps.retry_async = False

    response = client.post(
        f"{gui_server.url}/api/items/m1/refresh", headers=HDR, timeout=5
    )

    assert response.status_code == 502
    assert response.json() == {"error": "btttr.cc source returned an error"}
    assert fetch_all(db_path, "SELECT last_error FROM posters") == [
        ("btttr.cc source returned an error",)
    ]


def test_retry_without_an_imdb_id_records_the_failure(
    client, gui_server, run_env, db_path
):
    """A row with no IMDb id must not sit on "Retrying..." and then revert."""
    seed_retry_row(db_path, imdb_id=None)
    run_env(items=[jellyfin_item(imdb=None)])

    response = client.post(
        f"{gui_server.url}/api/items/m1/refresh", headers=HDR, timeout=5
    )

    assert response.status_code == 202
    wait_for_retry()
    assert fetch_all(db_path, "SELECT imdb_id FROM posters") == [(None,)]
    assert fetch_all(db_path, "SELECT last_error FROM posters") == [
        ("item has no IMDb id",)
    ]


def test_retry_item_gone_from_jellyfin_records_error(
    client, gui_server, run_env, db_path
):
    seed_retry_row(db_path)
    run_env(items=[])  # the listing still has the row; Jellyfin lost the item

    response = client.post(
        f"{gui_server.url}/api/items/m1/refresh", headers=HDR, timeout=5
    )

    assert response.status_code == 202
    wait_for_retry()
    assert fetch_all(db_path, "SELECT last_error FROM posters") == [
        ("item not present in Jellyfin",)
    ]


def test_retry_jellyfin_unavailable_records_error(client, gui_server, run_env, db_path):
    seed_retry_row(db_path)
    run_env(items=None)

    response = client.post(
        f"{gui_server.url}/api/items/m1/refresh", headers=HDR, timeout=5
    )

    assert response.status_code == 202
    wait_for_retry()
    assert fetch_all(db_path, "SELECT last_error FROM posters") == [
        ("Jellyfin library unreachable",)
    ]


def test_retry_real_item_non_json_is_502(
    client, gui_server, run_env, db_path, monkeypatch
):
    """The real retry_item, not a stubbed dep, turns a bad body into a 502."""
    seed_retry_row(db_path)
    run_env(items=[jellyfin_item()], fresh_tags={"m1": "t1"})

    def not_json():
        raise ValueError("not json")

    monkeypatch.setattr(jellyfin, "get_media_items", not_json)
    gui_server.deps.retry_async = False

    response = client.post(
        f"{gui_server.url}/api/items/m1/refresh", headers=HDR, timeout=5
    )

    assert response.status_code == 502
    assert response.json() == {"error": "not json"}
    assert fetch_all(db_path, "SELECT last_error FROM posters") == [
        ("Jellyfin response unreadable: not json",)
    ]


def test_retry_crash_without_message_names_the_exception(
    client, gui_server, run_env, db_path, monkeypatch
):
    """A message-less crash after the listing must not return an empty error."""
    seed_retry_row(db_path)
    run_env(items=[jellyfin_item()], fresh_tags={"m1": "t1"})

    def no_message(imdb_id, etag, opts=None):
        raise KeyError

    monkeypatch.setattr(btttr, "fetch_poster", no_message)
    gui_server.deps.retry_async = False

    response = client.post(
        f"{gui_server.url}/api/items/m1/refresh", headers=HDR, timeout=5
    )

    assert response.status_code == 502
    assert response.json() == {"error": "KeyError"}


def test_retry_crash_after_the_listing_records_the_reason(
    client, gui_server, run_env, db_path, monkeypatch
):
    """The outer except must leave the outcome on the row, like every other path."""
    seed_retry_row(db_path)
    run_env(items=[jellyfin_item()], fresh_tags={"m1": "t1"})

    def explode(ids):
        raise RuntimeError("tag lookup exploded")

    monkeypatch.setattr(jellyfin, "fetch_fresh_tags", explode)
    gui_server.deps.retry_async = False

    response = client.post(
        f"{gui_server.url}/api/items/m1/refresh", headers=HDR, timeout=5
    )

    assert response.status_code == 502
    assert response.json() == {"error": "tag lookup exploded"}
    assert fetch_all(db_path, "SELECT last_error FROM posters") == [
        ("tag lookup exploded",)
    ]


def test_retry_unreadable_response_without_text_records_the_type(
    client, gui_server, run_env, db_path, monkeypatch
):
    """A message-less exception must not leave "unreadable: " in the row."""
    seed_retry_row(db_path)
    run_env(items=[jellyfin_item()])

    def no_message():
        raise TimeoutError

    monkeypatch.setattr(jellyfin, "get_media_items", no_message)
    gui_server.deps.retry_async = False

    response = client.post(
        f"{gui_server.url}/api/items/m1/refresh", headers=HDR, timeout=5
    )

    assert response.status_code == 502
    assert fetch_all(db_path, "SELECT last_error FROM posters") == [
        ("Jellyfin response unreadable: TimeoutError",)
    ]


def test_retry_unreadable_response_is_truncated_with_an_ellipsis(
    client, gui_server, run_env, db_path, monkeypatch
):
    seed_retry_row(db_path)
    run_env(items=[jellyfin_item()])

    def huge_message():
        raise ValueError("x" * 400)

    monkeypatch.setattr(jellyfin, "get_media_items", huge_message)
    gui_server.deps.retry_async = False

    response = client.post(
        f"{gui_server.url}/api/items/m1/refresh", headers=HDR, timeout=5
    )

    assert response.status_code == 502
    (reason,) = fetch_all(db_path, "SELECT last_error FROM posters")[0]
    assert len(reason) == 200
    assert reason.endswith("…")


def test_run_thread_start_failure_releases_lock(client, gui_server, monkeypatch):
    fail_worker_threads(monkeypatch)

    response = client.post(f"{gui_server.url}/api/run", json={}, headers=HDR, timeout=5)

    assert response.status_code == 503
    assert gui_server.deps.sync_lock.acquire(blocking=False)
    gui_server.deps.sync_lock.release()


def test_retry_thread_start_failure_releases_lock(
    client, gui_server, db_path, monkeypatch
):
    seed_retry_row(db_path)
    fail_worker_threads(monkeypatch)

    response = client.post(
        f"{gui_server.url}/api/items/m1/refresh", headers=HDR, timeout=5
    )

    assert response.status_code == 503
    assert gui_server.deps.sync_lock.acquire(blocking=False)
    gui_server.deps.sync_lock.release()


def test_retry_upstream_exception_is_502(client, gui_server, db_path):
    seed_retry_row(db_path)
    gui_server.deps.retry_async = False

    def explode(item_id, **kwargs):
        raise ValueError("Jellyfin returned a non-JSON body")

    gui_server.deps.retry_item = explode

    response = client.post(
        f"{gui_server.url}/api/items/m1/refresh", headers=HDR, timeout=5
    )

    assert response.status_code == 502
    assert response.json() == {"error": "Jellyfin returned a non-JSON body"}


def test_retry_without_a_collaborator_is_503(client, gui_server):
    gui_server.deps.retry_item = None

    response = client.post(
        f"{gui_server.url}/api/items/m1/refresh", headers=HDR, timeout=5
    )

    assert response.status_code == 503


def test_retry_unknown_item_is_404(client, gui_server, db_path):
    seed(db_path, "Alien")  # the DB exists, but has no row for "nope"

    response = client.post(
        f"{gui_server.url}/api/items/nope/refresh", headers=HDR, timeout=5
    )

    assert response.status_code == 404


def test_retry_database_unavailable_is_503(client, gui_server, tmp_path):
    gui_server.deps.db_path = str(tmp_path / "missing.db")

    response = client.post(
        f"{gui_server.url}/api/items/m1/refresh", headers=HDR, timeout=5
    )

    assert response.status_code == 503
    assert response.json() == {"error": "database unavailable"}


def test_retry_while_run_holds_lock_is_409(client, gui_server, run_env):
    run_env(items=[])
    gui_server.deps.sync_lock.acquire()
    try:
        response = client.post(
            f"{gui_server.url}/api/items/m1/refresh", headers=HDR, timeout=5
        )
    finally:
        gui_server.deps.sync_lock.release()

    assert response.status_code == 409
    assert response.json() == {"error": "run in progress"}


def test_run_does_not_treat_a_string_false_as_force(client, gui_server):
    response = client.post(
        f"{gui_server.url}/api/run",
        json={"force": "false"},
        headers=HDR,
        timeout=5,
    )

    assert response.status_code == 202
    assert gui_server.deps.calls.wait(2)
    assert gui_server.deps.calls.calls == [(False, "gui")]

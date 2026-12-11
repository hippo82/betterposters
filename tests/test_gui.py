"""Tests for app.gui over real HTTP sockets on the loopback interface.

Level: integration. The unit of interest is the full handler stack - Host
guard, query parsing, SQLite reads and writes, log-buffer windowing and
static-file serving - so the server runs for real and ``requests`` is the
client. Only the collaborators injected through ``GuiDeps`` are fakes; the
database, the token store and the log buffer are the real implementations over
``tmp_path``.
"""

import contextlib
import hashlib
import http.client
import http.server
import logging
import re
import socket
import sqlite3
import threading
import time
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest
import requests

from app import (
    api,
    backup,
    btttr,
    config,
    db,
    gui,
    jellyfin,
    logbuf,
    main,
    settings,
    tokens,
)
from app.posters import options_hash

from tests.support import StubSocket, fetch_all

SECRET_KEY = "real-api-key"
HDR = {"X-Requested-With": "betterposters-gui"}
REAL_FETCH_POSTER = btttr.fetch_poster
JELLYFIN_ITEM = "0123456789abcdef0123456789abcdef"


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


def store_settings(db_path, **patch):
    """Create the schema, store one settings patch and return the snapshot."""
    conn = db.init_db()
    try:
        return settings.save(patch, conn)
    finally:
        conn.close()


def settings_row(db_path):
    """Every column of the settings row, for byte-level before/after checks."""
    conn = db.init_db()
    try:
        cursor = conn.execute("SELECT * FROM settings WHERE id = 1")
        columns = [column[0] for column in cursor.description]
        return dict(zip(columns, cursor.fetchone()))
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


def test_status_shape_and_settings_redaction(client, gui_server, db_path):
    body = client.get(f"{gui_server.url}/api/status", timeout=5).json()

    assert set(body) == {"last_result", "progress", "gui_version", "uptime_seconds"}
    assert body["last_result"] == {"updated": 2, "errors": 0}
    assert isinstance(body["uptime_seconds"], int)
    assert body["gui_version"] == "dev"  # no built assets in this fixture

    store_settings(
        db_path,
        jellyfin_url="http://jellyfin.invalid",
        jellyfin_api_key=SECRET_KEY,
        run_interval_minutes=60,
    )
    response = client.get(f"{gui_server.url}/api/settings", timeout=5)
    view = response.json()

    assert SECRET_KEY not in response.text
    assert view["jellyfin_api_key_set"] is True
    assert "jellyfin_api_key" not in view
    assert view["jellyfin_url"] == "http://jellyfin.invalid"
    assert view["run_interval_minutes"] == 60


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


@pytest.mark.parametrize(
    "path",
    [
        "/api/status",
        "/items/anything",
        "/",
        "/api/preview/poster/tt1",
        f"/api/preview/jellyfin/{JELLYFIN_ITEM}",
    ],
)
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
    # /api/status is a read: advertising POST here would invite a request the
    # handler cannot serve.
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


def test_settings_snapshot_reads_the_stored_row_not_config(db_path, monkeypatch):
    """An edited value must win over the environment that seeded it."""
    monkeypatch.setattr(config, "SERVER_URL", "http://from-env.example")
    monkeypatch.setattr(config, "API_KEY", "env-key")
    monkeypatch.setattr(config, "POSTER_LANG", "fr")
    stored = store_settings(
        db_path,
        jellyfin_url="http://from-row.example",
        jellyfin_api_key="row-key",
        poster_lang="de",
    )

    snapshot = gui.settings_snapshot()

    assert snapshot["jellyfin_url"] == "http://from-row.example"
    assert snapshot["poster_lang"] == "de"
    assert snapshot["jellyfin_api_key_set"] is True
    assert snapshot["revision"] == stored.revision == 1
    assert "jellyfin_api_key" not in snapshot
    assert "row-key" not in repr(snapshot)
    assert "env-key" not in repr(snapshot)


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


def test_retry_with_a_rejected_key_blames_the_key_not_the_network(
    client, gui_server, run_env, db_path, monkeypatch
):
    seed_retry_row(db_path)
    run_env(items=[jellyfin_item()])

    def rejected():
        raise jellyfin.JellyfinAuthError("Jellyfin rejected the API key (HTTP 401)")

    monkeypatch.setattr(jellyfin, "get_media_items", rejected)
    gui_server.deps.retry_async = False

    response = client.post(
        f"{gui_server.url}/api/items/m1/refresh", headers=HDR, timeout=5
    )

    assert response.status_code == 502
    assert response.json() == {"error": "Jellyfin rejected the API key (HTTP 401)"}
    assert fetch_all(db_path, "SELECT last_error FROM posters") == [
        ("Jellyfin rejected the API key (HTTP 401)",)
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


# --- settings, tokens and info routes --------------------------------------


class ProbeResponse:
    """A scripted Jellyfin response for the connection test."""

    def __init__(self, status_code=200, payload=None, location=None):
        self.status_code = status_code
        self.headers = {} if location is None else {"Location": location}
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("no JSON body")
        return self._payload


class ProbeRecorder:
    """Stands in for gui.PROBE_SESSION and records every call."""

    def __init__(self, *outcomes):
        self._outcomes = list(outcomes)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if not self._outcomes:
            raise AssertionError(f"unexpected probe for {url}")
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class AuthAwareProbe:
    """Jellyfin as it behaves: ``/Items`` answers any key it knows, including a
    regular library user's; ``/System/Info`` is admin-only and refuses that same
    key with 401; ``/System/Info/Public`` answers anyone.

    A key the server never issued still gets 200 from the public endpoint, so a
    probe that authenticated there would call any string "Connected" - the
    defect this double exists to catch.
    """

    LIBRARY_USER = "library-user-key"
    ACCEPTED = "accepted-key"  # an admin key: every endpoint accepts it

    def __init__(self):
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(url)
        path = url.split("?")[0]
        authorization = kwargs["headers"].get("Authorization")
        library_user = f'MediaBrowser Token="{self.LIBRARY_USER}"'
        admin = f'MediaBrowser Token="{self.ACCEPTED}"'
        if path.endswith("/System/Info/Public"):
            return ProbeResponse(
                payload={"ServerName": "Living Room", "Version": "10.10.3"}
            )
        if path.endswith("/Items"):
            if authorization in (library_user, admin):
                return ProbeResponse(payload={"Items": []})
            return ProbeResponse(status_code=401)
        if path.endswith("/System/Info"):
            if authorization == admin:
                return ProbeResponse(
                    payload={"ServerName": "Living Room", "Version": "10.10.3"}
                )
            return ProbeResponse(status_code=401)
        return ProbeResponse(status_code=404)


class ItemsRejectingProbe:
    """``/Items`` refuses the key; ``/System/Info`` would have answered it.

    A key that cannot read the library must still be rejected: the probe does
    not special-case the admin-only endpoint by falling back to it.
    """

    def __init__(self):
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(url)
        if url.split("?")[0].endswith("/System/Info"):
            return ProbeResponse(
                payload={"ServerName": "Living Room", "Version": "10.10.3"}
            )
        return ProbeResponse(status_code=401)


@contextlib.contextmanager
def serving_api():
    """The real public API handler on loopback, wired to the token store."""
    deps = types.SimpleNamespace(
        last_result={},
        result_snapshot=lambda: {},
        start_time=time.monotonic(),
        sync_lock=threading.Lock(),
        verify_token=tokens.verify,
        run_once=lambda **kwargs: None,
    )
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), api.ApiHandler)
    httpd.deps = deps
    thread = threading.Thread(
        target=httpd.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_settings_get_names_every_field_and_never_the_key(
    client, gui_server, db_path, monkeypatch
):
    monkeypatch.setattr(config, "SERVER_URL", "http://from-env.example")
    monkeypatch.setattr(config, "API_KEY", "env-key")
    monkeypatch.setattr(config, "POSTER_LANG", "fr")
    store_settings(
        db_path,
        jellyfin_url="http://from-row.example",
        jellyfin_api_key=SECRET_KEY,
        poster_lang="de",
    )

    response = client.get(f"{gui_server.url}/api/settings", timeout=5)
    view = response.json()

    assert response.status_code == 200
    assert set(view) == {
        "jellyfin_url",
        "jellyfin_api_key_set",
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
    }
    # the row, not the environment that seeded it
    assert view["jellyfin_url"] == "http://from-row.example"
    assert view["poster_lang"] == "de"
    assert view["revision"] == 1
    assert view["jellyfin_api_key_set"] is True
    assert SECRET_KEY not in response.text
    assert "env-key" not in response.text


def test_patch_changes_only_the_named_column_and_bumps_the_revision(
    client, gui_server, db_path
):
    snapshot = store_settings(
        db_path,
        jellyfin_url="http://from-row.example",
        jellyfin_api_key=SECRET_KEY,
        check_workers=10,
    )
    before = settings_row(db_path)

    response = client.patch(
        f"{gui_server.url}/api/settings",
        json={"check_workers": 3},
        headers=HDR,
        timeout=5,
    )
    view = response.json()
    after = settings_row(db_path)

    assert response.status_code == 200
    assert view["check_workers"] == 3
    assert view["revision"] == snapshot.revision + 1 == before["revision"] + 1
    unchanged = set(before) - {"check_workers", "revision"}
    assert {name: before[name] for name in unchanged} == {
        name: after[name] for name in unchanged
    }
    assert after["check_workers"] == 3
    # the response is the new snapshot, and it still hides the key
    assert view == client.get(f"{gui_server.url}/api/settings", timeout=5).json()
    assert SECRET_KEY not in response.text


def test_patch_with_an_invalid_value_is_422_and_writes_nothing(
    client, gui_server, db_path
):
    store_settings(db_path, poster_lang="en", check_workers=10)
    before = settings_row(db_path)

    response = client.patch(
        f"{gui_server.url}/api/settings",
        json={"poster_lang": "klingon", "check_workers": 0},
        headers=HDR,
        timeout=5,
    )

    assert response.status_code == 422
    assert response.json() == {
        "errors": {
            "poster_lang": "must be a supported language",
            "check_workers": "must be at least 1",
        }
    }
    assert settings_row(db_path) == before


def test_patch_rejects_an_unknown_field(client, gui_server, db_path):
    store_settings(db_path)
    before = settings_row(db_path)

    response = client.patch(
        f"{gui_server.url}/api/settings",
        json={"poster_style": "art-deco"},
        headers=HDR,
        timeout=5,
    )

    assert response.status_code == 422
    assert response.json() == {"errors": {"poster_style": "unknown setting"}}
    assert settings_row(db_path) == before


def test_patch_with_a_blank_key_keeps_the_stored_key(client, gui_server, db_path):
    stored = store_settings(
        db_path, jellyfin_url="http://row.example", jellyfin_api_key=SECRET_KEY
    )

    # A blank key alone is "unchanged": no write and no revision bump.
    response = client.patch(
        f"{gui_server.url}/api/settings",
        json={"jellyfin_api_key": ""},
        headers=HDR,
        timeout=5,
    )
    assert response.status_code == 200
    assert response.json()["revision"] == stored.revision
    assert response.json()["jellyfin_api_key_set"] is True

    # A blank key next to a real change writes only the other field.
    response = client.patch(
        f"{gui_server.url}/api/settings",
        json={"poster_lang": "de", "jellyfin_api_key": ""},
        headers=HDR,
        timeout=5,
    )
    assert response.status_code == 200
    assert response.json()["revision"] == stored.revision + 1
    assert response.json()["jellyfin_api_key_set"] is True
    assert fetch_all(db_path, "SELECT jellyfin_api_key FROM settings") == [
        (SECRET_KEY,)
    ]

    # A non-blank key replaces it, and the new value never appears in the body.
    response = client.patch(
        f"{gui_server.url}/api/settings",
        json={"jellyfin_api_key": "rotated-key"},
        headers=HDR,
        timeout=5,
    )
    assert response.status_code == 200
    assert fetch_all(db_path, "SELECT jellyfin_api_key FROM settings") == [
        ("rotated-key",)
    ]
    assert "rotated-key" not in response.text


def test_patch_requires_the_custom_header(client, gui_server, db_path):
    store_settings(db_path, check_workers=10)
    before = settings_row(db_path)

    response = client.patch(
        f"{gui_server.url}/api/settings",
        json={"check_workers": 3},
        timeout=5,
    )

    assert response.status_code == 400
    assert response.json() == {"error": "missing X-Requested-With header"}
    assert settings_row(db_path) == before


def test_patch_on_a_missing_database_is_503(client, gui_server, tmp_path):
    missing = tmp_path / "missing.db"
    gui_server.deps.db_path = str(missing)

    response = client.patch(
        f"{gui_server.url}/api/settings",
        json={"check_workers": 3},
        headers=HDR,
        timeout=5,
    )

    assert response.status_code == 503
    assert missing.exists() is False


def test_the_jellyfin_probe_uses_the_stored_pair(
    client, gui_server, db_path, monkeypatch
):
    store_settings(
        db_path,
        jellyfin_url="http://jellyfin.example",
        jellyfin_api_key="stored-key",
    )
    recorder = ProbeRecorder(
        ProbeResponse(payload={"Items": []}),
        ProbeResponse(payload={"ServerName": "Living Room", "Version": "10.10.3"}),
    )
    monkeypatch.setattr(gui, "PROBE_SESSION", recorder)

    response = client.post(
        f"{gui_server.url}/api/settings/test-jellyfin", headers=HDR, timeout=5
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True, "name": "Living Room", "version": "10.10.3"}
    items, public = recorder.calls
    assert items["url"] == "http://jellyfin.example/Items?Limit=1"
    assert items["headers"]["Authorization"] == 'MediaBrowser Token="stored-key"'
    assert items["timeout"] == 5
    assert items["allow_redirects"] is False
    # the public endpoint is metadata only and carries no key
    assert public["url"] == "http://jellyfin.example/System/Info/Public"
    assert "Authorization" not in public["headers"]
    assert "stored-key" not in response.text


def test_the_probe_reads_the_name_and_version_from_the_public_endpoint(
    client, gui_server, db_path, monkeypatch
):
    """A library user's key is valid: ``/System/Info`` would call it a 401."""
    store_settings(
        db_path,
        jellyfin_url="http://jellyfin.example",
        jellyfin_api_key=AuthAwareProbe.LIBRARY_USER,
    )
    probe = AuthAwareProbe()
    monkeypatch.setattr(gui, "PROBE_SESSION", probe)

    response = client.post(
        f"{gui_server.url}/api/settings/test-jellyfin", headers=HDR, timeout=5
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True, "name": "Living Room", "version": "10.10.3"}
    assert probe.calls == [
        "http://jellyfin.example/Items?Limit=1",
        "http://jellyfin.example/System/Info/Public",
    ]


@pytest.mark.parametrize(
    "public",
    [
        pytest.param(ProbeResponse(status_code=500), id="server-error"),
        pytest.param(requests.ConnectionError("gone"), id="unreachable"),
        pytest.param(ProbeResponse(payload={}), id="no-fields"),
    ],
)
def test_the_probe_still_connects_when_the_public_info_is_unavailable(
    client, gui_server, db_path, monkeypatch, public
):
    """The name and version are decoration: losing them must not fail a key."""
    store_settings(
        db_path,
        jellyfin_url="http://jellyfin.example",
        jellyfin_api_key=AuthAwareProbe.LIBRARY_USER,
    )
    probe = ProbeRecorder(ProbeResponse(payload={"Items": []}), public)
    monkeypatch.setattr(gui, "PROBE_SESSION", probe)

    response = client.post(
        f"{gui_server.url}/api/settings/test-jellyfin", headers=HDR, timeout=5
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True, "name": "Jellyfin", "version": ""}
    assert [call["url"] for call in probe.calls] == [
        "http://jellyfin.example/Items?Limit=1",
        "http://jellyfin.example/System/Info/Public",
    ]


def test_the_probe_refuses_a_key_the_server_does_not_accept(
    client, gui_server, db_path, monkeypatch
):
    """A key Jellyfin never issued must not read as "Connected".

    ``/System/Info/Public`` answers 200 to this key too, so this test fails if
    the probe goes back to authenticating with the unauthenticated endpoint.
    """
    store_settings(
        db_path,
        jellyfin_url="http://jellyfin.example",
        jellyfin_api_key="not-a-key-the-server-knows",
    )
    probe = AuthAwareProbe()
    monkeypatch.setattr(gui, "PROBE_SESSION", probe)

    response = client.post(
        f"{gui_server.url}/api/settings/test-jellyfin", headers=HDR, timeout=5
    )

    assert response.status_code == 200
    assert response.json() == {
        "ok": False,
        "error": "Jellyfin rejected the API key (HTTP 401)",
    }
    assert probe.calls == ["http://jellyfin.example/Items?Limit=1"]


def test_a_key_refused_by_items_is_rejected_even_if_the_admin_endpoint_would_answer(
    client, gui_server, db_path, monkeypatch
):
    """The admin-only endpoint is not special-cased: no falling back to it."""
    store_settings(
        db_path,
        jellyfin_url="http://jellyfin.example",
        jellyfin_api_key="regular-user-key",
    )
    probe = ItemsRejectingProbe()
    monkeypatch.setattr(gui, "PROBE_SESSION", probe)

    response = client.post(
        f"{gui_server.url}/api/settings/test-jellyfin", headers=HDR, timeout=5
    )

    assert response.status_code == 200
    assert response.json() == {
        "ok": False,
        "error": "Jellyfin rejected the API key (HTTP 401)",
    }
    assert probe.calls == ["http://jellyfin.example/Items?Limit=1"]


def test_the_jellyfin_probe_tests_a_candidate_pair_without_saving_it(
    client, gui_server, db_path, monkeypatch
):
    stored = store_settings(
        db_path,
        jellyfin_url="http://stored.example",
        jellyfin_api_key="stored-key",
    )
    recorder = ProbeRecorder(
        ProbeResponse(payload={"Items": []}),
        ProbeResponse(payload={"ServerName": "New", "Version": "1"}),
    )
    monkeypatch.setattr(gui, "PROBE_SESSION", recorder)

    response = client.post(
        f"{gui_server.url}/api/settings/test-jellyfin",
        json={"url": "http://candidate.example/", "api_key": "candidate-key"},
        headers=HDR,
        timeout=5,
    )

    assert response.status_code == 200
    assert response.json()["ok"] is True
    items, public = recorder.calls
    assert items["url"] == "http://candidate.example/Items?Limit=1"
    assert items["headers"]["Authorization"] == 'MediaBrowser Token="candidate-key"'
    assert public["url"] == "http://candidate.example/System/Info/Public"
    assert "candidate-key" not in response.text
    assert fetch_all(
        db_path, "SELECT jellyfin_url, jellyfin_api_key, revision FROM settings"
    ) == [("http://stored.example", "stored-key", stored.revision)]


@pytest.mark.parametrize(
    "outcome,expected",
    [
        pytest.param(
            requests.ConnectionError("connection refused"),
            "ConnectionError",
            id="unreachable",
        ),
        pytest.param(
            ProbeResponse(status_code=401),
            "Jellyfin rejected the API key (HTTP 401)",
            id="rejected",
        ),
        pytest.param(ProbeResponse(payload=None), "non-JSON", id="not-json"),
        pytest.param(ProbeResponse(payload=[1, 2]), "unexpected", id="not-an-object"),
    ],
)
def test_a_failed_probe_is_still_a_200_with_ok_false(
    client, gui_server, db_path, monkeypatch, outcome, expected
):
    store_settings(
        db_path, jellyfin_url="http://jellyfin.example", jellyfin_api_key=SECRET_KEY
    )
    monkeypatch.setattr(gui, "PROBE_SESSION", ProbeRecorder(outcome))

    response = client.post(
        f"{gui_server.url}/api/settings/test-jellyfin", headers=HDR, timeout=5
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert expected in body["error"]
    assert SECRET_KEY not in response.text


def test_the_probe_does_not_follow_a_redirect_to_another_host(
    client, gui_server, db_path, monkeypatch
):
    store_settings(
        db_path, jellyfin_url="http://jellyfin.example", jellyfin_api_key=SECRET_KEY
    )
    recorder = ProbeRecorder(
        ProbeResponse(status_code=302, location="http://attacker.example/info")
    )
    monkeypatch.setattr(gui, "PROBE_SESSION", recorder)

    response = client.post(
        f"{gui_server.url}/api/settings/test-jellyfin", headers=HDR, timeout=5
    )

    assert response.status_code == 200
    assert response.json() == {
        "ok": False,
        "error": "Jellyfin redirected to another host",
    }
    assert len(recorder.calls) == 1


def test_the_probe_follows_a_same_host_redirect(
    client, gui_server, db_path, monkeypatch
):
    store_settings(
        db_path, jellyfin_url="http://jellyfin.example", jellyfin_api_key=SECRET_KEY
    )
    recorder = ProbeRecorder(
        ProbeResponse(status_code=302, location="/Items?Limit=1&moved=1"),
        ProbeResponse(payload={"Items": []}),
        ProbeResponse(payload={"ServerName": "S", "Version": "2"}),
    )
    monkeypatch.setattr(gui, "PROBE_SESSION", recorder)

    body = client.post(
        f"{gui_server.url}/api/settings/test-jellyfin", headers=HDR, timeout=5
    ).json()

    assert body["ok"] is True
    assert [call["url"] for call in recorder.calls] == [
        "http://jellyfin.example/Items?Limit=1",
        "http://jellyfin.example/Items?Limit=1&moved=1",
        "http://jellyfin.example/System/Info/Public",
    ]


def test_the_probe_refuses_a_stored_key_with_a_control_character(
    client, gui_server, db_path, monkeypatch
):
    """The key never reaches a header, so ``InvalidHeader`` can never echo it.

    ``save()`` refuses such a key, but seeding from ``API_KEY`` does not go
    through ``save()``: a hostile ``.env`` can still put one in the row.
    """
    store_settings(db_path, jellyfin_url="http://jellyfin.example")
    hostile = "key\nwith-a-newline"
    conn = db.init_db()
    try:
        conn.execute(
            "UPDATE settings SET jellyfin_api_key = ? WHERE id = 1", (hostile,)
        )
        conn.commit()
        settings.load(conn)  # publish the row as the live snapshot
    finally:
        conn.close()
    recorder = ProbeRecorder()  # any request would fail the test
    monkeypatch.setattr(gui, "PROBE_SESSION", recorder)

    response = client.post(
        f"{gui_server.url}/api/settings/test-jellyfin", headers=HDR, timeout=5
    )

    assert response.status_code == 200
    assert response.json() == {
        "ok": False,
        "error": "Jellyfin API key must not contain control characters",
    }
    assert recorder.calls == []
    assert "with-a-newline" not in response.text


def test_the_probe_without_configuration_reports_it(
    client, gui_server, db_path, monkeypatch
):
    store_settings(db_path, jellyfin_url="", jellyfin_api_key="")
    recorder = ProbeRecorder()  # any request would fail the test
    monkeypatch.setattr(gui, "PROBE_SESSION", recorder)

    body = client.post(
        f"{gui_server.url}/api/settings/test-jellyfin", headers=HDR, timeout=5
    ).json()

    assert body == {"ok": False, "error": "Jellyfin URL is not configured"}
    assert recorder.calls == []


def test_token_create_returns_the_plaintext_once_and_the_list_omits_it(
    client, gui_server, token_store, db_path
):
    response = client.post(
        f"{gui_server.url}/api/tokens",
        json={"name": "  home-assistant  "},
        headers=HDR,
        timeout=5,
    )
    created = response.json()

    assert response.status_code == 201
    assert created["name"] == "home-assistant"
    assert created["source"] == "gui"
    assert created["revoked_at"] is None
    assert created["prefix"] == created["token"][:8]
    assert fetch_all(
        db_path, "SELECT token_hash FROM api_tokens WHERE id = ?", (created["id"],)
    ) == [(hashlib.sha256(created["token"].encode()).hexdigest(),)]

    listing = client.get(f"{gui_server.url}/api/tokens", timeout=5)
    rows = listing.json()

    assert listing.status_code == 200
    assert [row["id"] for row in rows] == [created["id"]]
    assert set(rows[0]) == {
        "id",
        "name",
        "prefix",
        "source",
        "created_at",
        "last_used_at",
        "revoked_at",
    }
    assert created["token"] not in listing.text
    assert "token_hash" not in listing.text


@pytest.mark.parametrize(
    "payload,message",
    [
        pytest.param({}, "must be text", id="missing"),
        pytest.param({"name": ""}, "must not be empty", id="empty"),
        pytest.param({"name": "   "}, "must not be empty", id="blank"),
        pytest.param({"name": 7}, "must be text", id="not-text"),
        pytest.param(
            {"name": "x" * 101}, "must be at most 100 characters", id="too-long"
        ),
    ],
)
def test_token_create_rejects_an_invalid_name(
    client, gui_server, token_store, db_path, payload, message
):
    response = client.post(
        f"{gui_server.url}/api/tokens",
        json=payload,
        headers=HDR,
        timeout=5,
    )

    assert response.status_code == 422
    assert response.json() == {"errors": {"name": message}}
    assert fetch_all(db_path, "SELECT COUNT(*) FROM api_tokens") == [(0,)]


def test_token_routes_require_the_custom_header(client, gui_server, token_store):
    created = client.post(
        f"{gui_server.url}/api/tokens", json={"name": "ci"}, timeout=5
    )
    revoked = client.delete(f"{gui_server.url}/api/tokens/anything", timeout=5)

    assert created.status_code == 400
    assert revoked.status_code == 400


def test_token_list_on_a_missing_database_is_503(client, gui_server, tmp_path):
    missing = tmp_path / "missing.db"
    gui_server.deps.db_path = str(missing)

    response = client.get(f"{gui_server.url}/api/tokens", timeout=5)

    assert response.status_code == 503
    assert missing.exists() is False


def test_a_revoked_token_is_204_then_401_on_the_public_api(
    client, gui_server, token_store
):
    created = client.post(
        f"{gui_server.url}/api/tokens",
        json={"name": "automation"},
        headers=HDR,
        timeout=5,
    ).json()
    auth = {"X-API-Token": created["token"]}

    with serving_api() as api_url:
        assert (
            client.get(f"{api_url}/status", headers=auth, timeout=5).status_code == 200
        )

        response = client.delete(
            f"{gui_server.url}/api/tokens/{created['id']}", headers=HDR, timeout=5
        )
        assert response.status_code == 204
        assert response.content == b""

        assert (
            client.get(f"{api_url}/status", headers=auth, timeout=5).status_code == 401
        )

    rows = client.get(f"{gui_server.url}/api/tokens", timeout=5).json()
    assert rows[0]["revoked_at"] is not None
    assert tokens.verify(created["token"]) is False


def test_revoking_an_unknown_or_revoked_token_is_404(
    client, gui_server, token_store, db_path
):
    unknown = client.delete(f"{gui_server.url}/api/tokens/nope", headers=HDR, timeout=5)
    assert unknown.status_code == 404
    assert unknown.json() == {"error": "token not found"}

    created = client.post(
        f"{gui_server.url}/api/tokens",
        json={"name": "twice"},
        headers=HDR,
        timeout=5,
    ).json()
    assert (
        client.delete(
            f"{gui_server.url}/api/tokens/{created['id']}", headers=HDR, timeout=5
        ).status_code
        == 204
    )
    again = client.delete(
        f"{gui_server.url}/api/tokens/{created['id']}", headers=HDR, timeout=5
    )
    assert again.status_code == 404
    assert fetch_all(
        db_path, "SELECT COUNT(*) FROM api_tokens WHERE revoked_at IS NULL"
    ) == [(0,)]


def test_info_uses_public_api_url_and_masks_the_token(
    client, gui_server, token_store, monkeypatch
):
    monkeypatch.setattr(config, "PUBLIC_API_URL", "https://posters.example/api/")
    monkeypatch.setattr(config, "API_PORT", "9999")
    created = client.post(
        f"{gui_server.url}/api/tokens",
        json={"name": "docs"},
        headers=HDR,
        timeout=5,
    ).json()

    response = client.get(f"{gui_server.url}/api/info", timeout=5)
    body = response.json()

    assert response.status_code == 200
    assert body["public_api_url"] == "https://posters.example/api"
    # the deployment's own address decides the scheme, for both URLs
    assert body["gui_url"] == gui_server.url.replace("http://", "https://", 1)
    assert body["gui_version"] == "dev"
    assert isinstance(body["uptime_seconds"], int)
    examples = body["curl_examples"]
    assert set(examples) == {"status", "metrics", "refresh"}
    assert examples["status"] == (
        'curl -s -H "X-API-Token: <token>" https://posters.example/api/status'
    )
    assert examples["refresh"].startswith("curl -s -X POST")
    for command in examples.values():
        assert "<token>" in command
        assert "https://posters.example/api" in command
        assert created["token"] not in command
    assert created["token"] not in response.text


def test_info_publishes_the_endpoint_catalog(client, gui_server, monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_API_URL", "")
    monkeypatch.setattr(config, "API_PORT", "9123")

    body = client.get(f"{gui_server.url}/api/info", timeout=5).json()
    endpoints = body["endpoints"]

    # the console renders the list in this order, so the order is the contract
    assert [(row["method"], row["path"]) for row in endpoints] == [
        ("GET", "/health"),
        ("GET", "/status"),
        ("GET", "/metrics"),
        ("POST", "/refresh"),
    ]
    for row in endpoints:
        assert set(row) == {
            "method",
            "path",
            "summary",
            "auth",
            "rate_limited",
            "example",
        }
        # the token is a placeholder, never a secret, and only where one is needed
        assert ("<token>" in row["example"]) is (row["auth"] == "token")
    assert endpoints[0]["auth"] == "none (loopback only)"
    assert endpoints[0]["rate_limited"] is False
    # /health is loopback only, so its example never names the public base
    assert endpoints[0]["example"] == "curl -s http://127.0.0.1:<API_PORT>/health"
    assert all(row["rate_limited"] is True for row in endpoints[1:])
    for row in endpoints[1:]:
        assert "http://127.0.0.1:9123" in row["example"]
        assert "X-API-Token: <token>" in row["example"]
    assert endpoints[3]["example"].startswith("curl -s -X POST")


def test_endpoint_catalog_prints_the_live_rate_limits(
    client, gui_server, monkeypatch, live_settings
):
    # config only seeds the row; the catalog must follow the snapshot a request
    # is served with, so the two are given different numbers on purpose
    monkeypatch.setattr(config, "API_RATE_LIMIT", 5)
    monkeypatch.setattr(config, "API_GLOBAL_REFRESH_LIMIT", 20)
    monkeypatch.setattr(config, "API_STATUS_RATE_LIMIT", 30)
    live_settings(
        api_rate_limit=7,
        api_global_refresh_limit=11,
        api_status_rate_limit=13,
    )

    endpoints = client.get(f"{gui_server.url}/api/info", timeout=5).json()["endpoints"]
    summaries = {row["path"]: row["summary"] for row in endpoints}

    assert "13 requests/min per client" in summaries["/status"]
    assert "13 requests/min per client" in summaries["/metrics"]
    assert "7 requests/min per client" in summaries["/refresh"]
    assert "11 requests/min in total" in summaries["/refresh"]
    for stale in ("5 requests", "20 requests", "30 requests"):
        assert all(stale not in summary for summary in summaries.values())


def test_info_falls_back_to_the_request_host_and_api_port(
    client, gui_server, monkeypatch
):
    monkeypatch.setattr(config, "PUBLIC_API_URL", "")
    monkeypatch.setattr(config, "API_PORT", "9123")

    body = client.get(f"{gui_server.url}/api/info", timeout=5).json()

    assert body["public_api_url"] == "http://127.0.0.1:9123"
    assert body["curl_examples"]["status"] == (
        'curl -s -H "X-API-Token: <token>" http://127.0.0.1:9123/status'
    )


def test_info_reports_the_api_as_enabled_when_api_port_is_set(
    client, gui_server, monkeypatch
):
    monkeypatch.setattr(config, "API_PORT", "9123")

    body = client.get(f"{gui_server.url}/api/info", timeout=5).json()

    # a JSON boolean, not the string the config holds
    assert body["api_enabled"] is True


def test_info_reports_the_api_as_disabled_without_api_port(
    client, gui_server, monkeypatch
):
    monkeypatch.setattr(config, "PUBLIC_API_URL", "")
    monkeypatch.setattr(config, "API_PORT", "")

    response = client.get(f"{gui_server.url}/api/info", timeout=5)

    assert response.status_code == 200
    body = response.json()
    assert body["api_enabled"] is False
    # the rest of the payload stays: the SPA still prints the GUI's own address
    assert body["gui_url"] == gui_server.url
    assert body["public_api_url"] == gui_server.url


@pytest.mark.parametrize(
    "path,allow",
    [
        pytest.param("/api/settings", "GET, PATCH", id="settings"),
        pytest.param("/api/settings/test-jellyfin", "POST", id="probe"),
        pytest.param("/api/tokens", "GET, POST", id="tokens"),
        pytest.param("/api/tokens/abc", "DELETE", id="one-token"),
        pytest.param("/api/run", "POST", id="run"),
        pytest.param("/api/status", "GET", id="status"),
        pytest.param("/api/items", "GET", id="items"),
        pytest.param("/api/items/id-1/refresh", "POST", id="refresh-one-item"),
        pytest.param("/api/logs", "GET", id="logs"),
        pytest.param("/api/info", "GET", id="info"),
        pytest.param("/api/backup", "POST", id="backup-create"),
        pytest.param("/api/backups", "GET", id="backups-list"),
        pytest.param(
            "/api/backups/betterposters-20260101-000000.db", "GET", id="backup-download"
        ),
        pytest.param("/api/preview/poster/tt1", "GET", id="poster-preview"),
        pytest.param("/api/preview/jellyfin/" + "a" * 32, "GET", id="jellyfin-preview"),
        pytest.param("/health", "GET", id="health"),
        pytest.param("/api/nope", "GET, POST", id="unknown"),
    ],
)
def test_405_advertises_the_methods_of_the_path(client, gui_server, path, allow):
    response = client.put(f"{gui_server.url}{path}", timeout=5)

    assert response.status_code == 405
    assert response.headers["Allow"] == allow
    assert response.json() == {"error": "method not allowed"}


@pytest.mark.parametrize(
    "public,forwarded,expected",
    [
        pytest.param("https://posters.example/api", None, "https", id="public-https"),
        pytest.param("http://posters.example/api", None, "http", id="public-http"),
        pytest.param(
            "https://posters.example/api", "http", "https", id="public-beats-forwarded"
        ),
        pytest.param("", "https", "https", id="forwarded-https"),
        pytest.param("", "http", "http", id="forwarded-http"),
        pytest.param("", "HTTPS", "https", id="forwarded-normalised"),
        pytest.param("", "ftp", "http", id="forwarded-untrusted"),
        pytest.param("", None, "http", id="default"),
    ],
)
def test_info_scheme_follows_public_url_then_forwarded_proto(
    client, gui_server, monkeypatch, public, forwarded, expected
):
    monkeypatch.setattr(config, "PUBLIC_API_URL", public)
    monkeypatch.setattr(config, "API_PORT", "9123")
    headers = {} if forwarded is None else {"X-Forwarded-Proto": forwarded}

    body = client.get(f"{gui_server.url}/api/info", headers=headers, timeout=5).json()

    host = gui_server.url.split("://", 1)[1]
    assert body["gui_url"] == f"{expected}://{host}"
    if public:
        assert body["public_api_url"] == public
    else:
        assert body["public_api_url"] == f"{expected}://127.0.0.1:9123"


def test_patch_with_a_valid_and_an_unknown_field_applies_neither(
    client, gui_server, db_path
):
    store_settings(db_path, check_workers=10)
    before = settings_row(db_path)

    response = client.patch(
        f"{gui_server.url}/api/settings",
        json={"check_workers": 3, "poster_style": "art-deco"},
        headers=HDR,
        timeout=5,
    )

    assert response.status_code == 422
    assert response.json() == {"errors": {"poster_style": "unknown setting"}}
    assert settings_row(db_path) == before
    view = client.get(f"{gui_server.url}/api/settings", timeout=5).json()
    assert view["check_workers"] == 10


def _api_token(client, gui_server, name="limits"):
    return client.post(
        f"{gui_server.url}/api/tokens",
        json={"name": name},
        headers=HDR,
        timeout=5,
    ).json()["token"]


def test_a_saved_status_limit_applies_to_the_running_api(
    client, gui_server, token_store
):
    token = _api_token(client, gui_server)
    saved = client.patch(
        f"{gui_server.url}/api/settings",
        json={"api_status_rate_limit": 1},
        headers=HDR,
        timeout=5,
    )
    assert saved.status_code == 200
    assert saved.json()["api_status_rate_limit"] == 1

    auth = {"X-API-Token": token}
    with serving_api() as api_url:
        first = client.get(f"{api_url}/status", headers=auth, timeout=5)
        second = client.get(f"{api_url}/status", headers=auth, timeout=5)

    assert first.status_code == 200
    assert second.status_code == 429
    assert second.json() == {"error": "rate limit exceeded"}


def test_a_saved_lockout_policy_applies_to_the_running_api(
    client, gui_server, token_store
):
    saved = client.patch(
        f"{gui_server.url}/api/settings",
        json={"auth_fail_limit": 2, "auth_lockout_minutes": 7},
        headers=HDR,
        timeout=5,
    )
    assert saved.status_code == 200
    assert saved.json()["auth_fail_limit"] == 2
    assert saved.json()["auth_lockout_minutes"] == 7

    wrong = {"X-API-Token": "wrong"}
    with serving_api() as api_url:
        responses = [
            client.get(f"{api_url}/status", headers=wrong, timeout=5) for _ in range(3)
        ]

    # the stored limit decides when the lockout starts...
    assert [r.status_code for r in responses] == [401, 403, 403]
    # ...and the stored window decides how long it lasts
    assert responses[2].headers["Retry-After"] == str(7 * 60)


def test_a_saved_refresh_limit_applies_to_the_running_api(
    client, gui_server, token_store
):
    token = _api_token(client, gui_server)
    saved = client.patch(
        f"{gui_server.url}/api/settings",
        json={"api_rate_limit": 1},
        headers=HDR,
        timeout=5,
    )
    assert saved.status_code == 200

    auth = {"X-API-Token": token}
    with serving_api() as api_url:
        first = client.post(f"{api_url}/refresh", headers=auth, timeout=5)
        second = client.post(f"{api_url}/refresh", headers=auth, timeout=5)

    assert first.status_code == 202
    assert second.status_code == 429


# --- previews --------------------------------------------------------------


class PreviewResponse:
    """A scripted upstream image response, streamed as ``requests`` would.

    ``chunks`` is what ``iter_content`` yields, so a test can script a body over
    many reads (or over the byte cap) without building one big blob; ``content``
    is the same body as a single attribute, which is what the pre-streaming code
    read and therefore what a regression would read again.
    """

    def __init__(
        self,
        status_code=200,
        body=b"RIFF----WEBP",
        content_type="image/webp",
        location=None,
        chunks=None,
    ):
        self.status_code = status_code
        self.content = body
        self._chunks = chunks
        self.closed = False
        self.headers = {}
        if content_type is not None:
            self.headers["Content-Type"] = content_type
        if location is not None:
            self.headers["Location"] = location

    def iter_content(self, chunk_size=1):
        if self._chunks is not None:
            yield from self._chunks
            return
        yield self.content

    def close(self):
        self.closed = True


class PreviewRecorder:
    """Stands in for gui.PREVIEW_SESSION and records every call in order."""

    def __init__(self, *outcomes):
        self._outcomes = list(outcomes)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if not self._outcomes:
            raise AssertionError(f"unexpected preview fetch for {url}")
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture(autouse=True)
def reset_preview_cache():
    """The preview cache is process state; no test may inherit another's entry."""
    gui.PREVIEW_CACHE.clear()
    yield
    gui.PREVIEW_CACHE.clear()


def recording_preview_session(monkeypatch, *outcomes):
    """Install a recording preview session; the route must use only this one."""
    session = PreviewRecorder(*outcomes)
    monkeypatch.setattr(gui, "PREVIEW_SESSION", session)
    return session


def test_poster_preview_requests_the_exact_btttr_url(client, gui_server, monkeypatch):
    session = recording_preview_session(
        monkeypatch, PreviewResponse(body=b"webp-bytes")
    )

    response = client.get(
        f"{gui_server.url}/api/preview/poster/tt0133093"
        "?trend=0&quality=1&genre=0&rating=1&age=1&rs=IM&lang=pl",
        timeout=5,
    )

    assert response.status_code == 200
    assert response.content == b"webp-bytes"
    # the upstream type and the proxy's own caching rule
    assert response.headers["Content-Type"] == "image/webp"
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Content-Security-Policy"] == "default-src 'none'"
    assert session.calls == [
        {
            "url": "https://btttr.cc/poster-rqa/imdb/poster-default/tt0133093.jpg"
            "?tag=none&lang=pl&rs=IM",
            "headers": {},
            "timeout": 5.0,
            "allow_redirects": False,
            # the body is streamed, so the byte cap and the deadline can apply
            "stream": True,
        }
    ]


@pytest.mark.parametrize(
    "query",
    [
        pytest.param("", id="no-query"),
        pytest.param(
            "?trend=&quality=&genre=&rating=&age=&rs=&lang=", id="empty-values"
        ),
    ],
)
def test_poster_preview_defaults_to_the_stored_options(
    client, gui_server, db_path, monkeypatch, query
):
    store_settings(
        db_path,
        poster_lang="de",
        poster_trend_tags=False,
        poster_quality_tags=True,
        poster_show_genre=False,
        poster_show_rating=True,
        poster_age_rating=True,
        poster_rating_source="RT",
    )
    session = recording_preview_session(monkeypatch, PreviewResponse())

    response = client.get(f"{gui_server.url}/api/preview/poster/tt1{query}", timeout=5)

    assert response.status_code == 200
    assert session.calls[0]["url"] == (
        "https://btttr.cc/poster-rqa/imdb/poster-default/tt1.jpg?tag=none&lang=de&rs=RT"
    )


def test_poster_preview_overrides_only_the_named_options(
    client, gui_server, db_path, monkeypatch
):
    store_settings(db_path, poster_lang="fr", poster_trend_tags=False)
    session = recording_preview_session(monkeypatch, PreviewResponse())

    response = client.get(
        f"{gui_server.url}/api/preview/poster/tt1?lang=en&trend=1", timeout=5
    )

    assert response.status_code == 200
    # the stored "fr" and "trend off" are overridden, and both values are now
    # their defaults, which the builder omits from the URL entirely
    assert session.calls[0]["url"] == (
        "https://btttr.cc/poster/imdb/poster-default/tt1.jpg"
    )


def test_poster_preview_serves_a_second_identical_call_from_cache(
    client, gui_server, monkeypatch
):
    session = recording_preview_session(
        monkeypatch,
        PreviewResponse(body=b"first", content_type="image/png"),
        PreviewResponse(body=b"second"),
        PreviewResponse(body=b"third"),
    )
    url = f"{gui_server.url}/api/preview/poster/tt1?quality=1"

    first = client.get(url, timeout=5)
    second = client.get(url, timeout=5)

    assert [first.content, second.content] == [b"first", b"first"]
    # the cached answer keeps both halves of the entry, the type included
    assert [first.headers["Content-Type"], second.headers["Content-Type"]] == [
        "image/png",
        "image/png",
    ]
    assert len(session.calls) == 1

    # a different option set is a different image and a different key
    other = client.get(f"{gui_server.url}/api/preview/poster/tt1?quality=0", timeout=5)
    assert other.content == b"second"
    assert len(session.calls) == 2

    # so is a different id under the same options
    third = client.get(f"{gui_server.url}/api/preview/poster/tt2?quality=1", timeout=5)
    assert third.content == b"third"
    assert len(session.calls) == 3


@pytest.mark.parametrize(
    "imdb_id",
    [
        "nope",
        "tt",
        "tt0133093x",
        "tt12345678901",
        "tt12%2F..",
        "tt%20",
        "tt-1",
        # a bare ``$`` anchor would accept this: ``$`` matches before a newline
        "tt1%0A",
        "tt0133093%0A",
    ],
)
def test_poster_preview_rejects_a_malformed_imdb_id(
    client, gui_server, monkeypatch, imdb_id
):
    session = recording_preview_session(monkeypatch, PreviewResponse())

    response = client.get(f"{gui_server.url}/api/preview/poster/{imdb_id}", timeout=5)

    assert response.status_code == 400
    assert response.json() == {"error": "invalid imdb id"}
    assert session.calls == []


@pytest.mark.parametrize(
    "query,parameter",
    [
        pytest.param("lang=klingon", "lang", id="language"),
        pytest.param("rs=imdb", "rs", id="rating-source-case"),
        pytest.param("trend=maybe", "trend", id="flag"),
        pytest.param("quality=2", "quality", id="flag-number"),
    ],
)
def test_poster_preview_rejects_an_unknown_option_value(
    client, gui_server, monkeypatch, query, parameter
):
    session = recording_preview_session(monkeypatch, PreviewResponse())

    response = client.get(f"{gui_server.url}/api/preview/poster/tt1?{query}", timeout=5)

    assert response.status_code == 400
    assert response.json() == {"error": f"invalid query parameter: {parameter}"}
    assert session.calls == []


def test_poster_preview_maps_an_upstream_404(client, gui_server, monkeypatch):
    missing = PreviewResponse(status_code=404, content_type="text/plain")
    session = recording_preview_session(
        monkeypatch,
        missing,
        PreviewResponse(status_code=404, content_type="text/plain"),
    )
    url = f"{gui_server.url}/api/preview/poster/tt1"

    first = client.get(url, timeout=5)
    second = client.get(url, timeout=5)

    assert [first.status_code, second.status_code] == [404, 404]
    assert first.json() == {"error": "poster not found"}
    # a failure is not an image: it must not be cached
    assert len(session.calls) == 2
    # the body is never read, and the response is still closed
    assert missing.closed


@pytest.mark.parametrize(
    "outcome,message",
    [
        pytest.param(
            PreviewResponse(status_code=500),
            "poster service returned HTTP 500",
            id="upstream-500",
        ),
        pytest.param(
            PreviewResponse(status_code=302, location="https://evil.example/x"),
            "poster service returned HTTP 302",
            id="redirect-not-followed",
        ),
        pytest.param(
            requests.exceptions.Timeout("slow"),
            "poster service timed out",
            id="timeout",
        ),
        pytest.param(
            requests.exceptions.ConnectionError("down"),
            "poster service unreachable",
            id="unreachable",
        ),
    ],
)
def test_poster_preview_maps_an_upstream_failure_to_502(
    client, gui_server, monkeypatch, outcome, message
):
    session = recording_preview_session(monkeypatch, outcome)

    response = client.get(f"{gui_server.url}/api/preview/poster/tt1", timeout=5)

    assert response.status_code == 502
    assert response.json() == {"error": message}
    assert len(session.calls) == 1
    assert "evil.example" not in response.text


@pytest.mark.parametrize(
    "upstream,expected",
    [
        pytest.param("image/avif", "image/avif", id="kept"),
        pytest.param("image/png; charset=binary", "image/png", id="parameter-dropped"),
        pytest.param("IMAGE/PNG", "image/png", id="lower-cased"),
        pytest.param("text/html", "image/webp", id="not-an-image"),
        # an SVG is a document that can carry script, served from our own origin
        pytest.param("image/svg+xml", "image/webp", id="svg-refused"),
        pytest.param("image/webp\r\nX-Evil: 1", "image/webp", id="header-injection"),
        pytest.param("", "image/webp", id="missing"),
    ],
)
def test_preview_echoes_only_a_plausible_image_type(
    client, gui_server, monkeypatch, upstream, expected
):
    recording_preview_session(monkeypatch, PreviewResponse(content_type=upstream))

    response = client.get(f"{gui_server.url}/api/preview/poster/tt1", timeout=5)

    assert response.status_code == 200
    assert response.headers["Content-Type"] == expected
    assert "X-Evil" not in response.headers


def test_poster_preview_aborts_a_body_over_the_byte_cap(
    client, gui_server, monkeypatch
):
    """A body past the cap is abandoned mid-stream, not read and then dropped."""
    oversized = PreviewResponse(
        body=b"x" * (gui._PREVIEW_MAX_BODY + 1),
        chunks=[b"x" * gui._PREVIEW_CHUNK]
        * (gui._PREVIEW_MAX_BODY // gui._PREVIEW_CHUNK + 1),
    )
    session = recording_preview_session(monkeypatch, oversized, oversized)
    url = f"{gui_server.url}/api/preview/poster/tt1"

    first = client.get(url, timeout=10)
    second = client.get(url, timeout=10)

    assert [first.status_code, second.status_code] == [502, 502]
    assert first.json() == {"error": "poster service response is too large"}
    # an abandoned body is not an entry: the second call goes upstream again
    assert len(session.calls) == 2
    assert oversized.closed


def test_poster_preview_aborts_when_the_deadline_passes(
    client, gui_server, monkeypatch
):
    """A trickle keeps the read timeout alive; the wall clock ends it anyway."""
    clock = [0.0]
    monkeypatch.setattr(gui, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))

    class Trickle(PreviewResponse):
        def iter_content(self, chunk_size=1):
            for _ in range(20):
                clock[0] += 3.0
                yield b"x" * 1024

    session = recording_preview_session(monkeypatch, Trickle())

    response = client.get(f"{gui_server.url}/api/preview/poster/tt1", timeout=5)

    assert response.status_code == 502
    assert response.json() == {"error": "poster service response took too long"}
    assert len(session.calls) == 1


def test_preview_cache_expires_after_its_ttl(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(gui, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    cache = gui.PreviewCache(ttl=10.0, max_entries=4)
    cache.put(("k",), "image/webp", b"body")

    clock[0] = 9.9
    assert cache.get(("k",)) == ("image/webp", b"body")

    clock[0] = 10.0
    assert cache.get(("k",)) is None


def test_preview_cache_evicts_the_oldest_entry_and_skips_oversized_bodies():
    cache = gui.PreviewCache(ttl=60.0, max_entries=2)
    cache.put(("a",), "image/webp", b"a")
    cache.put(("b",), "image/webp", b"b")
    # refreshing an entry does not cost another one its place
    cache.put(("a",), "image/webp", b"a2")
    cache.put(("c",), "image/webp", b"c")

    assert cache.get(("a",)) == ("image/webp", b"a2")
    assert cache.get(("b",)) is None
    assert cache.get(("c",)) == ("image/webp", b"c")

    cache.put(("big",), "image/webp", b"x" * (gui._PREVIEW_MAX_BODY + 1))
    assert cache.get(("big",)) is None


def test_preview_cache_evicts_by_total_bytes_and_refuses_an_oversized_entry():
    """The count is not the only bound: 64 entries of 4 MB would be a leak."""
    cache = gui.PreviewCache(ttl=60.0, max_entries=100, max_bytes=10)
    cache.put(("a",), "image/webp", b"x" * 6)
    cache.put(("b",), "image/webp", b"x" * 6)

    # 12 bytes do not fit in a 10-byte budget, so the oldest goes
    assert cache.get(("a",)) is None
    assert cache.get(("b",)) == ("image/webp", b"x" * 6)

    # an entry larger than the whole budget is refused, and evicts nothing
    cache.put(("c",), "image/webp", b"x" * 11)
    assert cache.get(("c",)) is None
    assert cache.get(("b",)) == ("image/webp", b"x" * 6)


def test_jellyfin_cover_sends_the_stored_key(client, gui_server, db_path, monkeypatch):
    store_settings(
        db_path, jellyfin_url="http://jellyfin.test", jellyfin_api_key="cover-key"
    )
    session = recording_preview_session(
        monkeypatch, PreviewResponse(body=b"\x89PNG-body", content_type="image/png")
    )

    response = client.get(
        f"{gui_server.url}/api/preview/jellyfin/{JELLYFIN_ITEM}", timeout=5
    )

    assert response.status_code == 200
    assert response.content == b"\x89PNG-body"
    assert response.headers["Content-Type"] == "image/png"
    assert response.headers["Cache-Control"] == "no-store"
    assert session.calls == [
        {
            "url": f"http://jellyfin.test/Items/{JELLYFIN_ITEM}/Images/Primary",
            "headers": {"Authorization": 'MediaBrowser Token="cover-key"'},
            "timeout": 5.0,
            "allow_redirects": False,
            "stream": True,
        }
    ]
    # the key travels in a header and appears nowhere in the answer
    assert b"cover-key" not in response.content
    assert response.headers["Content-Security-Policy"] == "default-src 'none'"


@pytest.mark.parametrize(
    "outcome,status,message",
    [
        pytest.param(
            PreviewResponse(status_code=404, content_type="text/plain"),
            404,
            "cover not found",
            id="not-found",
        ),
        pytest.param(
            requests.exceptions.Timeout("slow"),
            502,
            "Jellyfin timed out",
            id="timeout",
        ),
    ],
)
def test_jellyfin_cover_maps_an_upstream_failure(
    client, gui_server, db_path, monkeypatch, outcome, status, message
):
    store_settings(
        db_path, jellyfin_url="http://jellyfin.test", jellyfin_api_key="cover-key"
    )
    session = recording_preview_session(monkeypatch, outcome)

    response = client.get(
        f"{gui_server.url}/api/preview/jellyfin/{JELLYFIN_ITEM}", timeout=5
    )

    assert response.status_code == status
    assert response.json() == {"error": message}
    assert len(session.calls) == 1
    assert b"cover-key" not in response.content


def test_jellyfin_cover_does_not_follow_a_redirect_to_another_host(
    client, gui_server, db_path, monkeypatch
):
    store_settings(
        db_path, jellyfin_url="http://jellyfin.test", jellyfin_api_key="cover-key"
    )
    session = recording_preview_session(
        monkeypatch,
        PreviewResponse(status_code=302, location="http://evil.example/cover.webp"),
    )

    response = client.get(
        f"{gui_server.url}/api/preview/jellyfin/{JELLYFIN_ITEM}", timeout=5
    )

    assert response.status_code == 502
    assert response.json() == {"error": "Jellyfin returned HTTP 302"}
    assert len(session.calls) == 1
    assert "evil.example" not in response.text


def test_jellyfin_cover_requires_a_configured_server(
    client, gui_server, db_path, monkeypatch
):
    store_settings(db_path, jellyfin_url="")
    session = recording_preview_session(monkeypatch, PreviewResponse())

    response = client.get(
        f"{gui_server.url}/api/preview/jellyfin/{JELLYFIN_ITEM}", timeout=5
    )

    assert response.status_code == 502
    assert response.json() == {"error": "Jellyfin is not configured"}
    assert session.calls == []


@pytest.mark.parametrize(
    "item_id",
    [
        "short!",
        "a" * 65,
        "..%2F..%2Fetc%2Fpasswd",
        "0123456789abcdef0123456789abcde%2F",
        "0123456789abcdef0123456789abcde%E2%82%AC",
        # a bare ``$`` anchor would accept a trailing newline
        "abc%0A",
        "0123456789abcdef0123456789abcdef%0A",
        "",
    ],
)
def test_jellyfin_cover_rejects_a_malformed_item_id(
    client, gui_server, db_path, monkeypatch, item_id
):
    store_settings(
        db_path, jellyfin_url="http://jellyfin.test", jellyfin_api_key="cover-key"
    )
    session = recording_preview_session(monkeypatch, PreviewResponse())

    response = client.get(f"{gui_server.url}/api/preview/jellyfin/{item_id}", timeout=5)

    assert response.status_code == 400
    assert response.json() == {"error": "invalid item id"}
    assert session.calls == []


def test_jellyfin_cover_cache_is_invalidated_by_a_settings_change(
    client, gui_server, db_path, monkeypatch
):
    store_settings(
        db_path, jellyfin_url="http://jellyfin.test", jellyfin_api_key="cover-key"
    )
    session = recording_preview_session(
        monkeypatch, PreviewResponse(body=b"one"), PreviewResponse(body=b"two")
    )
    url = f"{gui_server.url}/api/preview/jellyfin/{JELLYFIN_ITEM}"

    assert client.get(url, timeout=5).content == b"one"
    assert client.get(url, timeout=5).content == b"one"
    assert len(session.calls) == 1

    # any save bumps the revision, which is part of the key
    store_settings(db_path, check_workers=3)

    assert client.get(url, timeout=5).content == b"two"
    assert len(session.calls) == 2


def test_a_run_drops_the_cached_jellyfin_covers(run_env, monkeypatch):
    """A cover is keyed by ``(item_id, revision)``, and a run bumps no revision.

    Without this, a poster the run just uploaded would be served from the cache
    until its ten-minute TTL expired - the console's cover would stay stale for
    up to ten minutes after every run.
    """
    gui.PREVIEW_CACHE.put(("jellyfin", "m1", 0), "image/webp", b"stale-cover")
    gui.PREVIEW_CACHE.put(("poster", "tt1", "hash"), "image/webp", b"poster")
    run_env(
        items=[jellyfin_item()],
        fresh_tags={"m1": "t1"},
        posters=lambda imdb_id, etag: ("changed", b"jpg", '"e1"'),
    )

    assert main.run_once(False) == 0

    assert main.last_result["updated"] == 1
    assert gui.PREVIEW_CACHE.get(("jellyfin", "m1", 0)) is None
    # btttr previews are keyed by the options alone: a run does not stale them
    assert gui.PREVIEW_CACHE.get(("poster", "tt1", "hash")) == (
        "image/webp",
        b"poster",
    )


def test_a_run_that_uploads_nothing_keeps_the_cached_jellyfin_covers(run_env):
    """Nothing was uploaded, so no cached cover can have become stale."""
    gui.PREVIEW_CACHE.put(("jellyfin", "m1", 0), "image/webp", b"cached-cover")
    run_env(items=[], fresh_tags={})

    assert main.run_once(False) == 0

    assert main.last_result["updated"] == 0
    assert gui.PREVIEW_CACHE.get(("jellyfin", "m1", 0)) == (
        "image/webp",
        b"cached-cover",
    )


def test_an_unknown_preview_kind_is_404(client, gui_server):
    response = client.get(f"{gui_server.url}/api/preview/trailer/tt1", timeout=5)

    assert response.status_code == 404
    assert response.json() == {"error": "not found"}


def test_preview_routes_are_read_only(client, gui_server):
    response = client.post(
        f"{gui_server.url}/api/preview/poster/tt1", data=b"{}", timeout=5
    )

    assert response.status_code == 405
    assert response.headers["Allow"] == "GET"


class BlockingPreviewSession:
    """An upstream that holds every request until the test releases it.

    ``in_flight`` is how many ``get`` calls are inside the session right now -
    one open connection each, from urllib3's point of view - and ``max_in_flight``
    its high-water mark, so a test can prove the route never fans out past its
    bound even when the browser asks for more at once.
    """

    def __init__(self, until_in_flight):
        self._lock = threading.Lock()
        self._release = threading.Event()
        self._until = until_in_flight
        self.reached = threading.Event()
        self.calls = 0
        self.in_flight = 0
        self.max_in_flight = 0

    def get(self, url, **kwargs):
        with self._lock:
            self.calls += 1
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            if self.in_flight >= self._until:
                self.reached.set()
        try:
            # A hung upstream from the route's point of view: nothing comes back
            # until the test has looked at the counter.
            self._release.wait(10)
        finally:
            with self._lock:
                self.in_flight -= 1
        return PreviewResponse()

    def release(self):
        self._release.set()


def preview_burst(url, imdb_ids):
    """GET one poster preview per id, each on its own thread and connection.

    ``requests.Session`` is not thread-safe, so every thread gets the same kind
    of fresh client the ``client`` fixture gives a single-threaded test.
    """
    responses = {}
    lock = threading.Lock()

    def fetch(imdb_id):
        session = new_client()
        try:
            response = session.get(f"{url}/api/preview/poster/{imdb_id}", timeout=15)
        finally:
            session.close()
        with lock:
            responses[imdb_id] = response

    threads = [
        threading.Thread(target=fetch, args=(imdb_id,), daemon=True)
        for imdb_id in imdb_ids
    ]
    for thread in threads:
        thread.start()
    return threads, responses


def test_the_preview_and_probe_sessions_carry_a_pool_for_a_burst():
    """The Library tab asks for every cover on the page at once; the default is 10.

    Past the pool size urllib3 discards the socket it just used instead of
    keeping it, and logs "Connection pool is full, discarding connection" on
    every extra request. The adapter is on both schemes, because a Jellyfin base
    URL may be either.
    """
    for name in ("PREVIEW_SESSION", "PROBE_SESSION"):
        session = getattr(gui, name)
        for url in ("http://jellyfin.test/", "https://btttr.cc/"):
            adapter = session.get_adapter(url)
            assert isinstance(adapter, requests.adapters.HTTPAdapter), (name, url)
            assert adapter._pool_maxsize == 32, (name, url)


def test_preview_fans_out_to_at_most_eight_upstreams(client, gui_server, monkeypatch):
    """Twelve covers at once: eight upstream, the other four wait for a slot."""
    session = BlockingPreviewSession(until_in_flight=gui._PREVIEW_CONCURRENCY)
    monkeypatch.setattr(gui, "PREVIEW_SESSION", session)
    imdb_ids = [f"tt{index}" for index in range(1, 13)]

    threads, responses = preview_burst(gui_server.url, imdb_ids)

    try:
        assert session.reached.wait(10), "the burst never reached the bound"
        # still blocked, so the four extra requests are waiting on a slot rather
        # than opening a ninth and a tenth connection to the upstream
        assert session.in_flight == gui._PREVIEW_CONCURRENCY
        assert session.max_in_flight == gui._PREVIEW_CONCURRENCY
    finally:
        session.release()
    for thread in threads:
        thread.join(timeout=15)

    assert [response.status_code for response in responses.values()] == [200] * 12
    assert session.calls == 12
    assert session.max_in_flight == gui._PREVIEW_CONCURRENCY


def test_preview_answers_503_when_every_slot_is_taken(client, gui_server, monkeypatch):
    """A saturated upstream is refused at once, not queued behind itself."""
    session = recording_preview_session(monkeypatch, PreviewResponse())
    held = [
        gui._PREVIEW_SLOTS.acquire(blocking=False)
        for _ in range(gui._PREVIEW_CONCURRENCY)
    ]
    assert all(held)
    try:
        started = time.monotonic()
        response = client.get(f"{gui_server.url}/api/preview/poster/tt1", timeout=10)
        waited = time.monotonic() - started
    finally:
        for _ in held:
            gui._PREVIEW_SLOTS.release()

    assert response.status_code == 503
    assert response.json() == {"error": "poster service is busy"}
    # the slot timeout, not the upstream one: it never went near the upstream
    assert gui._PREVIEW_SLOT_TIMEOUT <= waited < gui._PREVIEW_TIMEOUT
    assert session.calls == []


# --- carry-in from the Task 6 review ---------------------------------------


def test_request_scheme_ignores_a_malformed_public_url(monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_API_URL", "https://[::1")

    assert gui._request_scheme("https") == "https"
    assert gui._request_scheme(None) == "http"


@pytest.mark.parametrize("public_url", ["https://[::1", "not a url", "https://"])
def test_info_answers_200_despite_an_unusable_public_api_url(
    client, gui_server, monkeypatch, public_url
):
    monkeypatch.setattr(config, "PUBLIC_API_URL", public_url)
    monkeypatch.setattr(config, "API_PORT", "9123")

    response = client.get(f"{gui_server.url}/api/info", timeout=5)

    assert response.status_code == 200
    body = response.json()
    assert body["public_api_url"] == "http://127.0.0.1:9123"
    assert public_url not in response.text


@pytest.mark.parametrize("method", [b"GET", b"POST", b"PUT", b"DELETE"])
def test_a_target_urlsplit_cannot_parse_is_answered_not_dropped(gui_server, method):
    """An absolute-form target with a broken bracket must still get an answer.

    ``urlsplit("http://[abc/x")`` raises ``ValueError``, and
    ``BaseHTTPRequestHandler`` hands an absolute-form request target to ``do_*``
    unchanged (only a leading ``//`` is collapsed, which ``http.server`` does
    before the handler runs). The request line is attacker-controlled, so the
    handler must answer - the SPA fallback for a read, 405 for a verb it does not
    serve - rather than raise out of ``do_*`` and drop the connection without a
    response line. Written to a raw socket so no client normalises the target.
    """
    port = int(gui_server.url.rsplit(":", 1)[1])
    request = (
        method
        + b" http://[abc/x HTTP/1.1\r\nHost: 127.0.0.1:"
        + str(port).encode()
        + b"\r\nConnection: close\r\n\r\n"
    )

    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(request)
        data = b""
        while chunk := sock.recv(4096):
            data += chunk

    assert data.startswith(b"HTTP/1.")
    assert data.split(b" ", 2)[1] in (b"200", b"404", b"405", b"503")
    assert b"BetterPostersGUI/1.0" in data


# --- backups ---------------------------------------------------------------

BACKUP_NAME_PATTERN = r"^betterposters-\d{8}-\d{6}\.db$"


def raw_get(gui_server, target: bytes) -> bytes:
    """One raw ``GET`` so no client normalises the target before the server."""
    port = int(gui_server.url.rsplit(":", 1)[1])
    request = (
        b"GET "
        + target
        + b" HTTP/1.1\r\nHost: 127.0.0.1:"
        + str(port).encode()
        + b"\r\nConnection: close\r\n\r\n"
    )
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(request)
        data = b""
        while chunk := sock.recv(4096):
            data += chunk
    return data


def test_backup_create_list_and_download(client, gui_server, db_path, tmp_path):
    seed(db_path, "Alien", "Zulu")

    created = client.post(f"{gui_server.url}/api/backup", headers=HDR, timeout=5)

    assert created.status_code == 201
    entry = created.json()
    assert re.fullmatch(BACKUP_NAME_PATTERN, entry["name"])
    assert set(entry) == {"name", "size", "created_at"}

    listing = client.get(f"{gui_server.url}/api/backups", timeout=5)
    assert listing.status_code == 200
    assert listing.json() == [entry]

    download = client.get(f"{gui_server.url}/api/backups/{entry['name']}", timeout=5)
    assert download.status_code == 200
    assert download.headers["Content-Type"] == "application/octet-stream"
    assert (
        download.headers["Content-Disposition"]
        == f'attachment; filename="{entry["name"]}"'
    )
    assert download.headers["Cache-Control"] == "no-store"
    assert download.headers["X-Content-Type-Options"] == "nosniff"
    assert len(download.content) == entry["size"]

    copy_path = tmp_path / "downloaded.db"
    copy_path.write_bytes(download.content)
    copy = sqlite3.connect(copy_path)
    try:
        assert copy.execute("SELECT COUNT(*) FROM posters").fetchone()[0] == 2
    finally:
        copy.close()


def test_backup_create_requires_the_custom_header(client, gui_server, db_path):
    seed(db_path, "Alien")

    response = client.post(f"{gui_server.url}/api/backup", timeout=5)

    assert response.status_code == 400
    assert response.json() == {"error": "missing X-Requested-With header"}
    assert backup.list_backups() == []


def test_backup_create_maps_a_full_disk_to_507(
    client, gui_server, db_path, monkeypatch
):
    seed(db_path, "Alien")

    def full_disk(source, target):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(backup, "_copy", full_disk)

    response = client.post(f"{gui_server.url}/api/backup", headers=HDR, timeout=5)

    assert response.status_code == 507
    assert response.json() == {"error": "not enough disk space for a backup"}
    # The reserved, never-written file is removed: no half a snapshot is left
    # behind for the list (and a later download) to find.
    assert list(backup.backup_dir().iterdir()) == []


def test_backup_create_without_a_database_is_503(
    client, gui_server, tmp_path, monkeypatch
):
    missing = tmp_path / "missing.db"
    monkeypatch.setattr(config, "DB_PATH", str(missing))

    response = client.post(f"{gui_server.url}/api/backup", headers=HDR, timeout=5)

    assert response.status_code == 503
    assert response.json() == {"error": "database unavailable"}
    assert missing.exists() is False


def test_backup_list_creates_the_missing_directory(client, gui_server, db_path):
    directory = Path(db_path).parent / "backups"
    assert directory.exists() is False

    response = client.get(f"{gui_server.url}/api/backups", timeout=5)

    assert response.status_code == 200
    assert response.json() == []
    assert directory.is_dir()


def test_backup_download_of_an_unknown_snapshot_is_404(client, gui_server):
    response = client.get(
        f"{gui_server.url}/api/backups/betterposters-20260101-000000.db", timeout=5
    )

    assert response.status_code == 404
    assert response.json() == {"error": "backup not found"}


def test_backup_download_rejects_a_name_that_is_not_a_snapshot(client, gui_server):
    response = client.get(f"{gui_server.url}/api/backups/notes.txt", timeout=5)

    assert response.status_code == 400
    assert response.json() == {"error": "invalid backup name"}


@pytest.mark.parametrize(
    "target",
    [
        pytest.param(
            b"/api/backups/..%2fbetterposters-20260101-000000.db", id="encoded-slash"
        ),
        pytest.param(
            b"/api/backups/%2e%2e%2fbetterposters-20260101-000000.db",
            id="encoded-dots",
        ),
        pytest.param(b"/api/backups/%2Fetc%2Fpasswd", id="encoded-absolute"),
        pytest.param(
            b"/api/backups/../betterposters-20260101-000000.db", id="raw-dotdot"
        ),
    ],
)
def test_backup_download_rejects_percent_encoded_traversal(gui_server, target):
    data = raw_get(gui_server, target)

    assert data.startswith(b"HTTP/1.")
    assert data.split(b" ", 2)[1] in (b"400", b"404")
    assert b"root:" not in data


def test_backup_download_refuses_a_symlink_out_of_the_directory(
    client, gui_server, tmp_path
):
    outside = tmp_path / "outside.db"
    outside.write_bytes(b"NOT A SNAPSHOT")
    link = backup.backup_dir() / "betterposters-20260101-000000.db"
    link.symlink_to(outside)

    response = client.get(f"{gui_server.url}/api/backups/{link.name}", timeout=5)

    assert response.status_code == 400
    assert b"NOT A SNAPSHOT" not in response.content


def test_backup_list_reports_an_unusable_directory_as_503(
    client, gui_server, monkeypatch
):
    def unreadable(db_path=None):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(backup, "list_backups", unreadable)

    response = client.get(f"{gui_server.url}/api/backups", timeout=5)

    assert response.status_code == 503
    assert response.json() == {"error": "backup directory unavailable"}


def test_backup_collision_that_survives_the_wait_is_409(
    client, gui_server, db_path, monkeypatch
):
    seed(db_path, "Alien")
    directory = backup.backup_dir()
    (directory / "betterposters-20260101-000000.db").write_bytes(b"occupied")
    moment = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(backup, "_utcnow", lambda: moment)
    monkeypatch.setattr(backup, "time", types.SimpleNamespace(sleep=lambda _s: None))

    response = client.post(f"{gui_server.url}/api/backup", headers=HDR, timeout=5)

    assert response.status_code == 409
    assert response.json() == {"error": "a backup from this second already exists"}
    assert [path.name for path in directory.iterdir()] == [
        "betterposters-20260101-000000.db"
    ]


def test_backup_routes_follow_the_injected_database_path(
    client, gui_server, db_path, tmp_path
):
    seed(db_path, "Config database")
    other = tmp_path / "elsewhere" / "other.db"
    other.parent.mkdir()
    conn = sqlite3.connect(other)
    try:
        conn.execute("CREATE TABLE posters (item_id TEXT PRIMARY KEY, name TEXT)")
        conn.executemany(
            "INSERT INTO posters (item_id, name) VALUES (?, ?)",
            [("a", "A"), ("b", "B"), ("c", "C")],
        )
        conn.commit()
    finally:
        conn.close()
    gui_server.deps.db_path = str(other)

    created = client.post(f"{gui_server.url}/api/backup", headers=HDR, timeout=5)

    assert created.status_code == 201
    entry = created.json()
    assert backup.path_for(entry["name"], str(other)).parent == (
        other.parent / "backups"
    )
    listed = client.get(f"{gui_server.url}/api/backups", timeout=5).json()
    assert [row["name"] for row in listed] == [entry["name"]]

    download = client.get(f"{gui_server.url}/api/backups/{entry['name']}", timeout=5)
    copy_path = tmp_path / "other-copy.db"
    copy_path.write_bytes(download.content)
    copy = sqlite3.connect(copy_path)
    try:
        assert copy.execute("SELECT COUNT(*) FROM posters").fetchone()[0] == 3
    finally:
        copy.close()


def test_a_snapshot_that_vanishes_before_the_response_is_still_201(
    client, gui_server, db_path, monkeypatch
):
    seed(db_path, "Alien")
    real_create = backup.create

    def create_then_lose(db_path=None):
        name = real_create(db_path)
        backup.path_for(name, db_path).unlink()
        return name

    monkeypatch.setattr(backup, "create", create_then_lose)

    response = client.post(f"{gui_server.url}/api/backup", headers=HDR, timeout=5)

    assert response.status_code == 201
    body = response.json()
    assert set(body) == {"name", "size", "created_at"}
    assert body["size"] == 0
    assert body["created_at"].endswith("+00:00")


def test_downloading_a_snapshot_logs_its_name(client, gui_server, db_path, caplog):
    seed(db_path, "Alien")
    created = client.post(f"{gui_server.url}/api/backup", headers=HDR, timeout=5)
    name = created.json()["name"]

    with caplog.at_level(logging.INFO, logger="app.gui"):
        response = client.get(f"{gui_server.url}/api/backups/{name}", timeout=5)

    assert response.status_code == 200
    assert any(
        record.levelno == logging.INFO and name in record.getMessage()
        for record in caplog.records
    )
    assert SECRET_KEY not in caplog.text


# --- security review F-03: socket timeout and a bounded connection count ---


def test_gui_handler_sets_a_socket_timeout():
    assert gui.GuiHandler.timeout == 10


def test_gui_server_refuses_connections_beyond_the_cap(monkeypatch):
    httpd = gui.BoundedThreadingHTTPServer(
        ("127.0.0.1", 0), gui.GuiHandler, max_connections=2
    )
    started = []
    monkeypatch.setattr(
        http.server.ThreadingHTTPServer,
        "process_request",
        lambda self, request, address: started.append(request),
    )
    try:
        first, second = StubSocket(), StubSocket()
        httpd.process_request(first, ("127.0.0.1", 1))
        httpd.process_request(second, ("127.0.0.1", 2))

        refused = StubSocket()
        httpd.process_request(refused, ("127.0.0.1", 3))

        assert started == [first, second]
        assert refused.sent.startswith(b"HTTP/1.0 503")
        assert refused.closed is True

        httpd.shutdown_request(first)
        third = StubSocket()
        httpd.process_request(third, ("127.0.0.1", 4))
        assert started == [first, second, third]
    finally:
        httpd.server_close()


# --- security review F-06: the console cannot be framed and is not sniffed ---

_FRAMING_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
}


@pytest.mark.parametrize(
    "path",
    [
        pytest.param("/", id="spa-index"),
        pytest.param("/api/status", id="json"),
        pytest.param("/api/preview/unknown/x", id="preview-404"),
    ],
)
def test_every_response_carries_the_browser_defence_headers(
    client, gui_server, tmp_path, path
):
    (tmp_path / "index.html").write_text("<div id=root>")
    gui_server.deps.dist_dir = str(tmp_path)

    response = client.get(f"{gui_server.url}{path}", timeout=5)

    for name, value in _FRAMING_HEADERS.items():
        assert response.headers[name] == value, name
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
    assert response.headers["Referrer-Policy"] == "no-referrer"

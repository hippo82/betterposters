"""Tests for app.api over real HTTP sockets on the loopback interface.

Level: integration. The unit of interest is the full handler stack - socket,
HTTP parsing, auth, rate limiting, the refresh lock and the metrics encoding -
so the server runs for real and requests is the client. Only app.api's
collaborators (run_once, the result snapshot) are replaced, and db logging is
recorded by the autouse ``api_state`` fixture instead of written to disk.
"""

import contextlib
import http.server
import io
import threading
import time
from collections import deque

import pytest
import requests

from app import api, config, logbuf, tokens

from tests.support import StubSocket, fetch_all

TOKEN = "secret"  # api_state pins config.API_TOKEN to this value
AUTH = {"X-API-Token": TOKEN}


class FakeDeps:
    """Stand-in for api.ApiDeps: records the run and can hold it open."""

    def __init__(self, verify_token=None):
        self.last_result = {
            "updated": 3,
            "updated_movies": 1,
            "updated_series": 2,
        }
        # Mirrors api.ApiDeps: the routes read the snapshot, not the live dict.
        self.result_snapshot = lambda: dict(self.last_result)
        self.start_time = time.monotonic()
        self.sync_lock = threading.Lock()
        # None is the pre-store deployment: the env token is the only authority.
        self.verify_token = verify_token
        self.calls = []
        self.called = threading.Event()
        # When set to an Event, run_once blocks inside the run until the test
        # releases it - the deterministic replacement for "a run takes 0.2 s".
        self.gate = None

    def run_once(self, force, reason):
        self.calls.append((force, reason))
        self.called.set()
        if self.gate is not None:
            self.gate.wait(timeout=5)
        return 0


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


@contextlib.contextmanager
def _serving(deps):
    """The real handler on 127.0.0.1:<ephemeral port>, with its dependencies."""
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), api.ApiHandler)
    httpd.deps = deps
    # a short poll interval keeps the shutdown() in teardown below 10 ms
    # instead of serve_forever's default 500 ms per test
    thread = threading.Thread(
        target=httpd.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}", deps
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.fixture
def server(db_path):
    """Run the real handler on 127.0.0.1:<ephemeral port> over a tmp database."""
    assert config.DB_PATH == db_path
    with _serving(FakeDeps()) as pair:
        yield pair


@pytest.fixture
def store_server(db_path, token_store):
    """The API wired the way main.py wires it: the token store is the authority."""
    assert config.DB_PATH == db_path
    with _serving(FakeDeps(verify_token=tokens.verify)) as pair:
        yield pair


def test_health_from_loopback(client, server, api_log_calls, api_logged):
    base_url, _ = server

    response = client.get(f"{base_url}/health", timeout=5)

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert isinstance(payload["uptime_seconds"], int)
    # healthcheck polling must never reach the api_stats table. The bounded
    # wait makes the absence check fail if the handler logs after responding.
    assert api_logged.wait(0.2) is False, f"health request was logged: {api_log_calls}"
    assert api_log_calls == []


def test_access_lines_stay_out_of_the_gui_log(client, server):
    """Access lines must reach the container log, not the GUI's ring.

    ``logbuf.install`` tees ``sys.stderr`` and files every line from it as
    ERROR, so a handler that writes its access log through the module-level
    ``sys.stderr`` turns each ``/status`` poll into a false ``ERROR`` entry.
    """
    base_url, _ = server
    buffer = logbuf.LogBuffer()
    handle = logbuf.install(buffer)
    try:
        response = client.get(f"{base_url}/status", headers=AUTH, timeout=5)
    finally:
        handle.remove()

    assert response.status_code == 200
    assert response.json()["updated"] == 3
    entries = buffer.since(after_id=0, limit=buffer.maxlen).entries
    assert [
        entry
        for entry in entries
        if entry["level"] == "ERROR" and "api " in entry["message"]
    ] == []


def test_health_rejected_for_non_loopback():
    # A non-loopback peer cannot be produced without binding a second
    # interface, so the predicate is exercised directly with a synthetic
    # client_address; the loopback side is covered by the socket test above.
    handler = object.__new__(api.ApiHandler)
    handler.client_address = ("10.0.0.5", 1)

    assert handler._is_loopback() is False


def test_non_loopback_health_returns_403(client, server, monkeypatch):
    base_url, _ = server
    # Force the handler's view of the peer without leaving the loopback
    # interface, so the rejection response itself is exercised.
    monkeypatch.setattr(api.ApiHandler, "_is_loopback", lambda self: False)

    response = client.get(f"{base_url}/health", timeout=5)

    assert response.status_code == 403
    assert response.json() == {"error": "healthcheck is loopback only"}


def test_status_requires_token(client, server):
    base_url, _ = server

    response = client.get(f"{base_url}/status", timeout=5)

    assert response.status_code == 401


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"headers": {"X-API-Token": TOKEN}}, id="x-api-token-header"),
        pytest.param({"headers": {"Authorization": f"Bearer {TOKEN}"}}, id="bearer"),
        pytest.param({"params": {"token": TOKEN}}, id="query-parameter"),
    ],
)
def test_status_accepts_three_token_channels(client, server, kwargs):
    base_url, _ = server

    response = client.get(f"{base_url}/status", timeout=5, **kwargs)

    assert response.status_code == 200
    assert "updated" in response.json()


def test_status_rejects_wrong_token_then_locks_out(client, server, live_settings):
    base_url, _ = server
    live_settings(auth_fail_limit=3)

    responses = [
        client.get(f"{base_url}/status", headers={"X-API-Token": "wrong"}, timeout=5)
        for _ in range(3)
    ]

    assert [r.status_code for r in responses] == [401, 401, 403]
    assert responses[2].headers["Retry-After"] == "600"


def test_correct_token_clears_failed_attempts(client, server, live_settings):
    base_url, _ = server
    live_settings(auth_fail_limit=3)
    wrong = {"X-API-Token": "wrong"}
    right = {"X-API-Token": TOKEN}

    responses = [
        client.get(f"{base_url}/status", headers=wrong, timeout=5),
        client.get(f"{base_url}/status", headers=wrong, timeout=5),
        client.get(f"{base_url}/status", headers=right, timeout=5),
        client.get(f"{base_url}/status", headers=wrong, timeout=5),
        client.get(f"{base_url}/status", headers=wrong, timeout=5),
    ]

    # without the clear, the fifth attempt would already be locked out (403)
    assert [r.status_code for r in responses] == [401, 401, 200, 401, 401]


def _issue(conn, name="gui"):
    """Create a live store token; the plaintext is never printed by a test."""
    return tokens.create(conn, name)


def _last_used(token_id):
    rows = fetch_all(
        config.DB_PATH,
        "SELECT last_used_at FROM api_tokens WHERE id = ?",
        (token_id,),
    )
    assert len(rows) == 1, f"token {token_id!r} is missing from the store"
    return rows[0][0]


@pytest.mark.parametrize(
    "channel",
    [
        pytest.param("x-api-token", id="x-api-token-header"),
        pytest.param("bearer", id="bearer"),
        pytest.param("query", id="query-parameter"),
    ],
)
def test_status_accepts_a_store_token_via_all_three_channels(
    client, store_server, token_store, channel
):
    base_url, _ = store_server
    _, plaintext = _issue(token_store)
    kwargs = {
        "x-api-token": {"headers": {"X-API-Token": plaintext}},
        "bearer": {"headers": {"Authorization": f"Bearer {plaintext}"}},
        "query": {"params": {"token": plaintext}},
    }[channel]

    response = client.get(f"{base_url}/status", timeout=5, **kwargs)

    assert response.status_code == 200
    assert "updated" in response.json()


def test_status_rejects_a_revoked_store_token(client, store_server, token_store):
    base_url, _ = store_server
    row, plaintext = _issue(token_store)
    assert tokens.revoke(row["id"], token_store) is True

    response = client.get(
        f"{base_url}/status", headers={"X-API-Token": plaintext}, timeout=5
    )

    assert response.status_code == 401
    assert response.json() == {"error": "unauthorized"}


def test_status_keeps_the_legacy_env_token_when_the_store_is_empty(
    client, store_server, token_store, monkeypatch
):
    """The fallback that keeps an existing deployment working after the upgrade."""
    base_url, _ = store_server
    monkeypatch.setattr(config, "API_TOKEN", TOKEN)
    assert tokens.has_any(token_store) is False

    response = client.get(f"{base_url}/status", headers=AUTH, timeout=5)

    assert response.status_code == 200
    assert "updated" in response.json()


def test_status_rejects_the_legacy_env_token_once_the_store_has_a_token(
    client, store_server, token_store, monkeypatch
):
    base_url, _ = store_server
    monkeypatch.setattr(config, "API_TOKEN", TOKEN)
    _, plaintext = _issue(token_store)

    legacy = client.get(f"{base_url}/status", headers=AUTH, timeout=5)
    store_token = client.get(
        f"{base_url}/status", headers={"X-API-Token": plaintext}, timeout=5
    )

    assert legacy.status_code == 401
    assert store_token.status_code == 200


def test_status_rejects_a_token_that_only_shares_the_prefix(
    client, store_server, token_store
):
    base_url, _ = store_server
    row, plaintext = _issue(token_store)
    forged = row["prefix"] + "X" * (len(plaintext) - len(row["prefix"]))
    assert forged != plaintext

    response = client.get(
        f"{base_url}/status", headers={"X-API-Token": forged}, timeout=5
    )

    assert response.status_code == 401


def test_status_answers_401_not_503_when_only_the_store_is_wired(
    client, store_server, token_store, monkeypatch
):
    """An empty store is still a configured source; only the pre-store case is 503.

    The legacy 503 means "no token was configured anywhere". With the store the
    answer to that is to issue a token, so the API reports the authentication
    failure itself rather than claiming the API is disabled.
    """
    base_url, _ = store_server
    monkeypatch.setattr(config, "API_TOKEN", "")

    response = client.get(f"{base_url}/status", timeout=5)

    assert response.status_code == 401


def test_refresh_accepts_a_store_token(client, store_server, token_store):
    """The gate is shared: the store token also authorises the mutation route."""
    base_url, deps = store_server
    _, plaintext = _issue(token_store)

    response = client.post(
        f"{base_url}/refresh", headers={"X-API-Token": plaintext}, timeout=5
    )

    assert response.status_code == 202
    assert deps.called.wait(2) is True


def test_status_writes_last_used_at_once_for_repeated_requests(
    client, store_server, token_store
):
    """An authenticated poll must not cost a database write every time.

    The column is overwritten with a sentinel between the two requests, so the
    second request *not* writing is observable regardless of clock resolution.
    """
    base_url, _ = store_server
    row, plaintext = _issue(token_store)
    auth = {"X-API-Token": plaintext}
    sentinel = "2000-01-01T00:00:00+00:00"

    first = client.get(f"{base_url}/status", headers=auth, timeout=5)
    assert first.status_code == 200
    assert _last_used(row["id"]) is not None

    token_store.execute(
        "UPDATE api_tokens SET last_used_at = ? WHERE id = ?",
        (sentinel, row["id"]),
    )
    token_store.commit()

    second = client.get(f"{base_url}/status", headers=auth, timeout=5)

    assert second.status_code == 200
    assert _last_used(row["id"]) == sentinel


def test_refresh_starts_run_once(client, server):
    base_url, deps = server

    response = client.post(f"{base_url}/refresh", headers=AUTH, timeout=5)

    assert response.status_code == 202
    assert response.json() == {"status": "refresh started"}
    assert deps.called.wait(2) is True
    assert deps.calls == [(False, "api")]


def test_refresh_returns_202_when_run_in_progress(client, server):
    base_url, deps = server
    deps.sync_lock.acquire()
    try:
        response = client.post(f"{base_url}/refresh", headers=AUTH, timeout=5)
    finally:
        deps.sync_lock.release()

    assert response.status_code == 202
    assert response.json() == {"status": "already running"}
    assert deps.calls == []


def test_one_run_for_two_concurrent_refreshes(server):
    base_url, deps = server
    deps.gate = threading.Event()
    results = {}

    def post(name):
        session = new_client()
        try:
            results[name] = session.post(f"{base_url}/refresh", headers=AUTH, timeout=5)
        finally:
            session.close()

    first = threading.Thread(target=post, args=("first",))
    first.start()
    # the first request must be holding the lock before the second arrives
    assert deps.called.wait(2) is True
    second = threading.Thread(target=post, args=("second",))
    second.start()
    first.join(timeout=5)
    second.join(timeout=5)
    try:
        assert first.is_alive() is False
        assert second.is_alive() is False
        assert results["first"].status_code == 202
        assert results["first"].json() == {"status": "refresh started"}
        assert results["second"].status_code == 202
        assert results["second"].json() == {"status": "already running"}
        assert deps.calls == [(False, "api")]
    finally:
        deps.gate.set()


def test_refresh_per_client_rate_limit(client, server, live_settings):
    base_url, _ = server
    live_settings(api_rate_limit=1)

    first = client.post(f"{base_url}/refresh", headers=AUTH, timeout=5)
    second = client.post(f"{base_url}/refresh", headers=AUTH, timeout=5)

    assert first.status_code == 202
    assert second.status_code == 429
    assert second.json() == {"error": "rate limit exceeded"}


def test_refresh_global_rate_limit(client, server, live_settings):
    base_url, _ = server
    live_settings(api_global_refresh_limit=1, api_rate_limit=10)

    first = client.post(
        f"{base_url}/refresh",
        headers={**AUTH, "X-Forwarded-For": "203.0.113.10"},
        timeout=5,
    )
    second = client.post(
        f"{base_url}/refresh",
        headers={**AUTH, "X-Forwarded-For": "203.0.113.11"},
        timeout=5,
    )

    assert first.status_code == 202
    assert second.status_code == 429
    assert second.json() == {"error": "global rate limit exceeded"}


def test_status_rate_limit(client, server, live_settings):
    base_url, _ = server
    live_settings(api_status_rate_limit=1)

    first = client.get(f"{base_url}/status", headers=AUTH, timeout=5)
    second = client.get(f"{base_url}/status", headers=AUTH, timeout=5)

    assert first.status_code == 200
    assert second.status_code == 429


def test_unsupported_method_returns_405(client, server):
    base_url, _ = server

    response = client.put(f"{base_url}/status", timeout=5)

    assert response.status_code == 405
    assert response.headers["Allow"] == "GET, POST"


def test_unknown_path_returns_404(client, server):
    base_url, _ = server

    response = client.get(f"{base_url}/nope", timeout=5)

    assert response.status_code == 404
    assert response.json() == {"error": "not found"}


@pytest.mark.parametrize(
    "method,path,headers,expected",
    [
        pytest.param(
            "GET",
            "/status",
            AUTH,
            {"endpoint": "/status", "method": "GET", "status": 200},
            id="status-200",
        ),
        pytest.param(
            "POST",
            "/refresh",
            AUTH,
            {"endpoint": "/refresh", "method": "POST", "status": 202},
            id="refresh-202",
        ),
    ],
)
def test_api_logging_records_exact_request(
    client, server, api_log_calls, api_logged, method, path, headers, expected
):
    base_url, _ = server

    response = client.request(method, f"{base_url}{path}", headers=headers, timeout=5)

    assert response.status_code == expected["status"]
    # wait for the post-response _log_stats call, then assert its exact shape
    assert api_logged.wait(2) is True, "request was not recorded"
    assert api_log_calls == [expected]


def test_unknown_path_is_not_recorded(client, server, api_log_calls, api_logged):
    """A scan must not persist an attacker-chosen endpoint (F-02)."""
    base_url, _ = server

    response = client.get(f"{base_url}/nope-deadbeef", timeout=5)

    assert response.status_code == 404
    # bounded absence check: the handler logs after responding
    assert api_logged.wait(0.2) is False, f"unknown path was logged: {api_log_calls}"
    assert api_log_calls == []


def test_stats_endpoint_carries_no_query_string(
    client, server, api_log_calls, api_logged
):
    base_url, _ = server

    response = client.get(f"{base_url}/status", params={"token": TOKEN}, timeout=5)

    assert response.status_code == 200
    assert api_logged.wait(2) is True
    assert api_log_calls == [{"endpoint": "/status", "method": "GET", "status": 200}]


def test_status_answers_from_the_snapshot_while_the_live_dict_is_unsafe(client, server):
    """A run thread rewriting last_result cannot corrupt a status response."""
    base_url, deps = server
    deps.result_snapshot = lambda: {"updated": 42, "errors": 0}
    # An unserialisable value stands in for a dict being mutated mid-iteration:
    # serialising last_result would answer 500 instead of 200.
    deps.last_result.clear()
    deps.last_result["boom"] = object()

    status = client.get(f"{base_url}/status", headers=AUTH, timeout=5)
    metrics = client.get(f"{base_url}/metrics", headers=AUTH, timeout=5)

    assert status.status_code == 200
    assert status.json() == {"updated": 42, "errors": 0}
    assert metrics.status_code == 200
    assert "betterposters_updated 42\n" in metrics.text


def test_api_deps_defaults_to_a_snapshot_and_keeps_last_result():
    live = {"updated": 1}

    deps = api.ApiDeps(
        run_once=lambda force, reason: 0,
        sync_lock=threading.Lock(),
        last_result=live,
        start_time=time.monotonic(),
    )

    assert deps.last_result is live
    snapshot = deps.result_snapshot()
    assert snapshot == live
    snapshot["updated"] = 2
    assert live["updated"] == 1
    # No verifier injected: the env token stays the authority (old deployment).
    assert deps.verify_token is None


def test_metrics_content_type_and_labels(client, server):
    base_url, _ = server

    response = client.get(f"{base_url}/metrics", headers=AUTH, timeout=5)

    assert response.status_code == 200
    assert (
        response.headers["Content-Type"] == "text/plain; version=0.0.4; charset=utf-8"
    )
    body = response.text
    assert "betterposters_updated 3\n" in body
    assert 'betterposters_updated{type="movie"} 1\n' in body
    assert 'betterposters_updated{type="series"} 2\n' in body
    assert "# TYPE betterposters_errors gauge" in body


def test_metrics_text_formats_missing_values_as_zero():
    text = api._metrics_text({}, 0.0)

    assert "betterposters_updated 0\n" in text
    assert "last_run_timestamp_seconds 0\n" in text


@pytest.mark.parametrize(
    ("error_reason", "expected"),
    [
        (None, 1),
        ("Jellyfin library unreachable", 0),
    ],
    ids=["healthy", "could-not-start"],
)
def test_metrics_run_ok_reports_whether_the_last_run_started(error_reason, expected):
    """``errors`` stays 0 when a run cannot start, so alerting needs this gauge."""
    text = api._metrics_text({"errors": 0, "error_reason": error_reason}, 0.0)

    assert "# HELP betterposters_run_ok " in text
    assert "# TYPE betterposters_run_ok gauge\n" in text
    assert f"betterposters_run_ok {expected}\n" in text


def test_api_disabled_without_token(client, server, monkeypatch):
    base_url, _ = server
    monkeypatch.setattr(config, "API_TOKEN", "")

    response = client.get(f"{base_url}/status", timeout=5)

    assert response.status_code == 503
    assert response.json() == {"error": "API token not configured"}


# --- security review F-01: client identity comes from the peer unless trusted ---


def _bare_handler(**headers):
    """An ApiHandler with headers and a peer, without a socket underneath."""
    handler = object.__new__(api.ApiHandler)
    handler.headers = headers
    handler.client_address = ("127.0.0.1", 1234)
    return handler


def test_forwarded_header_does_not_choose_the_client_key_by_default(monkeypatch):
    monkeypatch.setattr(config, "TRUST_PROXY_HEADERS", False)
    handler = _bare_handler(**{"X-Forwarded-For": "203.0.113.7"})

    assert handler._client_key() == "127.0.0.1"


def test_forwarded_header_is_the_client_key_only_when_trusted(monkeypatch):
    monkeypatch.setattr(config, "TRUST_PROXY_HEADERS", True)

    first = _bare_handler(**{"X-Forwarded-For": "203.0.113.7, 10.0.0.1"})
    second = _bare_handler(**{"CF-Connecting-IP": "198.51.100.9"})
    empty = _bare_handler(**{"X-Forwarded-For": "  "})

    # a chain keeps its first entry; the newline-free value is otherwise verbatim
    assert first._client_key() == "203.0.113.7"
    assert second._client_key() == "198.51.100.9"
    # an unusable header falls back to the peer, never to the raw value
    assert empty._client_key() == "127.0.0.1"


def test_client_key_rejects_control_characters_and_caps_the_length(monkeypatch):
    monkeypatch.setattr(config, "TRUST_PROXY_HEADERS", True)

    controlled = _bare_handler(**{"X-Forwarded-For": "evil\x1b[2J, 10.0.0.1"})
    oversized = _bare_handler(**{"X-Forwarded-For": "a" * 200})

    assert controlled._client_key() == "127.0.0.1"
    assert oversized._client_key() == "a" * 64


def test_rotating_forwarded_headers_does_not_split_the_lockout(
    client, server, live_settings, monkeypatch
):
    """The F-01 reproduction: one forged key per request must cost one bucket."""
    base_url, _ = server
    monkeypatch.setattr(config, "TRUST_PROXY_HEADERS", False)
    live_settings(auth_fail_limit=3)

    responses = [
        client.get(
            f"{base_url}/status",
            headers={"X-API-Token": "wrong", "X-Forwarded-For": f"203.0.113.{i}"},
            timeout=5,
        )
        for i in range(1, 5)
    ]

    assert [r.status_code for r in responses] == [401, 401, 403, 403]
    assert set(api._auth_failures) == {"127.0.0.1"}


def test_auth_failures_store_evicts_idle_and_least_recent_keys(monkeypatch):
    monkeypatch.setattr(api, "_STORE_MAX_KEYS", 4)
    now = time.monotonic()

    api._auth_failures.update({f"idle{i}": deque([now - 3600]) for i in range(6)})
    api._register_auth_failure("fresh")

    # every seeded key is outside the lockout window, so all six go
    assert set(api._auth_failures) == {"fresh"}

    api._auth_failures.clear()
    api._auth_failures.update({f"live{i}": deque([now - i]) for i in range(6)})
    api._register_auth_failure("newest")

    assert len(api._auth_failures) <= 4
    assert "newest" in api._auth_failures


def test_auth_failure_deque_is_trimmed_to_the_limit(live_settings):
    """A locked-out client cannot grow its own bucket without changing an answer."""
    live_settings(auth_fail_limit=2)

    locked = [api._register_auth_failure("client") for _ in range(50)]

    assert locked[-1] is True
    assert len(api._auth_failures["client"]) == 2


# --- security review F-03: socket timeout and a bounded connection count ---


def test_api_handler_sets_a_socket_timeout():
    assert api.ApiHandler.timeout == 10


def test_bounded_server_refuses_connections_beyond_the_cap(monkeypatch):
    httpd = api.BoundedThreadingHTTPServer(
        ("127.0.0.1", 0), api.ApiHandler, max_connections=2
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


# --- security review F-05: the access log never carries the query string ---


def test_access_log_omits_the_query_string(client, server, monkeypatch):
    captured = io.StringIO()
    monkeypatch.setattr(api, "_STDERR", captured)
    base_url, _ = server

    response = client.get(f"{base_url}/status", params={"token": TOKEN}, timeout=5)

    assert response.status_code == 200
    log = captured.getvalue()
    assert TOKEN not in log
    assert "GET /status 200" in log
    assert "?" not in log


# --- security review F-10: no interpreter version in the Server header ---


def test_server_header_does_not_disclose_the_python_version(client, server):
    base_url, _ = server

    response = client.get(f"{base_url}/health", timeout=5)

    assert response.headers["Server"].startswith("BetterPosters/1.0")
    assert "Python" not in response.headers["Server"]


# --- security review F-11: the client label is clamped and printable ---


def test_client_name_is_sanitised_and_ignored_when_untrusted(monkeypatch):
    monkeypatch.setattr(config, "TRUST_PROXY_HEADERS", False)
    forged = _bare_handler(**{"X-Client": "forged-label"})
    assert forged._client_name() == "127.0.0.1"

    monkeypatch.setattr(config, "TRUST_PROXY_HEADERS", True)
    newline = _bare_handler(**{"X-Client": "two\nlines"})
    oversized = _bare_handler(**{"X-Client": "\x1b[2J" + "x" * 200})

    assert newline._client_name() == "twolines"
    assert len(oversized._client_name()) == 64
    assert "\x1b" not in oversized._client_name()


def test_refresh_log_line_stays_one_printable_line(client, server, capsys, monkeypatch):
    base_url, deps = server
    monkeypatch.setattr(config, "TRUST_PROXY_HEADERS", True)

    response = client.post(
        f"{base_url}/refresh",
        headers={**AUTH, "X-Client": "bad\x1b[2Jclient"},
        timeout=5,
    )

    assert response.status_code == 202
    lines = [
        ln for ln in capsys.readouterr().out.splitlines() if "refresh triggered" in ln
    ]
    assert len(lines) == 1
    assert "\x1b" not in lines[0]

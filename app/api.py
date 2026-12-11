"""HTTP API for BetterPosters.

Loaded lazily by main.py, only when API_PORT is set in the environment.

Endpoints:
  GET  /health          Docker healthcheck; loopback (127.0.0.1) only, no token
  GET  /status          last run summary (requires token, rate limited)
  GET  /metrics         Prometheus metrics (requires token, rate limited)
  POST /refresh         trigger an ETag-based update (requires token, rate limited)

Configuration:
  API_PORT              environment; empty string disables the API
  API_TOKEN             legacy token, used only when the store has no tokens
  TRUST_PROXY_HEADERS   "true"/"1"/"yes"/"on" makes the per-client identity come
                        from ``CF-Connecting-IP`` / ``X-Forwarded-For`` instead
                        of the socket peer (default off). Those headers are
                        client-controlled unless a reverse proxy in front
                        *replaces* them, and every per-client rate limit and the
                        auth lockout key on that identity - a client that can
                        pick its own key can pick a fresh one per request and
                        never meet either. Enable it only when the deployment
                        terminates every request in such a proxy.

The rate limits and the lockout policy are settings (the ``settings`` row),
seeded from ``API_RATE_LIMIT``, ``API_GLOBAL_REFRESH_LIMIT``,
``API_STATUS_RATE_LIMIT``, ``AUTH_FAIL_LIMIT`` and ``AUTH_LOCKOUT_MINUTES`` on
first boot. The routes read the live snapshot, so a save from the GUI applies to
the next request; ``config`` is only the seed.

Every response is written by a handler with a 10 s socket timeout, and the
server runs at most ``_MAX_CONNECTIONS`` handlers at once; a connection beyond
that is answered ``503`` and closed rather than given a thread.

Authentication is a token from the store (app/tokens.py), injected as
``ApiDeps.verify_token`` by main.py. Without that injection - or while the store
holds no token at all - the legacy ``config.API_TOKEN`` applies, which is what
keeps a deployment that predates the store working unchanged. A token can be
supplied via the X-API-Token header, Authorization: Bearer, or the ?token= query
parameter. Note: a token in the URL ends up in access logs, so prefer the header
for public deployments.
"""

import heapq
import hmac
import http.server
import json
import logging
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime
from urllib.parse import parse_qs

from . import config, db, settings
from .net import is_loopback

logger = logging.getLogger(__name__)

# The access log writes to the stderr captured at import, not to the current
# ``sys.stderr``: when the GUI is enabled, ``logbuf.install()`` replaces
# ``sys.stderr`` with a tee that files every line as ERROR, and an access line
# per ``/status`` poll would flood the GUI's log view with false errors. The
# container log still gets the line either way.
_STDERR = sys.stderr


class ApiDeps:
    """Dependencies injected by main.py (avoids circular imports)."""

    def __init__(
        self,
        run_once,
        sync_lock,
        last_result,
        start_time,
        result_snapshot=None,
        verify_token: Callable[[str], bool] | None = None,
    ):
        self.run_once = run_once
        self.sync_lock = sync_lock
        # Kept for compatibility: main.py still passes the live dict. Routes
        # must not serialise it - the run thread may be rewriting it under
        # main.result_lock, and json.dumps over a mutating dict raises
        # "dictionary changed size during iteration".
        self.last_result = last_result
        # The route-facing reader: one consistent copy per request.
        self.result_snapshot = result_snapshot or (lambda: dict(self.last_result))
        self.start_time = start_time
        # The authority on tokens is the store, which owns hashing, revocation
        # and the env fallback. None means "no store wired": the legacy
        # comparison in ``_token_ok`` then applies on its own.
        self.verify_token = verify_token


_rate_lock = threading.Lock()
# client key -> deque of request timestamps (sliding window)
_refresh_hits = {}
_status_hits = {}
_refresh_global = {}
_auth_failures = {}
_STORE_MAX_KEYS = 5000
# A client key is a dict key in three stores and may come from a header, so it
# is capped before use. 64 characters covers an IPv6 literal (45) and the
# "host:port" form a proxy may hand over.
_CLIENT_KEY_MAX_LEN = 64
# The routes that may reach ``api_stats``. Anything else is a scan: an
# unauthenticated request to a novel path must not persist an attacker-chosen
# string (and a 64 KiB path per request would fill the data volume).
_STATS_ENDPOINTS = frozenset(
    {
        "/status",
        "/api/status",
        "/metrics",
        "/api/metrics",
        "/refresh",
        "/api/refresh",
    }
)
_STATS_ENDPOINT_MAX_LEN = 64
# Log fields never exceed this; ``_client_name`` and the log line use it too.
_LOG_FIELD_MAX_LEN = 64
# Concurrent handler threads one server may run (slowloris). The API and the
# console each own their server, so each gets its own counter.
_MAX_CONNECTIONS = 32


def _header_text(value, limit=_CLIENT_KEY_MAX_LEN):
    """A request header made safe for a dict key and a log line.

    Returns ``""`` when the value cannot be used: strip it, take the first entry
    of a comma-separated list (``X-Forwarded-For`` is a chain of proxies),
    reject anything carrying a control character - a header value must never
    be able to break or steer a log line - and cap the length so a 64 KiB
    header line cannot become a 64 KiB key.
    """
    if not value:
        return ""
    candidate = value.split(",", 1)[0].strip()
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in candidate):
        return ""
    return candidate[:limit]


def _printable(value, limit=_LOG_FIELD_MAX_LEN):
    """A header value reduced to printable text for a log line.

    Control characters are dropped rather than rejecting the value: this is a
    label, not an identity, and a terminal escape sequence must not reach the
    operator's terminal or wrap the line. The peer address stays the identity
    the log line records.
    """
    if not value:
        return ""
    cleaned = "".join(ch for ch in value if ord(ch) >= 0x20 and ord(ch) != 0x7F)
    return cleaned.strip()[:limit]


def _rate_limited(key, store, limit, window=60.0):
    """Sliding-window rate limit. Returns True when the request should be denied."""
    now = time.monotonic()
    with _rate_lock:
        dq = store.get(key)
        if dq is None:
            dq = deque()
            store[key] = dq
        while dq and now - dq[0] > window:
            dq.popleft()
        if len(dq) >= limit:
            return True
        dq.append(now)
        # keep the store bounded: drop keys with no recent activity
        if len(store) > _STORE_MAX_KEYS:
            for k in [k for k, q in store.items() if not q or now - q[-1] > window]:
                store.pop(k, None)
        return False


def _prune_auth_failures(now, window):
    """Keep the failure map bounded. The caller holds ``_rate_lock``.

    Idle keys go first: their last failure is outside the lockout window, so
    they answer exactly like no key at all. A flood of *live* distinct keys -
    the shape F-01 describes - would still grow the map, so the least recently
    seen keys are dropped as well; losing one costs a partial count for a client
    that is already exceeding the map, which is the cheaper failure.
    """
    stale = [k for k, q in _auth_failures.items() if not q or now - q[-1] > window]
    for key in stale:
        _auth_failures.pop(key, None)
    overflow = len(_auth_failures) - _STORE_MAX_KEYS
    if overflow > 0:
        victims = heapq.nsmallest(
            overflow,
            _auth_failures,
            key=lambda k: _auth_failures[k][-1] if _auth_failures[k] else 0.0,
        )
        for key in victims:
            _auth_failures.pop(key, None)


def _register_auth_failure(key, cfg=None):
    """Record a failed token attempt; returns True once the lockout kicks in.

    ``cfg`` is the snapshot the calling gate already read, so the lockout window
    and the failure limit always come from one configuration.

    The deque is trimmed to ``auth_fail_limit`` entries: anything past the limit
    is already answered with ``403``, so keeping it would let one client grow its
    own deque for the whole window without changing a single answer.
    """
    cfg = settings.current() if cfg is None else cfg
    now = time.monotonic()
    window = cfg.auth_lockout_minutes * 60.0
    with _rate_lock:
        dq = _auth_failures.get(key)
        if dq is None:
            dq = deque()
            _auth_failures[key] = dq
        while dq and now - dq[0] > window:
            dq.popleft()
        dq.append(now)
        while len(dq) > max(cfg.auth_fail_limit, 0):
            dq.popleft()
        if len(_auth_failures) > _STORE_MAX_KEYS:
            _prune_auth_failures(now, window)
        return len(dq) >= cfg.auth_fail_limit


def _clear_auth_failures(key):
    with _rate_lock:
        _auth_failures.pop(key, None)


def _iso_to_ts(iso):
    if not iso:
        return 0
    try:
        return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())
    except (ValueError, TypeError):
        return 0


def _metrics_text(result, start_time):
    """Prometheus text exposition of the last run."""
    g = "betterposters_{name} {value}\n"
    family = (
        "# HELP betterposters_{name} Posters {what} in the last run.\n"
        "# TYPE betterposters_{name} gauge\n"
    )
    out = []
    for name, what in (
        ("updated", "updated"),
        ("skipped", "skipped"),
        ("errors", "errored"),
    ):
        out.append(family.format(name=name, what=what))
        out.append(g.format(name=name, value=result.get(name) or 0))
        out.append(
            g.format(
                name=name + '{type="movie"}', value=result.get(name + "_movies") or 0
            )
        )
        out.append(
            g.format(
                name=name + '{type="series"}', value=result.get(name + "_series") or 0
            )
        )
    out.append(family.format(name="last_run_timestamp_seconds", what="updated"))
    out.append(
        g.format(
            name="last_run_timestamp_seconds", value=_iso_to_ts(result.get("last_run"))
        )
    )
    out.append(
        g.format(
            name="next_run_timestamp_seconds",
            value=_iso_to_ts(result.get("next_run_at")),
        )
    )
    out.append(
        g.format(name="duration_seconds", value=result.get("duration_seconds") or 0)
    )
    out.append(
        g.format(name="uptime_seconds", value=int(time.monotonic() - start_time))
    )
    # ``errors`` counts items, so a run that could not start reports zero and
    # names the reason in ``error_reason`` instead. This gauge is what an alert
    # can fire on: 1 when the last run is healthy, 0 when it could not start.
    out.append(
        "# HELP betterposters_run_ok 1 when the last run has no error_reason, "
        "0 otherwise.\n"
        "# TYPE betterposters_run_ok gauge\n"
    )
    out.append(
        g.format(
            name="run_ok",
            value=1 if result.get("error_reason") is None else 0,
        )
    )
    return "".join(out)


class ApiHandler(http.server.BaseHTTPRequestHandler):
    server_version = "BetterPosters/1.0"
    # No interpreter version in the Server header: "what Python is this" is a
    # free fingerprinting hint (the console already does the same).
    sys_version = ""
    # A peer that opens a socket and sends a partial request line cannot pin a
    # handler thread for ever: ``StreamRequestHandler.setup`` applies this to
    # the connection, and the read then fails instead of blocking.
    timeout = 10

    @property
    def deps(self):
        return self.server.deps

    def log_request(self, code="-", size="-"):
        """Log ``METHOD <path> <code>`` - never the raw request line.

        The request line carries the query string, and ``?token=`` is a
        supported channel, so logging it verbatim writes a real token into the
        container log. The path alone is what an operator needs.
        """
        target = _header_text(self.path.split("?", 1)[0], limit=200)
        self.log_message(
            "%s %s %s",
            _header_text(self.command, limit=16) or "-",
            target or "<unprintable>",
            code,
        )

    def log_message(self, fmt, *args):
        # keep healthcheck polling out of the logs
        if self.path.split("?")[0] not in ("/health", "/api/health"):
            _STDERR.write("api %s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, code, payload, retry_after=None, extra_headers=None):
        self._last_status = code
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if retry_after is not None:
            self.send_header("Retry-After", str(retry_after))
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, code, text):
        self._last_status = code
        body = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _log_stats(self, path):
        # Health is a 30 s poll and an unknown path is a scan: neither is a
        # route a consumer of this table wants, and a row per attacker-chosen
        # path is a disk-fill on the data volume (F-02).
        if path not in _STATS_ENDPOINTS:
            return
        db.log_api_request(
            endpoint=path[:_STATS_ENDPOINT_MAX_LEN],
            method=self.command,
            status=getattr(self, "_last_status", 0),
        )

    def _client_key(self):
        """The identity every per-client limit and the lockout are keyed on.

        A forwarded header is believed only when the deployment says a proxy
        replaces it (``TRUST_PROXY_HEADERS``); otherwise it is attacker-chosen
        and the socket peer is the only identity that costs something to vary.
        """
        if config.TRUST_PROXY_HEADERS:
            forwarded = self.headers.get("CF-Connecting-IP") or self.headers.get(
                "X-Forwarded-For"
            )
            if forwarded:
                key = _header_text(forwarded)
                if key:
                    return key
        return self.client_address[0]

    def _client_name(self):
        """The ``X-Client`` label for the log, or the peer address.

        Not trusted either: the header is only the client's own claim, so it is
        clamped and stripped of control characters before it reaches a log line,
        and it is ignored entirely when the peer is the authority.
        """
        if config.TRUST_PROXY_HEADERS:
            name = _printable(self.headers.get("X-Client"), limit=_LOG_FIELD_MAX_LEN)
        else:
            name = self._client_key()
        return name or "unknown"

    def _is_loopback(self):
        # Thin wrapper so a test can override the predicate per handler; the
        # rule itself lives in app/net.py, shared with the GUI.
        return is_loopback(self.client_address[0])

    def _token_ok(self):
        token = self.headers.get("X-API-Token") or ""
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
        if not token and "?" in self.path:
            token = (parse_qs(self.path.split("?", 1)[1]).get("token") or [""])[0]
        if not token:
            return False
        verifier = self.deps.verify_token
        if verifier is not None:
            try:
                return bool(verifier(token))
            except Exception:  # noqa: BLE001 - an auth dependency fails closed
                logger.exception("API token verifier raised; denying the request")
                return False
        if not config.API_TOKEN:
            return False
        # constant-time comparison to avoid timing attacks
        return hmac.compare_digest(token, config.API_TOKEN)

    def _auth_gate(self):
        """Authenticate + failed-attempt lockout. Returns True when authorized."""
        key = self._client_key()
        # With a verifier wired the store is a source of tokens even when it is
        # empty, so a missing source is only the pre-store case.
        if self.deps.verify_token is None and not config.API_TOKEN:
            self._send(503, {"error": "API token not configured"})
            return False
        cfg = settings.current()
        if self._token_ok():
            _clear_auth_failures(key)
            return True
        if _register_auth_failure(key, cfg):
            self._send(
                403,
                {"error": "too many failed attempts"},
                retry_after=cfg.auth_lockout_minutes * 60,
            )
        else:
            self._send(401, {"error": "unauthorized"})
        return False

    def _method_not_allowed(self):
        self._send(
            405, {"error": "method not allowed"}, extra_headers={"Allow": "GET, POST"}
        )

    def _handle_health(self):
        if self._is_loopback():
            self._send(
                200,
                {
                    "status": "ok",
                    "uptime_seconds": int(time.monotonic() - self.deps.start_time),
                },
            )
        else:
            self._send(403, {"error": "healthcheck is loopback only"})

    def _handle_status(self):
        if not self._auth_gate():
            return
        limit = settings.current().api_status_rate_limit
        if _rate_limited(self._client_key(), _status_hits, limit):
            self._send(429, {"error": "rate limit exceeded"}, retry_after=60)
            return
        self._send(200, self.deps.result_snapshot())

    def _handle_metrics(self):
        if not self._auth_gate():
            return
        limit = settings.current().api_status_rate_limit
        if _rate_limited(self._client_key(), _status_hits, limit):
            self._send(429, {"error": "rate limit exceeded"}, retry_after=60)
            return
        self._send_text(
            200, _metrics_text(self.deps.result_snapshot(), self.deps.start_time)
        )

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/health", "/api/health"):
            self._handle_health()
        elif path in ("/status", "/api/status"):
            self._handle_status()
        elif path in ("/metrics", "/api/metrics"):
            self._handle_metrics()
        else:
            self._send(404, {"error": "not found"})
        self._log_stats(path)

    def do_POST(self):
        path = self.path.split("?")[0]
        if path in ("/refresh", "/api/refresh"):
            self._handle_refresh()
        elif path in ("/status", "/api/status"):
            self._handle_status()
        elif path in ("/metrics", "/api/metrics"):
            self._handle_metrics()
        elif path in ("/health", "/api/health"):
            self._handle_health()
        else:
            self._send(404, {"error": "not found"})
        self._log_stats(path)

    def _handle_refresh(self):
        if not self._auth_gate():
            return
        cfg = settings.current()
        if _rate_limited(self._client_key(), _refresh_hits, cfg.api_rate_limit):
            self._send(429, {"error": "rate limit exceeded"}, retry_after=60)
            return
        if _rate_limited("__global__", _refresh_global, cfg.api_global_refresh_limit):
            self._send(429, {"error": "global rate limit exceeded"}, retry_after=60)
            return
        if not self.deps.sync_lock.acquire(blocking=False):
            # an update is already running and will refresh posters anyway
            print(
                f"API: refresh requested by {self._client_key()} "
                f"[client={self._client_name()}], an update is already running"
            )
            self._send(202, {"status": "already running"})
            return

        def worker():
            try:
                # ETag-based update (same as the scheduled runs), not --force
                self.deps.run_once(force=False, reason="api")
            finally:
                self.deps.sync_lock.release()

        print(
            f"API: poster refresh triggered by {self._client_key()} "
            f"[client={self._client_name()}]"
        )
        threading.Thread(target=worker, daemon=True).start()
        self._send(202, {"status": "refresh started"})

    # reject unsupported methods explicitly
    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_HEAD = do_TRACE = (
        _method_not_allowed
    )


class BoundedThreadingHTTPServer(http.server.ThreadingHTTPServer):
    """A threaded server that refuses connections beyond a fixed cap.

    ``ThreadingHTTPServer`` spawns one thread per connection with no upper
    bound, so a peer that holds sockets open - a partial request line, or a
    ``Content-Length`` and one byte - pins a thread each and never sends a
    request (slowloris). The semaphore is acquired before the thread is spawned
    and released when the connection is shut down, so it counts *connections*,
    not requests: a keep-alive socket holds one slot for as long as it lives.
    A connection that arrives at the cap is answered ``503`` and closed; it is
    never queued behind the others.
    """

    def __init__(self, *args, max_connections=_MAX_CONNECTIONS, **kwargs):
        super().__init__(*args, **kwargs)
        self.max_connections = max_connections
        self._slots = threading.Semaphore(max_connections)
        # ``id(request)`` of the sockets holding a slot: ``shutdown_request``
        # also runs on paths that never acquired one, and an unconditional
        # release would let the cap drift upwards.
        self._slot_lock = threading.Lock()
        self._held_slots = set()

    def _try_acquire_slot(self, request):
        if not self._slots.acquire(blocking=False):
            return False
        with self._slot_lock:
            self._held_slots.add(id(request))
        return True

    def process_request(self, request, client_address):
        if not self._try_acquire_slot(request):
            self._refuse(request)
            return
        super().process_request(request, client_address)

    def shutdown_request(self, request):
        try:
            super().shutdown_request(request)
        finally:
            with self._slot_lock:
                held = id(request) in self._held_slots
                self._held_slots.discard(id(request))
            if held:
                self._slots.release()

    def _refuse(self, request):
        """Answer a connection over the cap with a 503 and close it."""
        body = b'{"error": "server busy"}'
        response = (
            b"HTTP/1.0 503 Service Unavailable\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n"
            b"Connection: close\r\n\r\n" + body
        )
        try:
            request.sendall(response)
        except OSError:
            # the peer is already gone; there is nobody left to tell
            pass
        finally:
            try:
                request.close()
            except OSError:
                pass


def start_http_server(deps, port=None):
    port = port or int(config.API_PORT)
    server = BoundedThreadingHTTPServer(("0.0.0.0", port), ApiHandler)
    server.deps = deps
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    print(
        f"API listening on :{port}  "
        f"(health: loopback only | status/refresh: token + rate limit)"
    )

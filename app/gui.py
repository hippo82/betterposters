"""Host-only JSON API and static SPA server for the BetterPosters web GUI.

Loaded lazily by ``main.py`` only when ``GUI_PORT`` is set *and* the process is
in continuous mode (``RUN_INTERVAL_MINUTES > 0``). Nothing in this module runs
on import: the handler and the server are created by ``start_gui_server``.

Routes (all guarded by the ``Host`` allowlist):

  GET /api/status    last run, live progress, SPA build date, uptime
  GET /api/items     paged search over the ``posters`` table
  GET /api/logs      log entries newer than ``after`` (bounded ring)
  GET /api/settings  effective configuration, secrets redacted
  GET /<anything>    a file from ``GUI_DIST``, or ``index.html`` for the SPA

Configuration (in config.py):
  GUI_PORT            HTTP port; empty string disables the GUI
  GUI_BIND            bind address (publish loopback-only outside the container)
  GUI_DIST            directory holding the built SPA (default: gui_dist)
  GUI_ALLOWED_HOSTS   comma-separated Host allowlist; anything else gets 421
  GUI_DEV_ORIGIN      reserved for the mutating routes and the vite dev server

The mutating routes and ``retry_item`` land in the next task; ``GuiDeps``
already carries the field so the wiring does not change then.
"""

from __future__ import annotations

import http.server
import json
import mimetypes
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, quote, unquote, urlsplit

from . import config, db, logbuf

REDACTED = "***"
_SECRET_SETTINGS = ("api_key", "api_token")
_BUILD_HINT = (
    "The web GUI has not been built.\n"
    "Run `pnpm --dir web build` and point GUI_DIST at its output "
    "(default: gui_dist next to main.py).\n"
)


class GuiDeps:
    """Dependencies injected by main.py or a test (avoids circular imports)."""

    def __init__(
        self,
        run_once: Callable[..., Any] | None = None,
        retry_item: Callable[..., Any] | None = None,
        sync_lock: Any | None = None,  # threading.Lock is a factory, not a type
        last_result: dict[str, Any] | None = None,
        result_snapshot: Callable[[], dict[str, Any]] | None = None,
        progress_getter: Callable[[], dict[str, Any]] | None = None,
        start_time: float | None = None,
        db_path: str | None = None,
        log_buffer: logbuf.LogBuffer | None = None,
        settings: dict[str, Any] | None = None,
        dist_dir: str | None = None,
    ) -> None:
        self.run_once = run_once
        self.retry_item = retry_item
        self.sync_lock = sync_lock
        self.last_result = last_result if last_result is not None else {}
        self.result_snapshot = result_snapshot or (lambda: dict(self.last_result))
        self.progress_getter = progress_getter or (lambda: {})
        self.start_time = start_time if start_time is not None else time.monotonic()
        self.db_path = db_path if db_path is not None else config.DB_PATH
        self.log_buffer = log_buffer if log_buffer is not None else logbuf.LogBuffer()
        self.settings = settings if settings is not None else {}
        self.dist_dir = dist_dir if dist_dir is not None else config.GUI_DIST


def settings_snapshot() -> dict[str, Any]:
    """The effective configuration for the read-only settings view.

    The snapshot is in-process only; :func:`_public_settings` replaces the
    secrets with ``***`` at the HTTP boundary, so no route can leak them.
    """
    return {
        "server_url": config.SERVER_URL,
        "run_interval_minutes": config.RUN_INTERVAL_MINUTES,
        "poster_lang": config.POSTER_LANG,
        "update_seasons": config.UPDATE_SEASONS,
        "check_workers": config.CHECK_WORKERS,
        "api_port": _port_number(config.API_PORT),
        "gui_port": _port_number(config.GUI_PORT),
        "gui_bind": config.GUI_BIND,
        "api_key": config.API_KEY,
        "api_token": config.API_TOKEN,
    }


def _port_number(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _public_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """A copy of ``settings`` with the Jellyfin key and API token redacted."""
    payload = dict(settings)
    for name in _SECRET_SETTINGS:
        payload[name] = REDACTED
    return payload


def _strip_port(host: str) -> str:
    """``localhost:8081`` -> ``localhost``; ``[::1]:8081`` -> ``[::1]``."""
    host = host.strip().lower()
    if host.startswith("["):
        end = host.find("]")
        if end == -1:
            return host
        bracket = host[: end + 1]
        rest = host[end + 1 :]
        # nothing after "]" except ":digits"; anything else must not match
        if rest == "" or (rest[0] == ":" and rest[1:].isdigit()):
            return bracket
        return host
    if host.count(":") == 1:
        name, port = host.rsplit(":", 1)
        if port.isdigit():
            return name
    return host


def _allowed_hosts() -> set[str]:
    """The configured allowlist, each entry with and without its port."""
    allowed = set()
    for raw in config.GUI_ALLOWED_HOSTS.split(","):
        entry = raw.strip().lower()
        if entry:
            allowed.add(entry)
            allowed.add(_strip_port(entry))
    return allowed


def _host_allowed(host_header: str | None) -> bool:
    """Compare ``Host`` with the allowlist, with and without the port.

    DNS rebinding makes a hostile page same-origin in the browser while the
    server still sees ``Host: attacker.example``; rejecting anything outside
    the allowlist (with 421) defeats that.
    """
    if not host_header:
        return False
    host = host_header.strip().lower()
    allowed = _allowed_hosts()
    return host in allowed or _strip_port(host) in allowed


def _query_int(
    query: dict[str, list[str]],
    name: str,
    default: int,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    """Parse an integer query parameter, clamping it into the allowed range."""
    raw = (query.get(name) or [""])[0]
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = default
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def _connect_read_only(path: str) -> sqlite3.Connection:
    """Open an existing database for reading; never create a missing file."""
    quoted = quote(str(path), safe="/:")
    return sqlite3.connect(f"file:{quoted}?mode=ro", uri=True, timeout=5)


def _gui_version(dist_dir: str) -> str:
    """The SPA build date, or ``dev`` when there is no built index."""
    try:
        stamp = (Path(dist_dir) / "index.html").stat().st_mtime
    except OSError:
        return "dev"
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%d")


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


class GuiHandler(http.server.BaseHTTPRequestHandler):
    server_version = "BetterPostersGUI/1.0"

    @property
    def deps(self) -> GuiDeps:
        return self.server.deps

    def log_message(self, fmt: str, *args: Any) -> None:
        # The GUI polls every couple of seconds. An access line per request
        # would feed itself back into the log buffer (the stderr tee files it
        # as ERROR) and turn the log view into noise.
        return

    def _send(
        self,
        code: int,
        payload: Any,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload).encode()
        self._send_bytes(code, body, "application/json", extra_headers)

    def _send_text(self, code: int, text: str) -> None:
        self._send_bytes(code, text.encode(), "text/plain; charset=utf-8")

    def _send_bytes(
        self,
        code: int,
        body: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _guard(self) -> bool:
        """The Host allowlist applies to every route, static files included."""
        if _host_allowed(self.headers.get("Host")):
            return True
        self._send(421, {"error": "misdirected request"})
        return False

    def _method_not_allowed(self) -> None:
        if not self._guard():
            return
        # The body was not read, so the socket cannot be reused for the next
        # request: tell the client (and ourselves) to close it.
        self.close_connection = True
        self._send(
            405,
            {"error": "method not allowed"},
            extra_headers={"Allow": "GET", "Connection": "close"},
        )

    def do_GET(self) -> None:
        if not self._guard():
            return
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        path = url.path
        if path == "/api/status":
            self._handle_status()
        elif path == "/api/items":
            self._handle_items(query)
        elif path == "/api/logs":
            self._handle_logs(query)
        elif path == "/api/settings":
            self._handle_settings()
        elif path == "/api" or path.startswith("/api/"):
            self._send(404, {"error": "not found"})
        else:
            self._serve_static(path)

    def _handle_status(self) -> None:
        self._send(
            200,
            {
                "last_result": self.deps.result_snapshot(),
                "progress": dict(self.deps.progress_getter() or {}),
                "gui_version": _gui_version(self.deps.dist_dir),
                "uptime_seconds": max(0, int(time.monotonic() - self.deps.start_time)),
            },
        )

    def _handle_items(self, query: dict[str, list[str]]) -> None:
        offset = _query_int(query, "offset", default=0, minimum=0, maximum=10**9)
        limit = _query_int(query, "limit", default=50, minimum=1, maximum=200)
        name = (query.get("q") or [""])[0].strip() or None
        type_ = (query.get("type") or [""])[0].strip() or None
        state = (query.get("state") or ["all"])[0].strip() or "all"
        if state not in ("all", "ok", "error"):
            state = "all"

        conn = None
        try:
            # read-only: a missing DB must be a 503, not a newly created file.
            # busy_timeout: a GUI read must not block the handler thread
            # behind a writer; the design maps that to a 503 instead.
            conn = _connect_read_only(self.deps.db_path)
            rows, total = db.list_items(
                conn, offset=offset, limit=limit, q=name, type_=type_, state=state
            )
        except (sqlite3.Error, OverflowError):
            self._send(503, {"error": "database unavailable"})
            return
        finally:
            if conn is not None:
                conn.close()

        self._send(
            200,
            {"items": rows, "total": total, "offset": offset, "limit": limit},
        )

    def _handle_logs(self, query: dict[str, list[str]]) -> None:
        after = _query_int(query, "after", default=0, minimum=0)
        level = (query.get("level") or [""])[0].strip() or None
        entries, truncated = self.deps.log_buffer.since(after_id=after, level=level)
        self._send(
            200,
            {
                "entries": entries,
                "truncated": truncated,
                "next_after": entries[-1]["id"] if entries else after,
                "oldest_id": self.deps.log_buffer.oldest_id,
            },
        )

    def _handle_settings(self) -> None:
        self._send(200, _public_settings(self.deps.settings))

    def _serve_static(self, path: str) -> None:
        dist = Path(self.deps.dist_dir)
        if not dist.is_dir():
            self._send_text(503, _BUILD_HINT)
            return

        relative = unquote(path).lstrip("/")
        if relative:
            try:
                root = dist.resolve()
                candidate = (dist / relative).resolve()
            except (OSError, ValueError):  # e.g. an embedded NUL byte
                self._send_text(400, "bad path")
                return
            if _is_within(candidate, root) and candidate.is_file():
                self._send_file(candidate)
                return

        index = dist / "index.html"
        if index.is_file():
            self._send_file(index)
            return
        self._send_text(503, _BUILD_HINT)

    def _send_file(self, path: Path) -> None:
        try:
            body = path.read_bytes()
        except (OSError, ValueError):
            self._send_text(503, _BUILD_HINT)
            return
        content_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type.endswith(("+xml", "+json")):
            content_type += "; charset=utf-8"
        self._send_bytes(
            200,
            body,
            content_type,
            {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    # The mutating routes arrive with Task 5; every other verb is rejected.
    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_HEAD = do_TRACE = (
        _method_not_allowed
    )


def start_gui_server(
    deps: GuiDeps,
    port: int | str | None = None,
    bind: str | None = None,
) -> http.server.ThreadingHTTPServer:
    """Start the GUI handler on a daemon thread and print the listen line."""
    value = port if port is not None else config.GUI_PORT
    if value in (None, ""):
        raise ValueError("GUI port is not configured")
    address = bind or config.GUI_BIND
    server = http.server.ThreadingHTTPServer((address, int(value)), GuiHandler)
    server.deps = deps
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.5},
        daemon=True,
    )
    thread.start()
    print(
        f"GUI listening on {address}:{server.server_address[1]} "
        f"(host guard: {config.GUI_ALLOWED_HOSTS})"
    )
    return server

"""Host-only JSON API and static SPA server for the BetterPosters web GUI.

Loaded lazily by ``main.py`` only when ``GUI_PORT`` is set *and* the process is
in continuous mode (``RUN_INTERVAL_MINUTES > 0``). Nothing in this module runs
on import: the handler and the server are created by ``start_gui_server``.

Routes (all guarded by the ``Host`` allowlist, except ``/health``):

  GET /health        loopback-only Docker healthcheck, no data
  GET /api/status    last run, live progress, SPA build date, uptime
  GET /api/items     paged search over the ``posters`` table
  GET /api/logs      log entries newer than ``after`` (bounded ring)
  GET /api/settings  the stored configuration, the key as a boolean
  PATCH /api/settings  partial update; 422 with per-field errors (custom header)
  POST /api/settings/test-jellyfin  probe the URL/key (custom header required)
  GET /api/tokens    the token list, without hashes
  POST /api/tokens   issue a token; the plaintext is returned once (custom header)
  DELETE /api/tokens/{id}  revoke one token, 204 (custom header required)
  GET /api/info      public URLs, versions, masked curl examples, the endpoint
                     catalog (method, path, summary, auth, example), API on/off
  POST /api/backup   snapshot the database now, keep the newest five (custom header)
  GET /api/backups   the snapshot list (a bare array), newest first
  GET /api/backups/{name}  download one snapshot, as an attachment
  POST /api/run      start one run in a daemon thread (custom header required)
  POST /api/items/{id}/refresh  force-refresh one item (custom header required)
  GET /api/preview/poster/{imdb_id}?<opts>  the btttr.cc image, proxied read-only
  GET /api/preview/jellyfin/{item_id}       the Jellyfin cover, proxied read-only
  GET /<anything>    a file from ``GUI_DIST``, or ``index.html`` for the SPA

Configuration (in config.py):
  GUI_PORT            HTTP port; empty string disables the GUI
  GUI_BIND            bind address (publish loopback-only outside the container)
  GUI_DIST            directory holding the built SPA (default: gui_dist)
  GUI_ALLOWED_HOSTS   comma-separated Host allowlist; anything else gets 421
  GUI_DEV_ORIGIN      reserved for the mutating routes and the vite dev server

The mutating routes - the settings PATCH, the token POST and DELETE, the item
refresh, ``/api/run``, ``POST /api/backup`` and the Jellyfin probe (whose body
may name a key) - also require ``X-Requested-With: betterposters-gui`` and, when
``Origin`` is present, the GUI's own origin or a ``GUI_DEV_ORIGIN`` entry. The
probe reads the stored row when the body names no value, follows redirects only
within the configured host, and answers ``{"ok": false}`` instead of raising
when the server is unreachable or refuses the key.

A snapshot download is host-only like every route and takes exactly one path
segment: the name is matched against the pattern ``app.backup`` writes and then
resolved against the backup directory, so a traversal or a symlink leaving that
directory is a 400 before any file is opened.

The preview routes are reads: they proxy exactly two upstreams - ``btttr.cc``
and the configured Jellyfin URL - and no request parameter can name a third.
Both carry a raster type from the upstream answer, ``Cache-Control: no-store``
for the browser, and a short in-memory cache of their own (the browser is not
allowed to keep an image that a settings change has outdated). The body is read
as a stream under a 4 MB cap and a 10 s deadline, so an upstream that answers
with something huge, or drips it a byte at a time, costs one 502 and no memory.
At most eight upstream fetches run at once, on a session whose connection pool
is sized for a burst: a Library page asks for every cover it shows in one go,
and a request that finds every slot busy is answered 503 ``busy`` rather than
queued behind an upstream that is already saturated.
"""

from __future__ import annotations

import http.server
import json
import logging
import mimetypes
import re
import shutil
import sqlite3
import threading
import time
from dataclasses import fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit

import requests
from requests.adapters import HTTPAdapter

from . import backup, config, db, logbuf, posters, settings, tokens
from .net import is_loopback
from .posters import PosterOptions
from .settings import Settings

logger = logging.getLogger(__name__)

_MUTATION_HEADER = "X-Requested-With"
_MUTATION_VALUE = "betterposters-gui"
_RETRY_PREFIX = "/api/items/"
_RETRY_SUFFIX = "/refresh"
_BACKUPS_PREFIX = "/api/backups/"
# A database snapshot is streamed, not read into memory: the library and its
# settings can outgrow a request body that is comfortable to hold twice.
_DOWNLOAD_CHUNK = 64 * 1024
_MAX_BODY = 64 * 1024
_PROBE_TIMEOUT = 5.0
_MAX_PROBE_REDIRECTS = 3
_PROBE_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_MASKED_TOKEN = "<token>"
# The health route answers loopback only, so its example cannot use the public
# API base: it names the placeholder the reader replaces with their own port.
_API_PORT_PLACEHOLDER = "<API_PORT>"
_BUILD_HINT = (
    "The web GUI has not been built.\n"
    "Run `pnpm --dir web build` and point GUI_DIST at its output "
    "(default: gui_dist next to main.py).\n"
)

# Browser defences on every console response (F-06). ``frame-ancestors`` and
# ``X-Frame-Options`` stop a page from framing the console and UI-redressing the
# operator into clicking a real control; ``nosniff`` stops a type sniff away
# from the declared type; ``Referrer-Policy`` keeps a console URL out of any
# outbound referrer. The inline style allowance is what Tailwind's injected
# stylesheet needs; no route serves inline script.
_SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; "
        "style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; "
        "base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
# Concurrent handler threads the console may run. It is loopback-only, but a
# local page can still open sockets, and a socket that never completes its
# request would otherwise hold a thread for ever (slowloris).
_MAX_CONNECTIONS = 32

_PREVIEW_TIMEOUT = 5.0  # connect, and each read
# Wall clock for one preview. A per-read timeout starts again on every byte, so a
# trickle would hold a handler thread indefinitely; this deadline is checked per
# chunk and does not.
_PREVIEW_DEADLINE = 10.0
_PREVIEW_CHUNK = 64 * 1024
_PREVIEW_TTL = 10 * 60.0
_PREVIEW_CACHE_SIZE = 64
# Hard cap on one upstream body, enforced while streaming: past it the request is
# abandoned, not merely kept out of the cache.
_PREVIEW_MAX_BODY = 4 * 1024 * 1024
# How many upstream image fetches may be in flight at once. Opening the Library
# tab asks for every cover on the page in one burst; without a bound the console
# would hold a socket per thumbnail and make each of them wait for the slowest
# upstream, and urllib3 would start discarding pooled connections. A request that
# cannot take a slot quickly is answered 503 rather than queued behind a slow
# upstream, so the browser can retry the one image instead of stalling the page.
_PREVIEW_CONCURRENCY = 8
_PREVIEW_SLOT_TIMEOUT = 2.0
# Total body bytes the cache may hold. The count and this budget both have to
# fit; entries are dropped oldest first until they do.
_PREVIEW_CACHE_BYTES = 32 * 1024 * 1024
_POSTER_PREVIEW_PREFIX = "/api/preview/poster/"
_JELLYFIN_PREVIEW_PREFIX = "/api/preview/jellyfin/"
# btttr ids are ``tt`` and 1-10 digits; Jellyfin's are 32 hex characters, with
# the looser alphanumeric form accepted for an id from another server version.
# Matched with ``fullmatch``, never ``$``: ``$`` also matches before a trailing
# newline, so ``tt1%0A`` would be read as ``tt1``.
_IMDB_ID = re.compile(r"tt\d{1,10}")
_ITEM_ID = re.compile(r"(?:[0-9a-f]{32}|[A-Za-z0-9]{1,64})")
# Only these upstream types are echoed. SVG is deliberately absent: it is a
# document that can carry script, and this route serves from the console's own
# origin, so an SVG from btttr.cc would run there. Anything else becomes webp.
_IMAGE_TYPES = frozenset(
    {"image/webp", "image/jpeg", "image/png", "image/gif", "image/avif"}
)
_FLAG_TRUE = frozenset({"1", "true", "yes", "on"})
_FLAG_FALSE = frozenset({"0", "false", "no", "off"})

_SETTINGS_FIELDS: tuple[str, ...] = tuple(field.name for field in fields(Settings))
_KEY_FIELD = "jellyfin_api_key"

# The ``Allow`` header for a path asked with the wrong method. Kept as data so
# it is one look at the routes rather than a set of branches that can drift; an
# over-claiming header (advertising POST where only GET is served) is a lie to
# every client that trusts it.
_EXACT_METHODS: dict[str, str] = {
    "/health": "GET",
    "/api/status": "GET",
    "/api/items": "GET",
    "/api/logs": "GET",
    "/api/settings": "GET, PATCH",
    "/api/settings/test-jellyfin": "POST",
    "/api/tokens": "GET, POST",
    "/api/run": "POST",
    "/api/info": "GET",
    "/api/backup": "POST",
    "/api/backups": "GET",
}
_READ_ONLY_FALLBACK = "GET, POST"

# Seams for the tests: the sessions the production routes use.
#
# Both carry a pool sized for a burst, not for the 10 requests urllib3 keeps by
# default: the Library tab requests every cover on the page at once, and past
# the pool size urllib3 logs "Connection pool is full, discarding connection"
# and throws away a keep-alive socket it just used instead of reusing it. The
# maxsize is the handler-thread ceiling for the same reason: no more requests
# than that can be in flight, so no more sockets can be needed. The adapter is
# mounted on both schemes, because a Jellyfin base URL may be either.
_POOL_CONNECTIONS = _PREVIEW_CONCURRENCY * 2
_POOL_MAXSIZE = _MAX_CONNECTIONS


def _pooled_session() -> requests.Session:
    """A session whose transport pool matches the console's burst."""
    adapter = HTTPAdapter(
        pool_connections=_POOL_CONNECTIONS, pool_maxsize=_POOL_MAXSIZE
    )
    session = requests.Session()
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


PROBE_SESSION = _pooled_session()
PREVIEW_SESSION = _pooled_session()
# The slots every preview fetch takes (see ``_fetch_preview``). Module-level so
# it is one budget for both routes: the browser does not ask for a poster and a
# cover separately.
_PREVIEW_SLOTS = threading.BoundedSemaphore(_PREVIEW_CONCURRENCY)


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
        dist_dir: str | None = None,
        retry_async: bool = True,  # tests set False; production never does
    ) -> None:
        self.run_once = run_once
        self.retry_item = retry_item
        self.retry_async = retry_async
        self.sync_lock = sync_lock
        self.last_result = last_result if last_result is not None else {}
        self.result_snapshot = result_snapshot or (lambda: dict(self.last_result))
        self.progress_getter = progress_getter or (lambda: {})
        self.start_time = start_time if start_time is not None else time.monotonic()
        self.db_path = db_path if db_path is not None else config.DB_PATH
        self.log_buffer = log_buffer if log_buffer is not None else logbuf.LogBuffer()
        self.dist_dir = dist_dir if dist_dir is not None else config.GUI_DIST


def settings_snapshot() -> dict[str, Any]:
    """The stored configuration for the settings view.

    Read from the live snapshot, never from ``config``: the environment only
    seeds the row on a fresh install, so an edited value must survive a restart
    without the environment overriding it in the console. The Jellyfin key is
    replaced by a boolean (``jellyfin_api_key_set``), so no route can leak it;
    ``revision`` is included because a client uses it to detect a concurrent
    save.
    """
    snapshot = settings.current()
    payload: dict[str, Any] = {
        name: getattr(snapshot, name) for name in _SETTINGS_FIELDS if name != _KEY_FIELD
    }
    # From the snapshot already in hand: ``settings.secret_set()`` would re-read
    # ``current()``, and a save landing between the two reads would hand out a
    # view whose fields and "configured" flag come from different revisions.
    payload[f"{_KEY_FIELD}_set"] = bool(snapshot.jellyfin_api_key)
    return payload


def _port_number(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _connect_write(path: str) -> sqlite3.Connection:
    """Open an existing database for writing; never create a missing file."""
    if not Path(path).is_file():
        raise sqlite3.OperationalError("no database at the configured path")
    return sqlite3.connect(path, timeout=5)


def _token_id(path: str) -> str | None:
    """``/api/tokens/<id>`` -> ``<id>``; anything else -> ``None``."""
    prefix = "/api/tokens/"
    if not path.startswith(prefix):
        return None
    raw = path[len(prefix) :]
    if not raw or "/" in raw:
        return None
    return unquote(raw)


def _backup_name(path: str) -> str | None:
    """``/api/backups/<name>`` -> the decoded ``<name>``; ``None`` for other paths.

    The name is decoded here and validated in ``app.backup``: an encoded
    separator (``%2f``) becomes one, fails the name pattern and is answered with
    a 400. A raw second segment keeps the trailing path and fails the same way,
    so this route never reaches outside the backup directory.
    """
    if not path.startswith(_BACKUPS_PREFIX):
        return None
    raw = path[len(_BACKUPS_PREFIX) :]
    if not raw:
        return None
    return unquote(raw)


def _allowed_methods(path: str) -> str:
    """The ``Allow`` header for a path that was asked with the wrong method.

    Derived from :data:`_EXACT_METHODS` plus the routes whose path carries an
    id or a preview kind, so the header can only advertise what the handler
    actually serves: ``GET`` for ``/api/status``, not the ``GET, POST`` an older
    version claimed. A path that names no route keeps the pessimistic pair - it
    answers 405 whatever the method, and no client can act on it anyway.
    """
    exact = _EXACT_METHODS.get(path)
    if exact is not None:
        return exact
    if _token_id(path) is not None:
        return "DELETE"
    if _retry_item_id(path) is not None:
        return "POST"
    if _backup_name(path) is not None:
        return "GET"
    if path.startswith((_POSTER_PREVIEW_PREFIX, _JELLYFIN_PREVIEW_PREFIX)):
        return "GET"
    return _READ_ONLY_FALLBACK


def _token_name_error(name: Any) -> str | None:
    if not isinstance(name, str):
        return "must be text"
    if not name.strip():
        return "must not be empty"
    if len(name.strip()) > 100:
        return "must be at most 100 characters"
    return None


def _origin(url: str) -> tuple[str, str] | None:
    """``(scheme, netloc)`` lower-cased, or ``None`` for an unusable URL."""
    try:
        parts = urlsplit(url)
    except ValueError:  # malformed IPv6 literal
        return None
    if not parts.scheme or not parts.netloc:
        return None
    return parts.scheme.lower(), parts.netloc.lower()


def _probe_error(exc: Exception) -> str:
    """A short message for the form; the key is never part of an exception."""
    return f"{type(exc).__name__}: {exc}"[:200]


def _probe_get(
    target: str, headers: dict[str, str]
) -> tuple[Any, dict[str, Any] | None]:
    """``GET`` with same-origin redirects only; ``(response, None)`` or an error.

    Redirects are not followed automatically: a 3xx is followed only when it
    stays on the configured host, because the probe must not become a request to
    a host the operator never named.
    """
    origin = _origin(target)
    for _ in range(_MAX_PROBE_REDIRECTS + 1):
        try:
            response = PROBE_SESSION.get(
                target,
                headers=headers,
                timeout=_PROBE_TIMEOUT,
                allow_redirects=False,
            )
        except requests.exceptions.RequestException as exc:
            return None, {"ok": False, "error": _probe_error(exc)}
        location = response.headers.get("Location")
        if response.status_code in _PROBE_REDIRECTS and location:
            following = urljoin(target, location)
            if origin is None or _origin(following) != origin:
                return None, {
                    "ok": False,
                    "error": "Jellyfin redirected to another host",
                }
            target = following
            continue
        return response, None
    return None, {"ok": False, "error": "Jellyfin redirected too many times"}


def _jellyfin_probe(url: str, api_key: str) -> dict[str, Any]:
    """Probe ``GET /Items``; a result dict, never an exception.

    The probe asks the endpoint a run actually uses, with the same auth header,
    so "Connected" means "a run would get the library". ``/System/Info`` is not
    an option: it is the admin endpoint on some servers and answers 401/403 for
    a perfectly valid key that belongs to a regular library user, which made the
    form reject keys that work. ``/System/Info/Public`` needs no key at all and
    so can never prove authentication; it is read afterwards, best-effort, only
    for the display name and version, and its failure does not fail the probe.

    Redirects are not followed automatically: a 3xx is followed only when it
    stays on the configured host, because the probe must not become a request to
    a host the operator never named. The API key travels in the auth header and
    never appears in an error message.
    """
    base = url.rstrip("/")
    if not base:
        return {"ok": False, "error": "Jellyfin URL is not configured"}
    problem = settings.validate({"jellyfin_url": base}).get("jellyfin_url")
    if problem:
        return {"ok": False, "error": f"Jellyfin URL {problem}"}

    headers = {
        "Authorization": f'MediaBrowser Token="{api_key}"',
        "accept": "application/json",
    }
    response, error = _probe_get(f"{base}/Items?Limit=1", headers)
    if error is not None:
        return error

    if response.status_code in (401, 403):
        return {
            "ok": False,
            "error": f"Jellyfin rejected the API key (HTTP {response.status_code})",
        }
    if response.status_code != 200:
        return {"ok": False, "error": f"Jellyfin returned HTTP {response.status_code}"}
    try:
        library = response.json()
    except ValueError:
        return {"ok": False, "error": "Jellyfin returned a non-JSON response"}
    if not isinstance(library, dict):
        return {"ok": False, "error": "Jellyfin returned an unexpected response"}

    name, version = "Jellyfin", ""
    public, _ = _probe_get(f"{base}/System/Info/Public", {"accept": "application/json"})
    if public is not None and public.status_code == 200:
        try:
            info = public.json()
        except ValueError:
            info = None
        if isinstance(info, dict):
            server_name = info.get("ServerName")
            server_version = info.get("Version")
            if isinstance(server_name, str) and server_name:
                name = server_name
            if isinstance(server_version, str) and server_version:
                version = server_version
    return {"ok": True, "name": name, "version": version}


def _public_base_url() -> str:
    """``PUBLIC_API_URL`` when it is a usable ``http(s)`` base, else ``""``.

    ``urlsplit`` is not total: an unbalanced IPv6 bracket (``https://[::1``)
    raises ``ValueError``, and a value with no scheme or host describes no address
    at all. A bad environment value is a display bug, so it is ignored here and
    every caller falls back to the request itself instead of dropping the
    connection on a 500.
    """
    value = config.PUBLIC_API_URL
    if not value:
        return ""
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return ""
    return value.rstrip("/")


def _request_scheme(forwarded_proto: str | None) -> str:
    """The scheme the info page should print.

    ``PUBLIC_API_URL`` names the deployment's real address, so its scheme wins.
    Behind a TLS-terminating proxy the next best answer is ``X-Forwarded-Proto``,
    and only the two values that header is specified to carry are trusted; a
    missing or unexpected value keeps the plain-HTTP default.
    """
    public = _public_base_url()
    if public:
        # Already parsed and checked in ``_public_base_url``: one of http/https.
        return urlsplit(public).scheme.lower()
    forwarded = (forwarded_proto or "").strip().lower()
    if forwarded in ("http", "https"):
        return forwarded
    return "http"


def _public_api_url(host: str, scheme: str) -> str:
    """``PUBLIC_API_URL`` when set, else this Host with ``API_PORT``.

    The GUI and the API normally listen on different ports, so the request's own
    port is replaced rather than reused. With no ``API_PORT`` the API is off and
    only ``PUBLIC_API_URL`` can describe it; the Host is then the best answer.
    """
    public = _public_base_url()
    if public:
        return public
    api_port = _port_number(config.API_PORT)
    base = host if api_port is None else _strip_port(host)
    if not base:
        return ""
    authority = base if api_port is None else f"{base}:{api_port}"
    return f"{scheme}://{authority}"


def _curl_example(base: str, endpoint: str, *, post: bool = False) -> str:
    method = "-X POST " if post else ""
    return f'curl -s {method}-H "X-API-Token: {_MASKED_TOKEN}" {base}{endpoint}'


def _endpoint_catalog(base: str) -> list[dict[str, Any]]:
    """The public API, one machine-readable row per endpoint, in a fixed order.

    ``base`` is the address ``_public_api_url`` resolved for this request, so a
    deployment behind a proxy publishes the same URLs the existing
    ``curl_examples`` already do - and, when ``API_PORT`` is unset, the GUI host
    still yields a coherent (if not reachable) example rather than a missing key.

    ``/health`` is the exception: it answers loopback requests only, so pointing
    its example at the public base would describe a call that gets a 403. It
    carries the ``API_PORT`` placeholder the reader fills in instead.

    The rate-limit figures in the summaries are read from ``settings.current()``
    - the live snapshot a request is served with - and never from ``config``,
    which only seeds the row: an operator who lowered a limit in the GUI must see
    the number the API actually enforces.

    ``Any`` is the JSON value type: every row is a flat ``str | bool`` mapping the
    SPA prints as-is, and a typed structure would only be a second schema to keep
    in step with ``app/api.py``.
    """
    cfg = settings.current()
    status_limit = f"{cfg.api_status_rate_limit} requests/min per client"
    return [
        {
            "method": "GET",
            "path": "/health",
            "summary": "Docker healthcheck; loopback only",
            "auth": "none (loopback only)",
            "rate_limited": False,
            "example": f"curl -s http://127.0.0.1:{_API_PORT_PLACEHOLDER}/health",
        },
        {
            "method": "GET",
            "path": "/status",
            "summary": f"Last run summary, per type, with progress; {status_limit}",
            "auth": "token",
            "rate_limited": True,
            "example": _curl_example(base, "/status"),
        },
        {
            "method": "GET",
            "path": "/metrics",
            "summary": f"Prometheus text exposition; {status_limit}",
            "auth": "token",
            "rate_limited": True,
            "example": _curl_example(base, "/metrics"),
        },
        {
            "method": "POST",
            "path": "/refresh",
            "summary": (
                "Trigger an ETag-based update; 202 when accepted, 202 already "
                f"running; {cfg.api_rate_limit} requests/min per client, "
                f"{cfg.api_global_refresh_limit} requests/min in total"
            ),
            "auth": "token",
            "rate_limited": True,
            "example": _curl_example(base, "/refresh", post=True),
        },
    ]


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


def _origin_allowed(origin: str | None, host: str | None) -> bool:
    """True when ``Origin`` is the GUI's own origin or a configured dev one.

    A missing Origin (curl, server-side clients) is accepted: the custom
    ``X-Requested-With`` header is already required, and a browser cannot add
    that header to a cross-origin form or image request.
    """
    if not origin:
        return True
    if not host:
        return False
    try:
        parts = urlsplit(origin.strip())
    except ValueError:  # malformed IPv6 literal / URL
        return False
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return False
    own = host.strip().lower()
    if parts.netloc.lower() == own:
        return True
    for raw in config.GUI_DEV_ORIGIN.split(","):
        try:
            dev = urlsplit(raw.strip().lower().rstrip("/"))
        except ValueError:
            continue
        if (
            dev.scheme
            and dev.netloc
            and (dev.scheme, dev.netloc)
            == (
                parts.scheme,
                parts.netloc.lower(),
            )
        ):
            return True
    return False


def _retry_item_id(path: str) -> str | None:
    """``/api/items/<id>/refresh`` -> ``<id>``; anything else -> ``None``."""
    if not path.startswith(_RETRY_PREFIX) or not path.endswith(_RETRY_SUFFIX):
        return None
    raw = path[len(_RETRY_PREFIX) : -len(_RETRY_SUFFIX)]
    if not raw or "/" in raw:
        return None
    return unquote(raw)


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


class _PreviewQueryError(ValueError):
    """A preview query value that names no valid option; the route answers 400."""

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(name)


def _query_flag(query: dict[str, list[str]], name: str, default: bool) -> bool:
    """``1/0`` or ``true/false``; absent or empty keeps the stored value."""
    raw = (query.get(name) or [""])[0].strip().lower()
    if not raw:
        return default
    if raw in _FLAG_TRUE:
        return True
    if raw in _FLAG_FALSE:
        return False
    raise _PreviewQueryError(name)


def _preview_options(query: dict[str, list[str]]) -> PosterOptions:
    """The option set a poster preview asks for: the query over the settings.

    A key that is absent or empty keeps the stored value, so the console can send
    its whole form while anything it left alone still comes from the row. The two
    closed sets are rejected here rather than inside ``PosterOptions``: the route
    answers 400 for a value a client invented, and a 500 is not one of the
    documented answers.
    """
    base = settings.current().poster_options()
    lang = (query.get("lang") or [""])[0].strip() or base.lang
    source = (query.get("rs") or [""])[0].strip() or base.rating_source
    if lang not in posters.LANGUAGES:
        raise _PreviewQueryError("lang")
    if source not in posters.RATING_SOURCES:
        raise _PreviewQueryError("rs")
    return PosterOptions(
        lang=lang,
        trend_tags=_query_flag(query, "trend", base.trend_tags),
        quality_tags=_query_flag(query, "quality", base.quality_tags),
        show_genre=_query_flag(query, "genre", base.show_genre),
        show_rating=_query_flag(query, "rating", base.show_rating),
        age_rating=_query_flag(query, "age", base.age_rating),
        rating_source=source,
    )


def _image_content_type(upstream: str | None) -> str:
    """The upstream type when it is a raster image, else btttr's default.

    Echoing an arbitrary ``Content-Type`` would put an upstream-controlled string
    into a response header, and ``image/svg+xml`` is worse than unhelpful: it is a
    document that can carry script, served here from the console's own origin. A
    declared parameter (``image/png; charset=binary``) is dropped, and anything
    outside the allowlist becomes ``image/webp`` - a browser then shows a broken
    image, never executes it.
    """
    value = (upstream or "").split(";", 1)[0].strip().lower()
    return value if value in _IMAGE_TYPES else "image/webp"


class _PreviewBodyError(Exception):
    """The upstream body passed the byte cap or the wall-clock deadline."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class _PreviewError(Exception):
    """An upstream answer a route turns into ``status`` and that message."""

    def __init__(self, status: int, message: str) -> None:
        self.status = status
        self.message = message
        super().__init__(message)


def _read_preview_body(response: requests.Response, deadline_at: float) -> bytes:
    """Read a streamed preview body under a byte cap and a wall-clock deadline.

    ``iter_content`` is what makes the cap real: a GET without ``stream=True``
    (and ``response.content``) materialises the whole body first, so a size check
    afterwards would bound the cache and not the process. The deadline is checked
    per chunk because a per-read timeout starts again on every byte.
    """
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_content(_PREVIEW_CHUNK):
        if not chunk:
            continue
        total += len(chunk)
        if total > _PREVIEW_MAX_BODY:
            raise _PreviewBodyError("is too large")
        if time.monotonic() >= deadline_at:
            raise _PreviewBodyError("took too long")
        chunks.append(chunk)
    return b"".join(chunks)


def _fetch_preview(
    url: str,
    headers: dict[str, str],
    *,
    service: str,
    missing: str,
) -> tuple[str, bytes]:
    """GET one preview image: ``(content_type, body)`` or ``_PreviewError``.

    The response is streamed and always closed, so an abandoned body does not
    leak a socket. Only the transport and the limits live here; the two routes
    differ in their cache key and in the words of the message.

    A slot is taken before the request goes out and given back in the same
    ``finally`` that closes the response. That bound is what keeps a page of
    covers from becoming one socket per thumbnail: nine requests would otherwise
    queue inside urllib3, past the pool, for as long as the slowest upstream
    takes. A request that finds every slot busy for ``_PREVIEW_SLOT_TIMEOUT`` is
    answered 503 at once - the console retries that one image, and the handler
    thread is free for the next one.
    """
    deadline_at = time.monotonic() + _PREVIEW_DEADLINE
    if not _PREVIEW_SLOTS.acquire(timeout=_PREVIEW_SLOT_TIMEOUT):
        raise _PreviewError(503, f"{service} is busy")
    try:
        try:
            response = PREVIEW_SESSION.get(
                url,
                headers=headers,
                timeout=_PREVIEW_TIMEOUT,
                allow_redirects=False,
                stream=True,
            )
        except requests.exceptions.Timeout:
            raise _PreviewError(502, f"{service} timed out") from None
        except requests.exceptions.RequestException:
            raise _PreviewError(502, f"{service} unreachable") from None
        try:
            if response.status_code == 404:
                raise _PreviewError(404, missing)
            if response.status_code != 200:
                raise _PreviewError(
                    502, f"{service} returned HTTP {response.status_code}"
                )
            content_type = _image_content_type(response.headers.get("Content-Type"))
            try:
                body = _read_preview_body(response, deadline_at)
            except _PreviewBodyError as exc:
                raise _PreviewError(502, f"{service} response {exc.reason}") from None
        except requests.exceptions.RequestException:
            # A broken or stalled body arrives as a transport error mid-stream.
            raise _PreviewError(502, f"{service} unreachable") from None
        finally:
            response.close()
        return content_type, body
    finally:
        _PREVIEW_SLOTS.release()


class PreviewCache:
    """Bounded in-memory cache for proxied preview bytes.

    Keyed by whatever names the image exactly - ``(imdb_id, options_hash)`` for
    btttr, ``(item_id, revision)`` for Jellyfin - so a settings change cannot be
    served from an entry an older configuration filled. Entries expire after
    ``ttl`` seconds; the oldest insertion is dropped when ``max_entries`` or
    ``max_bytes`` is reached, because a preview is cheap to refetch and neither
    the count nor the byte total may grow without a bound. Recency bookkeeping
    would only add state to get wrong.
    """

    def __init__(
        self,
        ttl: float = _PREVIEW_TTL,
        max_entries: int = _PREVIEW_CACHE_SIZE,
        max_bytes: int = _PREVIEW_CACHE_BYTES,
    ) -> None:
        self._ttl = ttl
        self._max = max_entries
        self._max_bytes = max_bytes
        self._lock = threading.Lock()
        self._entries: dict[tuple[Any, ...], tuple[float, str, bytes]] = {}
        self._total = 0

    def get(self, key: tuple[Any, ...]) -> tuple[str, bytes] | None:
        """``(content_type, body)`` while the entry is fresh, else ``None``."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            stored_at, content_type, body = entry
            if time.monotonic() - stored_at >= self._ttl:
                del self._entries[key]
                self._total -= len(body)
                return None
            return content_type, body

    def put(self, key: tuple[Any, ...], content_type: str, body: bytes) -> None:
        if len(body) > _PREVIEW_MAX_BODY or len(body) > self._max_bytes:
            # One body that cannot fit is not stored at all: keeping it would
            # break the budget it was supposed to respect.
            return
        with self._lock:
            if key in self._entries:
                # A refresh re-inserts, which also moves the entry to the back
                # of the queue: a body we just fetched is the last to evict.
                self._total -= len(self._entries.pop(key)[2])
            while self._entries and (
                len(self._entries) >= self._max
                or self._total + len(body) > self._max_bytes
            ):
                entry = self._entries.pop(next(iter(self._entries)))
                self._total -= len(entry[2])
            self._entries[key] = (time.monotonic(), content_type, body)
            self._total += len(body)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._total = 0

    def clear_kind(self, kind: str) -> None:
        """Drop every entry of one kind, keeping the others.

        The Jellyfin covers are keyed by the settings revision, which a run does
        not bump: without this, a poster the run just uploaded would be served
        from the cache until its TTL expired. The btttr previews are keyed by the
        options hash alone and are cheap to keep.
        """
        with self._lock:
            for key in [key for key in self._entries if key[0] == kind]:
                self._total -= len(self._entries.pop(key)[2])


# Process-wide: the console polls a handful of images, and the cache is what
# keeps a settings preview from hitting btttr.cc on every keystroke.
PREVIEW_CACHE = PreviewCache()


def _connect_read_only(path: str) -> sqlite3.Connection:
    """Open an existing database for reading; never create a missing file."""
    quoted = quote(str(path), safe="/:")
    return sqlite3.connect(f"file:{quoted}?mode=ro", uri=True, timeout=5)


def _item_state(path: str, item_id: str) -> str:
    """``known`` / ``absent`` / ``unavailable`` for a retry target.

    This is the synchronous 404 check: the SPA only offers Retry for rows it
    read from ``/api/items``. The item's *data* still comes from Jellyfin in
    ``main.retry_item``; this only decides whether the id is worth queueing.
    A read error is distinct from absence, so the route can keep answering
    ``503 database unavailable`` instead of lying with a 404.
    """
    try:
        conn = _connect_read_only(path)
    except sqlite3.Error:
        return "unavailable"
    try:
        row = conn.execute(
            "SELECT 1 FROM posters WHERE item_id = ?", (item_id,)
        ).fetchone()
    except sqlite3.Error:
        return "unavailable"
    finally:
        conn.close()
    return "known" if row is not None else "absent"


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


def _request_target(raw: str) -> tuple[str, dict[str, list[str]]]:
    """The ``(path, query)`` of a request target, never raising.

    ``urlsplit`` is not total: a target starting with ``//`` is parsed as an
    authority, and an unbalanced bracket there (``//[abc``) raises ``ValueError``.
    The request line is attacker-controlled, so that must become the 404 a path we
    do not serve deserves - not an exception that kills the handler thread and
    drops the connection without an answer.
    """
    try:
        parts = urlsplit(raw)
    except ValueError:
        return "", {}
    return parts.path, parse_qs(parts.query)


class GuiHandler(http.server.BaseHTTPRequestHandler):
    server_version = "BetterPostersGUI/1.0"
    # No interpreter version in the Server header: the console is an appliance,
    # and "what Python is this" is a free fingerprinting hint for nobody's
    # benefit.
    sys_version = ""
    # A peer that opens a socket and sends a partial request line cannot pin a
    # handler thread for ever (``StreamRequestHandler.setup`` applies this).
    timeout = 10

    @property
    def deps(self) -> GuiDeps:
        return self.server.deps

    def log_message(self, fmt: str, *args: Any) -> None:
        # The GUI polls every couple of seconds. An access line per request
        # would feed itself back into the log buffer (the stderr tee files it
        # as ERROR) and turn the log view into noise.
        return

    def _send_security_headers(
        self, extra_headers: dict[str, str] | None = None
    ) -> None:
        """Emit the console's browser-defence headers, the caller winning.

        A caller may carry a stricter value (the preview route sends
        ``default-src 'none'``); merging keeps each header on the wire once.
        """
        headers = dict(_SECURITY_HEADERS)
        headers.update(extra_headers or {})
        for name, value in headers.items():
            self.send_header(name, value)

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
        self._send_security_headers(extra_headers)
        self.end_headers()
        self.wfile.write(body)

    def _send_empty(self, code: int) -> None:
        """A bodiless response (204); a 204 must not carry a JSON payload."""
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self._send_security_headers()
        self.end_headers()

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
            extra_headers={
                "Allow": _allowed_methods(_request_target(self.path)[0]),
                "Connection": "close",
            },
        )

    def _is_loopback(self) -> bool:
        # Thin wrapper so a test can override the predicate per handler; the
        # rule itself lives in app/net.py, shared with the API.
        return is_loopback(self.client_address[0])

    def _handle_health(self) -> None:
        """Docker healthcheck: same shape as the API's ``/health``.

        Runs before the Host allowlist, like the API's route, so an unusual
        ``GUI_ALLOWED_HOSTS`` cannot make the container look unhealthy. The
        answer carries no data and is loopback-only, so there is nothing for a
        rebound Host header to reach.
        """
        if self._is_loopback():
            self._send(
                200,
                {
                    "status": "ok",
                    "uptime_seconds": max(
                        0, int(time.monotonic() - self.deps.start_time)
                    ),
                },
            )
        else:
            self._send(403, {"error": "healthcheck is loopback only"})

    def do_GET(self) -> None:
        path, query = _request_target(self.path)
        if path == "/health":
            self._handle_health()
        elif not self._guard():
            return
        elif path == "/api/status":
            self._handle_status()
        elif path == "/api/items":
            self._handle_items(query)
        elif path == "/api/logs":
            self._handle_logs(query)
        elif path == "/api/settings":
            self._handle_settings()
        elif path == "/api/tokens":
            self._handle_tokens_list()
        elif path == "/api/info":
            self._handle_info()
        elif path == "/api/backups":
            self._handle_backups_list()
        elif _backup_name(path) is not None:
            self._handle_backup_download(path)
        elif path.startswith("/api/preview/"):
            self._handle_preview(path, query)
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
        window = self.deps.log_buffer.since(after_id=after, level=level)
        self._send(
            200,
            {
                "entries": window.entries,
                # derived from dropped/limited, kept because the SPA reads it
                "truncated": window.truncated,
                "dropped": window.dropped,
                "limited": window.limited,
                # ids restart at 1 per process; the SPA compares this first
                "epoch": self.deps.log_buffer.epoch,
                "next_after": window.entries[-1]["id"] if window.entries else after,
                "oldest_id": self.deps.log_buffer.oldest_id,
            },
        )

    def _handle_settings(self) -> None:
        self._send(200, settings_snapshot())

    def _handle_settings_patch(self) -> None:
        """Partial update; a rejected patch writes nothing and returns 422."""
        if not self._mutation_guard():
            return
        payload = self._read_json()
        if payload is None:
            return
        try:
            conn = _connect_write(self.deps.db_path)
        except sqlite3.Error:
            self._send(503, {"error": "database unavailable"})
            return
        try:
            settings.save(payload, conn)
        except settings.SettingsError as exc:
            self._send(422, {"errors": exc.errors})
            return
        except sqlite3.Error:
            logger.exception("Could not store the settings")
            self._send(503, {"error": "database unavailable"})
            return
        finally:
            conn.close()
        self._send(200, settings_snapshot())

    def _handle_test_jellyfin(self) -> None:
        """Probe the URL/key in the body, or the stored pair; always 200."""
        if not self._mutation_guard():
            return
        payload = self._read_json()
        if payload is None:
            return
        stored = settings.current()
        url = payload.get("url") or stored.jellyfin_url
        api_key = payload.get("api_key") or stored.jellyfin_api_key
        if not isinstance(url, str):
            self._send(200, {"ok": False, "error": "url must be text"})
            return
        if not isinstance(api_key, str):
            self._send(200, {"ok": False, "error": "api_key must be text"})
            return
        # The same rule the settings form enforces, applied here as well: a key
        # seeded from the environment bypasses ``save()``, and ``requests`` puts
        # the header value into ``InvalidHeader``'s message - which this route
        # would hand straight back to the browser and into the log.
        key_problem = settings.validate({_KEY_FIELD: api_key}).get(_KEY_FIELD)
        if key_problem:
            self._send(200, {"ok": False, "error": f"Jellyfin API key {key_problem}"})
            return
        self._send(200, _jellyfin_probe(url.strip(), api_key))

    def _handle_tokens_list(self) -> None:
        try:
            conn = _connect_read_only(self.deps.db_path)
        except sqlite3.Error:
            self._send(503, {"error": "database unavailable"})
            return
        try:
            rows = tokens.list_tokens(conn)
        except sqlite3.Error:
            self._send(503, {"error": "database unavailable"})
            return
        finally:
            conn.close()
        self._send(200, rows)

    def _handle_token_create(self) -> None:
        if not self._mutation_guard():
            return
        payload = self._read_json()
        if payload is None:
            return
        name = payload.get("name")
        problem = _token_name_error(name)
        if problem is not None:
            self._send(422, {"errors": {"name": problem}})
            return
        try:
            conn = _connect_write(self.deps.db_path)
        except sqlite3.Error:
            self._send(503, {"error": "database unavailable"})
            return
        try:
            row, plaintext = tokens.create(conn, name.strip())
        except sqlite3.Error:
            logger.exception("Could not create an API token")
            self._send(503, {"error": "database unavailable"})
            return
        finally:
            conn.close()
        # The only response that ever carries the plaintext.
        self._send(201, {**row, "token": plaintext})

    def _handle_token_revoke(self, token_id: str) -> None:
        if not self._mutation_guard():
            return
        self._discard_body()
        try:
            conn = _connect_write(self.deps.db_path)
        except sqlite3.Error:
            self._send(503, {"error": "database unavailable"})
            return
        try:
            revoked = tokens.revoke(token_id, conn)
        except sqlite3.Error:
            logger.exception("Could not revoke API token %s", token_id)
            self._send(503, {"error": "database unavailable"})
            return
        finally:
            conn.close()
        if not revoked:
            # Unknown id, or a token that was already revoked: the request did
            # not change anything, and saying 204 would claim it did.
            self._send(404, {"error": "token not found"})
            return
        self._send_empty(204)

    def _handle_info(self) -> None:
        """The public addresses to copy, plus whether the API is running at all.

        ``api_enabled`` repeats the test ``main.py`` uses to load ``api.py``: the
        API exists only when ``API_PORT`` is set. Without it the addresses and
        examples below would describe an endpoint nothing listens on, so the SPA
        shows the "set API_PORT" hint instead of printing them.

        ``endpoints`` is the machine-readable catalog behind that same address:
        the SPA lists every route with its auth and rate-limit facts, and it is
        returned whether or not the API is enabled, because the decision to show
        or hide it belongs to the console, not to this handler.
        """
        host = self.headers.get("Host") or ""
        scheme = _request_scheme(self.headers.get("X-Forwarded-Proto"))
        api_url = _public_api_url(host, scheme)
        self._send(
            200,
            {
                "api_enabled": bool(config.API_PORT),
                "public_api_url": api_url,
                "gui_url": f"{scheme}://{host}" if host else "",
                "gui_version": _gui_version(self.deps.dist_dir),
                "uptime_seconds": max(0, int(time.monotonic() - self.deps.start_time)),
                "curl_examples": {
                    "status": _curl_example(api_url, "/status"),
                    "metrics": _curl_example(api_url, "/metrics"),
                    "refresh": _curl_example(api_url, "/refresh", post=True),
                },
                "endpoints": _endpoint_catalog(api_url),
            },
        )

    def _handle_backup_create(self) -> None:
        """Snapshot the database; 201 with the new row, or the reason it failed.

        The backup module owns the disk: this route only maps its typed
        failures to a status, because a full volume has to be told apart from a
        database that cannot be read.
        """
        if not self._mutation_guard():
            return
        self._discard_body()
        try:
            name = backup.create(self.deps.db_path)
        except FileNotFoundError:
            self._send(503, {"error": "database unavailable"})
            return
        except backup.DiskFullError:
            logger.error("Could not create a database snapshot: the disk is full")
            self._send(507, {"error": "not enough disk space for a backup"})
            return
        except backup.CollisionError as exc:
            logger.info("No snapshot created: %s", exc)
            self._send(409, {"error": "a backup from this second already exists"})
            return
        except backup.BackupError:
            logger.exception("Could not create a database snapshot")
            self._send(500, {"error": "could not write the backup"})
            return
        self._send(201, backup.describe(name, self.deps.db_path))

    def _handle_backups_list(self) -> None:
        try:
            rows = backup.list_backups(self.deps.db_path)
        except OSError:
            logger.warning("The backup directory is unavailable", exc_info=True)
            self._send(503, {"error": "backup directory unavailable"})
            return
        self._send(200, rows)

    def _handle_backup_download(self, path: str) -> None:
        """Serve one snapshot as a download; a bad or escaping name is a 400."""
        name = _backup_name(path) or ""
        try:
            target = backup.path_for(name, self.deps.db_path)
        except ValueError:
            self._send(400, {"error": "invalid backup name"})
            return
        if not target.is_file():
            self._send(404, {"error": "backup not found"})
            return
        self._send_backup_file(target, name)

    def _send_backup_file(self, path: Path, name: str) -> None:
        """Stream a snapshot with an attachment disposition.

        ``name`` has already passed the pattern, so it can go into the header
        as-is: it holds no quote, separator or newline. The body is copied in
        chunks so a large database is never held in memory beside the copy the
        client is receiving.
        """
        try:
            size = path.stat().st_size
            handle = path.open("rb")
        except OSError:
            logger.warning("Could not open the snapshot %s", name, exc_info=True)
            self._send(503, {"error": "backup unavailable"})
            return
        with handle:
            logger.info("Sending snapshot %s", name)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.send_header("Cache-Control", "no-store")
            self._send_security_headers()
            self.end_headers()
            try:
                shutil.copyfileobj(handle, self.wfile, _DOWNLOAD_CHUNK)
            except OSError:
                # The client went away mid-download; the response line is
                # already sent, so there is nothing left to report.
                logger.warning("The client aborted the download of %s", name)
                self.close_connection = True

    def _send_preview(self, content_type: str, body: bytes) -> None:
        """A proxied image: the upstream type, but never a cached one.

        ``default-src 'none'`` means that even if a type slipped past the raster
        allowlist, the document could load and execute nothing.
        """
        self._send_bytes(
            200,
            body,
            content_type,
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'",
            },
        )

    def _handle_preview(self, path: str, query: dict[str, list[str]]) -> None:
        """Dispatch ``/api/preview/<kind>/<id>``; an unknown kind is a plain 404."""
        if path.startswith(_POSTER_PREVIEW_PREFIX):
            self._handle_poster_preview(
                unquote(path[len(_POSTER_PREVIEW_PREFIX) :]), query
            )
        elif path.startswith(_JELLYFIN_PREVIEW_PREFIX):
            self._handle_jellyfin_preview(
                unquote(path[len(_JELLYFIN_PREVIEW_PREFIX) :])
            )
        else:
            self._send(404, {"error": "not found"})

    def _handle_poster_preview(self, imdb_id: str, query: dict[str, list[str]]) -> None:
        """Proxy the btttr.cc poster for one id under the requested options.

        Only ``btttr.cc`` is ever contacted: ``posters.poster_url`` writes the
        host, and the id is shape-checked before it is encoded into the path. A
        redirect is not followed - a 3xx is just a non-200 upstream - so the route
        cannot be steered anywhere else. The body is streamed under a byte cap and
        a wall-clock deadline (see ``_fetch_preview``).
        """
        if not _IMDB_ID.fullmatch(imdb_id):
            self._send(400, {"error": "invalid imdb id"})
            return
        try:
            opts = _preview_options(query)
        except _PreviewQueryError as exc:
            self._send(400, {"error": f"invalid query parameter: {exc.name}"})
            return

        key = ("poster", imdb_id, posters.options_hash(opts))
        cached = PREVIEW_CACHE.get(key)
        if cached is not None:
            self._send_preview(*cached)
            return

        try:
            content_type, body = _fetch_preview(
                posters.poster_url(imdb_id, opts),
                {},
                service="poster service",
                missing="poster not found",
            )
        except _PreviewError as exc:
            self._send(exc.status, {"error": exc.message})
            return
        PREVIEW_CACHE.put(key, content_type, body)
        self._send_preview(content_type, body)

    def _handle_jellyfin_preview(self, item_id: str) -> None:
        """Proxy one Jellyfin cover with the stored key.

        The URL is built from the configured base and a shape-checked id, so no
        request can name another host and there is no URL parameter to abuse. The
        cache key carries the settings revision, so saving a new address, key or
        anything else drops every cover cached before it (the key itself is never
        logged or returned). The body is streamed under the same caps as the
        poster route.
        """
        if not _ITEM_ID.fullmatch(item_id):
            self._send(400, {"error": "invalid item id"})
            return
        cfg = settings.current()
        base = cfg.jellyfin_url.rstrip("/")
        origin = _origin(base)
        if origin is None or origin[0] not in ("http", "https"):
            self._send(502, {"error": "Jellyfin is not configured"})
            return

        key = ("jellyfin", item_id, cfg.revision)
        cached = PREVIEW_CACHE.get(key)
        if cached is not None:
            self._send_preview(*cached)
            return

        try:
            content_type, body = _fetch_preview(
                f"{base}/Items/{item_id}/Images/Primary",
                {"Authorization": f'MediaBrowser Token="{cfg.jellyfin_api_key}"'},
                service="Jellyfin",
                missing="cover not found",
            )
        except _PreviewError as exc:
            self._send(exc.status, {"error": exc.message})
            return
        PREVIEW_CACHE.put(key, content_type, body)
        self._send_preview(content_type, body)

    def _mutation_guard(self) -> bool:
        """Host allowlist, then the CSRF header, then a same-origin check."""
        if not self._guard():
            return False
        if self.headers.get(_MUTATION_HEADER) != _MUTATION_VALUE:
            self._discard_body()
            self._send(400, {"error": "missing X-Requested-With header"})
            return False
        if not _origin_allowed(self.headers.get("Origin"), self.headers.get("Host")):
            self._discard_body()
            self._send(403, {"error": "cross-origin request rejected"})
            return False
        return True

    def _content_length(self) -> int:
        try:
            return max(0, int(self.headers.get("Content-Length") or 0))
        except ValueError:
            return 0

    def _discard_body(self) -> None:
        """Drain a rejected request's body so the connection stays usable."""
        length = self._content_length()
        if 0 < length <= _MAX_BODY:
            self.rfile.read(length)
        elif length:
            self.close_connection = True

    def _read_json(self) -> dict[str, Any] | None:
        """A JSON object body; ``{}`` when absent. Sends the error itself."""
        length = self._content_length()
        if length == 0:
            return {}
        if length > _MAX_BODY:
            self.close_connection = True
            self._send(413, {"error": "request body too large"})
            return None
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send(400, {"error": "invalid JSON"})
            return None
        if not isinstance(payload, dict):
            self._send(400, {"error": "expected a JSON object"})
            return None
        return payload

    def _handle_run(self) -> None:
        if not self._mutation_guard():
            return
        payload = self._read_json()
        if payload is None:
            return
        if self.deps.run_once is None or self.deps.sync_lock is None:
            self._send(503, {"error": "run not available"})
            return
        force = payload.get("force") is True
        lock = self.deps.sync_lock
        if not lock.acquire(blocking=False):
            self._send(202, {"status": "already running"})
            return

        def worker() -> None:
            try:
                self.deps.run_once(force=force, reason="gui")
            finally:
                lock.release()

        try:
            threading.Thread(target=worker, daemon=True).start()
        except Exception:
            logger.exception("Could not start the run worker")
            lock.release()
            self._send(503, {"error": "could not start run"})
            return
        self._send(202, {"status": "refresh started"})

    def _send_retry_result(self, result: Any) -> None:
        """Map ``main.retry_item``'s result dict to an HTTP response."""
        status = result.get("status") if isinstance(result, dict) else None
        if status == "not_found":
            self._send(404, {"error": "item not found"})
        elif status in ("updated", "skipped"):
            self._send(202, {"status": "retry started"})
        else:
            reason = result.get("error") if isinstance(result, dict) else None
            self._send(502, {"error": reason or "retry failed"})

    def _handle_retry(self, item_id: str) -> None:
        if not self._mutation_guard():
            return
        self._discard_body()
        if self.deps.retry_item is None or self.deps.sync_lock is None:
            self._send(503, {"error": "retry not available"})
            return

        # The busy check must happen before the worker starts: once it is
        # answering 202, a failure can only be observed through /api/status.
        lock = self.deps.sync_lock
        if not lock.acquire(blocking=False):
            self._send(409, {"error": "run in progress"})
            return
        state = _item_state(self.deps.db_path, item_id)
        if state == "unavailable":
            lock.release()
            self._send(503, {"error": "database unavailable"})
            return
        if state == "absent":
            lock.release()
            self._send(404, {"error": "item not found"})
            return

        # Test seam only: production never sets retry_async=False.
        if not self.deps.retry_async:
            try:
                result = self.deps.retry_item(item_id, lock=lock, held=True)
            except Exception as exc:  # a bad upstream response must not kill the socket
                self._send(502, {"error": str(exc)[:200]})
                return
            finally:
                lock.release()
            self._send_retry_result(result)
            return

        def worker() -> None:
            try:
                result = self.deps.retry_item(item_id, lock=lock, held=True)
                if isinstance(result, dict) and result.get("status") == "error":
                    logger.warning(
                        "GUI retry for %s failed: %s", item_id, result.get("error")
                    )
            except Exception:  # pragma: no cover - retry_item handles its own
                logger.exception("GUI retry for %s crashed", item_id)
            finally:
                lock.release()

        try:
            threading.Thread(target=worker, daemon=True).start()
        except Exception:
            logger.exception("Could not start the retry worker")
            lock.release()
            self._send(503, {"error": "could not start retry"})
            return
        self._send(202, {"status": "retry started"})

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

    def do_POST(self) -> None:
        path = _request_target(self.path)[0]
        if path == "/api/run":
            self._handle_run()
            return
        if path == "/api/backup":
            self._handle_backup_create()
            return
        if path == "/api/settings/test-jellyfin":
            self._handle_test_jellyfin()
            return
        if path == "/api/tokens":
            self._handle_token_create()
            return
        item_id = _retry_item_id(path)
        if item_id is not None:
            self._handle_retry(item_id)
            return
        # every other POST keeps the read-only server's 405 + connection close
        self._method_not_allowed()

    def do_PATCH(self) -> None:
        if _request_target(self.path)[0] == "/api/settings":
            self._handle_settings_patch()
            return
        self._method_not_allowed()

    def do_DELETE(self) -> None:
        token_id = _token_id(_request_target(self.path)[0])
        if token_id is not None:
            self._handle_token_revoke(token_id)
            return
        self._method_not_allowed()

    do_PUT = do_OPTIONS = do_HEAD = do_TRACE = _method_not_allowed


class BoundedThreadingHTTPServer(http.server.ThreadingHTTPServer):
    """A threaded server that refuses connections beyond a fixed cap.

    Mirrors the API's server (``app/api.py``): ``ThreadingHTTPServer`` starts one
    thread per connection with no upper bound, so sockets that never finish a
    request would hold threads until the process is out of them. The semaphore is
    taken before the thread is spawned and released when the connection closes,
    so it counts connections; anything over the cap gets a ``503`` and is closed.
    """

    def __init__(self, *args, max_connections=_MAX_CONNECTIONS, **kwargs):
        super().__init__(*args, **kwargs)
        self.max_connections = max_connections
        self._slots = threading.Semaphore(max_connections)
        # ``id(request)`` of the sockets holding a slot: ``shutdown_request`` is
        # also reached for connections that never acquired one.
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


def start_gui_server(
    deps: GuiDeps,
    port: int | str | None = None,
    bind: str | None = None,
) -> BoundedThreadingHTTPServer:
    """Start the GUI handler on a daemon thread and print the listen line."""
    value = port if port is not None else config.GUI_PORT
    if value in (None, ""):
        raise ValueError("GUI port is not configured")
    address = bind or config.GUI_BIND
    server = BoundedThreadingHTTPServer((address, int(value)), GuiHandler)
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

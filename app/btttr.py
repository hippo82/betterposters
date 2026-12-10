"""btttr.cc poster source client.

The URL is built by :mod:`app.posters`, from the option set the caller passes;
one option set is one image, so the hash of those options is part of the per-run
cache key. Two languages of the same film are two requests, never one cached
response.
"""

import logging
import threading

import requests

from . import settings
from .posters import PosterOptions, options_hash, poster_url

# thread-local sessions so parallel checks each reuse their own connection pool
_tls = threading.local()

logger = logging.getLogger(__name__)

# per-run cache: (imdb_id, etag, options_hash) -> result, so a series and its
# seasons share one request (and a missing poster is reported once)
_cache = {}
_cache_lock = threading.Lock()
_key_locks = {}
_key_locks_lock = threading.Lock()


def clear_cache():
    """Drop cached responses; called at the start of each run."""
    with _cache_lock:
        _cache.clear()
    with _key_locks_lock:
        _key_locks.clear()


def _key_lock(key):
    with _key_locks_lock:
        lock = _key_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _key_locks[key] = lock
        return lock


def _session():
    s = getattr(_tls, "session", None)
    if s is None:
        s = requests.Session()
        _tls.session = s
    return s


def fetch_poster(imdb_id, etag=None, opts: PosterOptions | None = None):
    """Conditional GET from btttr.cc for the poster ``opts`` describe.

    Returns (status, bytes, new_etag):
      status 'unchanged' -> 304, the generated poster has not changed
      status 'changed'   -> 200 with new bytes and (possibly) a new ETag
      status 'error'     -> HTTP error or network failure

    ``opts`` defaults to the live settings, so a caller that has no snapshot
    (a one-off preview, a retry) still requests the configured poster.
    """
    options = opts if opts is not None else settings.current().poster_options()
    key = (imdb_id, etag, options_hash(options))
    with _cache_lock:
        if key in _cache:
            return _cache[key]
    # serialise concurrent requests for the same key (parallel ETag checks)
    with _key_lock(key):
        with _cache_lock:
            if key in _cache:
                return _cache[key]
        result = _fetch_poster(imdb_id, etag, options)
        with _cache_lock:
            _cache[key] = result
        return result


def _fetch_poster(imdb_id, etag, opts: PosterOptions):
    request_url = poster_url(imdb_id, opts)
    request_headers = {"If-None-Match": etag} if etag else {}
    try:
        response = _session().get(request_url, headers=request_headers, timeout=10)
    except requests.exceptions.RequestException as e:
        logger.error("btttr.cc request failed for %s: %s", imdb_id, e)
        return "error", None, None

    if response.status_code == 304:
        return "unchanged", None, etag
    if response.status_code == 200:
        return "changed", response.content, response.headers.get("ETag")
    if response.status_code == 404:
        logger.error(
            "btttr.cc has no poster for %s (HTTP 404): %s", imdb_id, request_url
        )
    else:
        logger.error(
            "btttr.cc returned HTTP %s for %s: %s",
            response.status_code,
            imdb_id,
            request_url,
        )
    return "error", None, None

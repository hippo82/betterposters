"""btttr.cc poster source client.

The URL is built by :mod:`app.posters`, from the option set the caller passes;
one option set is one image, so the hash of those options is part of the per-run
cache key. Two languages of the same film are two requests, never one cached
response.
"""

import logging
import threading
import time

import requests

from . import settings
from .posters import PosterOptions, options_hash, poster_url

# thread-local sessions so parallel checks each reuse their own connection pool
_tls = threading.local()

# A poster is rendered on demand at the source, so a first request for a large
# image can outlast the ten seconds the client used to allow.
REQUEST_TIMEOUT = 15
# Transport failures worth a second attempt: a slow source, a reset connection,
# or a body cut off mid-transfer. An HTTP status is never retried - it is an
# answer, and asking again returns the same one.
RETRIED_ERRORS = (
    requests.exceptions.Timeout,
    requests.exceptions.ConnectionError,
    requests.exceptions.ChunkedEncodingError,
)
# One pause before the single retry of a transport failure, in seconds.
RETRY_PAUSE = 1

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
      status 'missing'   -> 404, the source has no poster for this id at all
      status 'error'     -> any other HTTP error or a network failure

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


def _get(request_url, request_headers, imdb_id):
    """GET the poster, retrying a transport failure exactly once.

    Only a transport failure is retried (see :data:`RETRIED_ERRORS`): a timeout,
    a reset connection or a body dropped mid-transfer is usually a blip and
    costs one second. An HTTP status - a 404 included - is an answer, not a
    transport failure, so it is never retried. A second failure propagates to
    the caller, which maps it to ``error``.
    """
    try:
        return _session().get(
            request_url, headers=request_headers, timeout=REQUEST_TIMEOUT
        )
    except RETRIED_ERRORS as e:
        logger.warning("btttr.cc request for %s failed (%s), retrying once", imdb_id, e)
    time.sleep(RETRY_PAUSE)
    return _session().get(request_url, headers=request_headers, timeout=REQUEST_TIMEOUT)


def _fetch_poster(imdb_id, etag, opts: PosterOptions):
    request_url = poster_url(imdb_id, opts)
    request_headers = {"If-None-Match": etag} if etag else {}
    try:
        response = _get(request_url, request_headers, imdb_id)
    except requests.exceptions.RequestException as e:
        logger.error("btttr.cc request failed for %s: %s", imdb_id, e)
        return "error", None, None

    if response.status_code == 304:
        return "unchanged", None, etag
    if response.status_code == 200:
        return "changed", response.content, response.headers.get("ETag")
    if response.status_code == 404:
        # btttr.cc answers 302 to metahub for an id it has no generated poster
        # for, and metahub answers 404. That is a fact about the library, not a
        # fault: the item is skipped, so this is reported at WARNING.
        logger.warning(
            "btttr.cc has no poster for %s (HTTP 404, expected): %s",
            imdb_id,
            request_url,
        )
        return "missing", None, None
    logger.error(
        "btttr.cc returned HTTP %s for %s: %s",
        response.status_code,
        imdb_id,
        request_url,
    )
    return "error", None, None

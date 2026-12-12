"""
BetterPosters — Jellyfin poster updater from btttr.cc.

Instead of updating every poster on each run, it tracks state in a local
SQLite database (db.py). Only these items are updated:
  1. new items (not present in the database),
  2. items whose poster changed at the source (btttr.cc) — detected via the
     ETag of the generated poster (user ratings / community popularity),
  3. items whose poster was changed by Jellyfin itself.

Modules (app package):
  config.py    infrastructure from the environment (ports, paths, log level)
  settings.py  the stored configuration, read as one immutable snapshot
  posters.py   btttr.cc URL scheme and the option hash that invalidates it
  jellyfin.py  Jellyfin API client
  btttr.py     btttr.cc poster source (ETag conditional GET)
  db.py        SQLite persistence
  api.py       optional REST API (loaded only when API_PORT is set)

Usage:
  python main.py                 # update only new / changed / updated posters
  python main.py --force         # update ALL posters, ignoring the database
"""

import argparse
import fcntl
import logging
import os
import signal
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from typing import Any

from . import btttr, config, db, jellyfin, posters, settings

START_TIME = time.monotonic()
sync_lock = threading.Lock()
shutdown_event = threading.Event()
_lock_fd = None

logger = logging.getLogger(__name__)
_logging_configured = False

# Published as the reason of a run that could not start: the console shows it
# until a URL and an API key are stored.
UNCONFIGURED = "Jellyfin is not configured"
# The other two ways a run stops before the item loop. Each one is published as
# the result's ``error_reason``: no item failed, and the reason would otherwise
# die with the run, because the console renders ``progress.reason`` only while a
# run is in flight.
LIBRARY_UNREACHABLE = "Jellyfin library unreachable"
TAG_FETCH_FAILED = "Jellyfin tag fetch failed"
# The key is wrong, not the network: the operator has something to fix, and the
# generic "unreachable" would send them looking at the server instead.
AUTH_REJECTED = "Jellyfin rejected the API key"
# Recorded on the row of an item the source has no poster for. It is a skip, not
# a failure, but the row must explain itself rather than show a bare "skipped".
MISSING_SOURCE = "no poster at source"


def _setup_logging():
    """Configure logging once: console always, plus an optional log file."""
    global _logging_configured
    if _logging_configured:
        return
    level = getattr(logging, (config.LOG_LEVEL or "INFO").upper(), logging.INFO)
    handlers = [logging.StreamHandler()]
    if config.LOG_FILE:
        try:
            handlers.append(logging.FileHandler(config.LOG_FILE))
        except OSError as e:
            print(f"Warning: could not open log file {config.LOG_FILE}: {e}")
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )
    _logging_configured = True


def _log_item_error(item, imdb_id, reason):
    """Write a detailed, greppable line for an item that could not be updated."""
    logger.error(
        "Update failed: %s '%s' (imdb=%s, id=%s): %s",
        item.get("Type") or "unknown",
        item.get("Name"),
        imdb_id or "-",
        item.get("Id"),
        reason,
    )


def _log_item_missing(item, imdb_id):
    """One WARNING per missing source poster: expected, not a fault.

    Seasons never call this: a season reuses its series poster, so the series
    (or the movie) row is the one that owns the explanation.
    """
    logger.warning(
        "No poster at source: %s '%s' (imdb=%s, id=%s) - skipped",
        item.get("Type") or "unknown",
        item.get("Name"),
        imdb_id or "-",
        item.get("Id"),
    )


progress = {
    "running": False,
    "phase": None,
    "total": 0,
    "processed": 0,
    "started_at": None,
    "reason": None,
}


def _publish_progress(**fields):
    """Replace the progress snapshot atomically.

    Readers (the GUI's /api/status) get either the old dict or the new one,
    never a half-written value: this rebinds the module global instead of
    mutating a shared dict in place.
    """
    global progress
    progress = {**progress, **fields}


# update_item outcomes mapped to the counter keys used by last_result/by_type.
# Shared with a future per-item retry so it counts the same way.
OUTCOME_COUNTERS = {
    "updated": "updated",
    "skipped": "skipped",
    "error": "errors",
}


result_lock = threading.Lock()

last_result = {
    "updated": None,
    "skipped": None,
    "errors": None,
    "updated_movies": None,
    "skipped_movies": None,
    "errors_movies": None,
    "updated_series": None,
    "skipped_series": None,
    "errors_series": None,
    # Why a run that could never start did not start; null after a run that ran.
    # A run that fails this way reports zero item errors, so this is the only
    # place the reason survives it.
    "error_reason": None,
    "last_run": None,
    "next_run_at": None,
    "duration_seconds": None,
    "uptime_seconds": None,
}


def result_snapshot():
    """Return a consistent copy of the last run summary.

    ``_publish_result`` swaps the dict contents under ``result_lock``; readers
    outside main must take the same lock so a poll never sees the empty window
    between clear() and update().
    """
    with result_lock:
        return dict(last_result)


def _interval_minutes() -> int:
    """The sleep before the next run, in minutes: never zero.

    ``run_interval_minutes`` has a floor of ``1`` in the settings validation, so
    this is the second line of defence: a hand-edited row that bypassed the
    validation would otherwise turn the loop into a busy spin. ``next_run_at``
    and the loop's sleep both come from here, so the status page cannot announce
    a wake-up the loop does not actually perform.
    """
    return max(1, settings.current().run_interval_minutes)


def _publish_result(updated, skipped, failed, started, by_type=None, error_reason=None):
    """Publish the summary of a finished run.

    ``error_reason`` answers the question the counters cannot: a run that could
    not start (unconfigured, unreachable library, failed tag fetch) has no item
    to count as failed, so it reports ``failed=0`` and names its reason here.
    A run that did its work passes nothing, and the field goes back to null.

    The console's cached Jellyfin covers are dropped only when ``updated`` is
    positive: that is the only case where a run has made one of them stale, and
    a no-op run must not throw the cache away.
    """
    now = datetime.now(timezone.utc)
    snapshot = {
        "updated": updated,
        "skipped": skipped,
        "errors": failed,
        "updated_movies": (by_type or {}).get("Movie", {}).get("updated", 0),
        "skipped_movies": (by_type or {}).get("Movie", {}).get("skipped", 0),
        "errors_movies": (by_type or {}).get("Movie", {}).get("errors", 0),
        "updated_series": (by_type or {}).get("Series", {}).get("updated", 0),
        "skipped_series": (by_type or {}).get("Series", {}).get("skipped", 0),
        "errors_series": (by_type or {}).get("Series", {}).get("errors", 0),
        "error_reason": error_reason,
        "last_run": now.isoformat(),
        # A next run exists only in continuous mode, which is a deployment
        # decision (`RUN_INTERVAL_MINUTES` in the environment). Its distance is
        # read live, exactly like the loop's own sleep: a save that landed during
        # this run moves both, and the published time stays the time the loop
        # will really wait.
        "next_run_at": (
            (now + timedelta(minutes=_interval_minutes())).isoformat()
            if config.RUN_INTERVAL_MINUTES > 0
            else None
        ),
        "duration_seconds": int(time.monotonic() - started),
        "uptime_seconds": int(time.monotonic() - START_TIME),
    }
    with result_lock:
        last_result.clear()
        last_result.update(snapshot)
    # After the swap: a run that uploaded a poster has just made every cached
    # Jellyfin cover of that item stale. A run that uploaded nothing changed no
    # cover, so the cache survives it.
    if updated > 0:
        _invalidate_jellyfin_covers()


def _invalidate_jellyfin_covers() -> None:
    """Drop the console's cached Jellyfin covers after a run uploaded a poster.

    A cover is cached under ``(item_id, settings revision)``, and a run changes
    no setting: without this, a poster the run just uploaded would be served
    from the cache until its ten-minute TTL expired. Imported here rather than
    at module level so a deployment without a console never loads the GUI
    module. Clearing entries that are already absent costs nothing.
    """
    from . import gui

    gui.PREVIEW_CACHE.clear_kind("jellyfin")


def _upload(item_id, data, cfg):
    """Upload one poster, through the run's snapshot when there is one.

    ``cfg=None`` means no snapshot was captured (a one-off retry), and the
    argument is then left to :mod:`app.jellyfin`, which resolves the live
    settings itself: one meaning, one call shape.
    """
    if cfg is None:
        return jellyfin.upload_image(item_id, data)
    return jellyfin.upload_image(item_id, data, cfg)


def _fetch_source(imdb_id, etag, cfg):
    """Fetch the source poster for one item, through the run's snapshot."""
    if cfg is None:
        return btttr.fetch_poster(imdb_id, etag)
    return btttr.fetch_poster(imdb_id, etag, cfg.poster_options())


def update_item(
    conn,
    item,
    imdb_id,
    db_tag,
    db_etag,
    status,
    data,
    new_etag,
    current_tag,
    force=False,
    *,
    cfg=None,
    options_hash=None,
) -> str:
    """Apply the update decision table to one already-checked item.

    Returns ``"updated"``, ``"skipped"`` or ``"error"``. A source that has no
    poster for the item (``missing``) is a skip, not a failure. Failures are
    logged and recorded on the item's row before the caller bumps its counters.

    ``cfg`` is the run's snapshot; ``None`` means nobody captured one (a
    one-off retry) and the collaborators resolve the live settings instead.
    ``options_hash`` is the hash of the options this poster was fetched with,
    stored on the row: it is how a later option change becomes visible.
    """
    item_id = item.get("Id")
    itype = item.get("Type") or "unknown"

    def fail(reason):
        _log_item_error(item, imdb_id, reason)
        db.mark_error(conn, item_id, reason)
        return "error"

    if status == "missing":
        # The source has no poster for this id at all (btttr.cc redirects to
        # metahub, which answers 404). Nothing to upload and nothing went
        # wrong: every item type skips, and the row that owns the poster
        # records why it did instead of showing a bare skip.
        if itype == "Season":
            # a season reuses its series poster; a poster missing at the source
            # is logged and recorded once for the series, not per season. The
            # season row writes nothing, so an error it still carries from an
            # earlier run has to be cleared here: nothing else would ever touch
            # it again while the poster stays absent, and the row would stay red
            # with a reason this run just contradicted.
            db.clear_error(conn, item_id)
            return "skipped"
        _log_item_missing(item, imdb_id)
        db.mark_error(conn, item_id, MISSING_SOURCE, keep_at=True)
        return "skipped"

    if force:
        # A manual retry ignores the decision table but still needs bytes: a
        # 304 or a source error cannot be uploaded. The reason is mapped from
        # the source status so the row and the HTTP error say the same thing.
        if status == "changed":
            if _upload(item_id, data, cfg):
                db.save_poster(
                    conn,
                    item_id,
                    imdb_id,
                    jellyfin.get_fresh_tag(item_id, current_tag, cfg) or current_tag,
                    new_etag or db_etag,
                    name=item.get("Name"),
                    type=item.get("Type"),
                    options_hash=options_hash,
                )
                return "updated"
            return fail("Jellyfin upload failed")
        if status == "error":
            return fail("btttr.cc source returned an error")
        if status == "unchanged":
            return fail("btttr.cc returned 304 to an unconditional fetch")
        return fail(f"force upload failed (source status: {status})")

    if status == "error":
        if itype == "Season":
            # a season reuses its series poster; a missing/broken source
            # poster is reported once for the series, not per season. Same as
            # the missing branch: this row writes nothing, so a stale error must
            # be cleared rather than left to outlive the run that saw it.
            db.clear_error(conn, item_id)
            return "skipped"
        return fail("btttr.cc source returned an error")

    if status == "unchanged":
        if db_tag == current_tag:
            # Nothing to upload, but the item is fine: the source said unchanged
            # and Jellyfin still shows our poster. An error recorded by an
            # earlier run must not outlive that - a row that failed yesterday
            # and is unchanged today would otherwise stay red forever.
            db.clear_error(conn, item_id)
            return "skipped"
        # Jellyfin replaced the poster -> restore the current btttr version
        status2, data2, _ = _fetch_source(imdb_id, None, cfg)
        if status2 == "changed" and _upload(item_id, data2, cfg):
            db.save_poster(
                conn,
                item_id,
                imdb_id,
                jellyfin.get_fresh_tag(item_id, current_tag, cfg) or current_tag,
                db_etag,
                name=item.get("Name"),
                type=item.get("Type"),
                options_hash=options_hash,
            )
            return "updated"
        if status2 == "missing":
            # The conditional fetch had just answered 304, and the unconditional
            # refetch says the source has no poster: the two disagree, so there
            # is nothing to restore and nothing this run can fix. Deliberately a
            # skip, not a failure. A season records nothing at all here - its
            # series row carries the anomaly if the series itself is fetched
            # missing in this run - and it does not repeat the series' log line
            # either: one missing poster explains one item, not every season of
            # it.
            if itype == "Season":
                db.clear_error(conn, item_id)
                return "skipped"
            _log_item_missing(item, imdb_id)
            db.mark_error(conn, item_id, MISSING_SOURCE, keep_at=True)
            return "skipped"
        return fail(f"restore upload failed (source status: {status2})")

    # source changed (ratings / popularity) or new item -> upload
    if _upload(item_id, data, cfg):
        db.save_poster(
            conn,
            item_id,
            imdb_id,
            jellyfin.get_fresh_tag(item_id, current_tag, cfg) or current_tag,
            new_etag or db_etag,
            name=item.get("Name"),
            type=item.get("Type"),
            options_hash=options_hash,
        )
        return "updated"
    return fail("upload failed")


def _record_retry_failure(item_id: str, reason: str) -> None:
    """Persist a retry failure on the item row; never mask the original error."""
    try:
        conn = db.init_db()
        try:
            db.mark_error(conn, item_id, reason)
        finally:
            conn.close()
    except sqlite3.Error:
        logger.exception("Could not record retry failure for %s", item_id)


def retry_item(
    item_id: str,
    lock: Any | None = None,
    *,
    held: bool = False,
) -> dict[str, Any]:
    """Force-refresh one item's poster for the GUI's retry button.

    The item is rebuilt from Jellyfin (``Name``/``Type``/``ProviderIds``) rather
    than from the lowercase ``db.list_items`` row: the upload path passes
    ``name``/``type`` to :func:`db.save_poster`, which is what clears a previous
    ``last_error``. The btttr cache is dropped and the poster is fetched without
    ``If-None-Match``, so a cached ``error`` or an unchanged ETag cannot short
    circuit the forced upload.

    ``held=True`` means the caller already acquired ``lock`` (the GUI handler
    checks busy synchronously before spawning its worker). Direct callers leave
    it false and get the non-blocking acquire here.

    Returns a result dict the HTTP layer maps to a status: ``busy`` (a run holds
    the lock), ``not_found``, ``updated``/``skipped``, or ``error`` with a
    ``reason``. It leaves ``last_result`` alone and publishes only its own
    one-item progress.
    """
    lock = lock if lock is not None else sync_lock
    if not held and not lock.acquire(blocking=False):
        return {"status": "busy", "error": "run in progress"}

    # Published before either Jellyfin call: a retry that times out must still
    # be visible as running in /api/status, not look idle.
    _publish_progress(
        running=True,
        phase="retrying",
        total=1,
        processed=0,
        started_at=datetime.now(timezone.utc).isoformat(),
        reason="gui-retry",
    )
    # Set once a specific reason has been written to the row. The unreadable-
    # response branch re-raises into the outer handler, which otherwise records
    # its own (less precise) reason and overwrites the recorded one.
    recorded = False
    try:
        try:
            try:
                items = jellyfin.get_media_items()
            except jellyfin.JellyfinAuthError as exc:
                # A refused key is neither "unreachable" nor "unreadable": the
                # row must say what the operator has to fix.
                reason = str(exc).strip() or AUTH_REJECTED
                _record_retry_failure(item_id, reason)
                logger.warning("Retry for %s failed: %s", item_id, reason)
                return {"status": "error", "error": reason}
            except Exception as exc:
                # A None return means "unreachable"; an exception here is a
                # response that arrived but could not be read. Keep the two
                # reasons apart, or the row blames the network for bad JSON.
                # str(exc) is empty for KeyError/TimeoutError and friends, and
                # "unreadable: " alone tells the operator nothing.
                detail = str(exc).strip() or type(exc).__name__
                reason = f"Jellyfin response unreadable: {detail}"
                if len(reason) > 200:
                    reason = reason[:199] + "…"
                _record_retry_failure(item_id, reason)
                recorded = True
                raise
            if items is None:
                reason = "Jellyfin library unreachable"
                _record_retry_failure(item_id, reason)
                logger.warning("Retry for %s failed: %s", item_id, reason)
                return {"status": "error", "error": reason}
            item = next(
                (candidate for candidate in items if candidate.get("Id") == item_id),
                None,
            )
            if item is None:
                reason = "item not present in Jellyfin"
                _record_retry_failure(item_id, reason)
                logger.warning("Retry for %s failed: %s", item_id, reason)
                return {"status": "not_found", "error": reason}
            imdb_id = (item.get("ProviderIds") or {}).get("Imdb")
            if not imdb_id:
                reason = "item has no IMDb id"
                # The SPA waits for a row change, not the HTTP response: without
                # this the button sits on "Retrying..." and then silently reverts.
                _record_retry_failure(item_id, reason)
                logger.warning("Retry for %s failed: %s", item_id, reason)
                return {"status": "error", "error": reason}

            conn = db.init_db()
            try:
                row = conn.execute(
                    "SELECT image_tag, source_etag FROM posters WHERE item_id = ?",
                    (item_id,),
                ).fetchone()
                db_tag, db_etag = (row[0], row[1]) if row else (None, None)
                fresh_tags = jellyfin.fetch_fresh_tags([item_id])
                current_tag = (fresh_tags or {}).get(item_id) or db_tag

                btttr.clear_cache()
                # A single operation has nothing to freeze, so it reads the live
                # snapshot - once, and then hands that one option set to both
                # calls: the fetch requests exactly the image whose hash the row
                # stores. Reading ``current()`` twice could pair a poster with
                # the hash of a save that landed in between.
                source_opts = settings.current().poster_options()
                status, data, new_etag = btttr.fetch_poster(imdb_id, None, source_opts)
                outcome = update_item(
                    conn,
                    item,
                    imdb_id,
                    db_tag,
                    db_etag,
                    status,
                    data,
                    new_etag,
                    current_tag,
                    force=True,
                    options_hash=posters.options_hash(source_opts),
                )
                _publish_progress(processed=1)
                if outcome in ("updated", "skipped"):
                    return {"status": outcome}
                # Report exactly what update_item recorded, so the row and the
                # HTTP error cannot drift apart.
                error_row = conn.execute(
                    "SELECT last_error FROM posters WHERE item_id = ?", (item_id,)
                ).fetchone()
                reason = (error_row[0] if error_row else None) or "retry failed"
                return {"status": "error", "error": reason}
            finally:
                conn.close()
        except Exception as exc:  # a malformed upstream response must not escape
            logger.exception("Retry failed for %s", item_id)
            # str(exc) is empty for TimeoutError/KeyError and friends, which
            # produced "GUI retry for m1 failed: " with nothing after it.
            detail = str(exc).strip() or type(exc).__name__
            if len(detail) > 200:
                detail = detail[:199] + "…"
            # Every other failure path records its reason, so the row must carry
            # this one too - unless the re-raised branch above already did.
            if not recorded:
                _record_retry_failure(item_id, detail)
            return {"status": "error", "error": detail}
    finally:
        _publish_progress(running=False, phase=None)
        if not held:
            lock.release()


def run_once(force, reason="scheduled"):
    _setup_logging()
    btttr.clear_cache()
    started = time.monotonic()
    print(f"Update started ({reason})...")
    conn = db.init_db()
    # One snapshot for the whole run: a save that lands while this runs changes
    # the next run, never this one.
    cfg = settings.load(conn)

    if not cfg.jellyfin_url or not cfg.jellyfin_api_key:
        # Nothing to talk to yet. Returning before the library read keeps the
        # database untouched: no upsert, no error row, and no pruning of rows
        # that are merely unreachable behind an unconfigured install.
        conn.close()
        print(f"Skipping run ({reason}): {UNCONFIGURED}.")
        _publish_result(0, 0, 0, started, error_reason=UNCONFIGURED)
        _publish_progress(
            running=False,
            phase=None,
            total=0,
            processed=0,
            started_at=None,
            reason=UNCONFIGURED,
        )
        return 1

    opts = cfg.poster_options()
    opts_hash = posters.options_hash(opts)
    try:
        items = jellyfin.get_media_items(cfg)
    except jellyfin.JellyfinAuthError:
        # Same shape as the unconfigured branch: the library was never read, so
        # no upsert, no error row and no pruning. Reporting it as "unreachable"
        # would blame the network for a key the server refused.
        conn.close()
        print(f"Skipping run ({reason}): {AUTH_REJECTED}.")
        _publish_result(0, 0, 0, started, error_reason=AUTH_REJECTED)
        _publish_progress(
            running=False,
            phase=None,
            total=0,
            processed=0,
            started_at=None,
            reason=AUTH_REJECTED,
        )
        return 1

    if items is None:
        print("Jellyfin library unreachable — skipping run (no pruning).")
        conn.close()
        _publish_result(0, 0, 0, started, error_reason=LIBRARY_UNREACHABLE)
        _publish_progress(
            running=False,
            phase=None,
            total=0,
            processed=0,
            started_at=None,
            reason=reason,
        )
        return 1

    fresh_tags = jellyfin.fetch_fresh_tags([item.get("Id") for item in items], cfg)

    if fresh_tags is None:
        print("Jellyfin tag fetch failed — skipping run (no pruning).")
        conn.close()
        _publish_result(0, 0, 0, started, error_reason=TAG_FETCH_FAILED)
        _publish_progress(
            running=False,
            phase=None,
            total=0,
            processed=0,
            started_at=None,
            reason=reason,
        )
        return 1

    # Record name/type for the whole library before reading the existing state,
    # so an item whose very first source fetch fails still has a row for the
    # GUI to list and retry.
    db.upsert_items(conn, items)

    rows = {
        item_id: (tag, etag, source_hash)
        for item_id, tag, etag, source_hash in conn.execute(
            "SELECT item_id, image_tag, source_etag, options_hash FROM posters"
        )
    }

    # --- phase 1: parallel btttr.cc ETag checks ---
    tasks = []
    for item in items:
        item_id = item.get("Id")
        imdb_id = item.get("ProviderIds", {}).get("Imdb")
        if not imdb_id:
            continue
        db_tag, db_etag, db_hash = rows.get(item_id, (None, None, None))
        tasks.append((item, imdb_id, db_tag, db_etag, db_hash))

    def check(task):
        item, imdb_id, db_tag, db_etag, db_hash = task
        # The poster on the server was generated from other options, so it is
        # the wrong image whatever its ETag says: ask unconditionally, because a
        # 304 carries no bytes to upload. A row with no hash yet (written after
        # the migration) heals here, on its first run.
        request_etag = None if force or db_hash != opts_hash else db_etag
        status, data, etag = btttr.fetch_poster(imdb_id, request_etag, opts)
        return item, imdb_id, db_tag, db_etag, status, data, etag

    _publish_progress(
        running=True,
        phase="checking",
        total=len(tasks),
        processed=0,
        started_at=datetime.now(timezone.utc).isoformat(),
        reason=reason,
    )

    try:
        results = []
        processed = 0
        with ThreadPoolExecutor(max_workers=cfg.check_workers) as pool:
            futures = [pool.submit(check, task) for task in tasks]
            for future in as_completed(futures):
                results.append(future.result())
                processed += 1
                _publish_progress(processed=processed)

        # --- phase 2: sequential processing (uploads + DB writes) ---
        processed = 0
        _publish_progress(phase="uploading", total=len(results), processed=processed)
        by_type = {
            "Movie": {"updated": 0, "skipped": 0, "errors": 0},
            "Series": {"updated": 0, "skipped": 0, "errors": 0},
        }
        updated = skipped = failed = 0

        def bump(itype, outcome):
            nonlocal updated, skipped, failed
            key = OUTCOME_COUNTERS[outcome]
            by_type.setdefault(itype, {"updated": 0, "skipped": 0, "errors": 0})[
                key
            ] += 1
            if key == "updated":
                updated += 1
            elif key == "skipped":
                skipped += 1
            else:
                failed += 1

        for result in results:
            if shutdown_event.is_set():
                print("Shutdown requested, stopping between items.")
                break
            item, imdb_id, db_tag, db_etag, status, data, new_etag = result
            current_tag = fresh_tags.get(item.get("Id"))
            outcome = update_item(
                conn,
                item,
                imdb_id,
                db_tag,
                db_etag,
                status,
                data,
                new_etag,
                current_tag,
                force=force,
                cfg=cfg,
                options_hash=opts_hash,
            )
            bump(item.get("Type") or "unknown", outcome)
            processed += 1
            _publish_progress(processed=processed)

        # --- prune DB rows for items no longer in the library ---
        known_ids = {item.get("Id") for item in items}
        db_ids = {row[0] for row in conn.execute("SELECT item_id FROM posters")}
        stale = db_ids - known_ids
        for sid in stale:
            conn.execute("DELETE FROM posters WHERE item_id = ?", (sid,))
        if stale:
            conn.commit()
            print(f"Pruned {len(stale)} stale row(s) (items no longer in the library).")

        conn.close()
        print(f"Summary: updated {updated}, skipped {skipped}, errors {failed}.")
        print(f"Update finished ({reason}).")
        _publish_result(updated, skipped, failed, started, by_type)
        _publish_progress(
            running=False, phase=None, total=len(results), processed=len(results)
        )
        return failed
    finally:
        _publish_progress(running=False, phase=None)


def _handle_signal(signum, frame):
    print("Shutdown requested...")
    shutdown_event.set()


def _acquire_file_lock():
    """Prevent a second instance from running against the same database."""
    global _lock_fd
    lock_path = config.DB_PATH + ".lock"
    _lock_fd = open(lock_path, "w")
    try:
        fcntl.flock(_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("Another instance is already running (lock held). Exiting.")
        sys.exit(1)
    _lock_fd.write(str(os.getpid()))
    _lock_fd.flush()


def _check_configuration(cfg) -> bool:
    """Whether the process may carry on with the configuration it has.

    A console install boots before anyone has typed a Jellyfin address: the
    operator fills it in from the browser, and until then every run publishes
    :data:`UNCONFIGURED` instead of touching the library. A start without the
    console has no way to be configured, so it still exits.
    """
    if cfg.jellyfin_url and cfg.jellyfin_api_key:
        return True
    if not config.GUI_PORT:
        print(
            "Error: Jellyfin is not configured. Set SERVER_URL and API_KEY in "
            ".env, or set GUI_PORT and open the console."
        )
        return False
    logger.warning(
        "%s yet: runs report it until the console stores a Jellyfin URL and "
        "API key (GUI_PORT=%s).",
        UNCONFIGURED,
        config.GUI_PORT,
    )
    return True


def main():
    _setup_logging()
    print("BetterPosters — Jellyfin poster updater")
    print("=" * 50)

    # The row must exist - and be read - before a server can answer a request
    # about it, and before the first run captures its snapshot.
    conn = db.init_db()
    try:
        cfg = settings.load(conn)
    finally:
        conn.close()

    if not _check_configuration(cfg):
        sys.exit(1)

    _acquire_file_lock()
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    parser = argparse.ArgumentParser(description="BetterPosters")
    parser.add_argument(
        "--force",
        action="store_true",
        help="update all posters, ignoring the state database",
    )
    args = parser.parse_args()

    if config.GUI_PORT and config.RUN_INTERVAL_MINUTES <= 0:
        logger.warning(
            "GUI_PORT is set but RUN_INTERVAL_MINUTES=%s: the web GUI is not "
            "started (one-shot mode exits after the run).",
            config.RUN_INTERVAL_MINUTES,
        )

    if config.RUN_INTERVAL_MINUTES > 0:
        print(f"Continuous mode: update every {cfg.run_interval_minutes} min.")
        if config.API_PORT:
            # load the API module lazily, only when an API port is configured
            from . import tokens
            from .api import ApiDeps, start_http_server

            try:
                start_http_server(
                    ApiDeps(
                        run_once=run_once,
                        sync_lock=sync_lock,
                        last_result=last_result,
                        start_time=START_TIME,
                        # routes read the locked copy, never the live dict
                        result_snapshot=result_snapshot,
                        # the store decides; an empty store falls back to API_TOKEN
                        verify_token=tokens.verify,
                    ),
                    port=int(config.API_PORT),
                )
            except OSError as e:
                print(f"Warning: could not start API server: {e}")

        if config.GUI_PORT:
            # load the GUI lazily: with GUI_PORT unset no GUI code runs at all
            from . import logbuf
            from .gui import GuiDeps, start_gui_server

            log_buffer = logbuf.LogBuffer()
            # install once, before the server can accept a request
            logbuf.install(log_buffer)
            try:
                start_gui_server(
                    GuiDeps(
                        run_once=run_once,
                        retry_item=retry_item,
                        sync_lock=sync_lock,
                        last_result=last_result,
                        result_snapshot=result_snapshot,
                        progress_getter=lambda: progress,
                        start_time=START_TIME,
                        db_path=config.DB_PATH,
                        log_buffer=log_buffer,
                        dist_dir=config.GUI_DIST,
                    )
                )
            except OSError as e:
                print(f"Warning: could not start GUI server: {e}")

    while not shutdown_event.is_set():
        reason = "force" if args.force else "scheduled"
        with sync_lock:
            run_once(args.force, reason=reason)

        if config.RUN_INTERVAL_MINUTES <= 0:
            break

        # Read per cycle, not once: a saved interval applies from the next
        # sleep. One-shot mode above is a deployment fact and stays env-only.
        # ``_interval_minutes`` is the same reading ``next_run_at`` was published
        # from, so the status page and the loop always agree.
        interval = _interval_minutes()
        deadline = time.monotonic() + interval * 60
        print(f"Next run in {interval} min...")
        while not shutdown_event.is_set() and time.monotonic() < deadline:
            time.sleep(1)

    print("Shutdown complete.")


if __name__ == "__main__":
    main()

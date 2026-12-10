"""
BetterPosters — Jellyfin poster updater from btttr.cc.

Instead of updating every poster on each run, it tracks state in a local
SQLite database (db.py). Only these items are updated:
  1. new items (not present in the database),
  2. items whose poster changed at the source (btttr.cc) — detected via the
     ETag of the generated poster (user ratings / community popularity),
  3. items whose poster was changed by Jellyfin itself.

Modules (app package):
  config.py    environment configuration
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

from . import btttr, config, db, jellyfin

START_TIME = time.monotonic()
sync_lock = threading.Lock()
shutdown_event = threading.Event()
_lock_fd = None

logger = logging.getLogger(__name__)
_logging_configured = False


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


def _publish_result(updated, skipped, failed, started, by_type=None):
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
        "last_run": now.isoformat(),
        "next_run_at": (now + timedelta(minutes=config.RUN_INTERVAL_MINUTES)).isoformat()
        if config.RUN_INTERVAL_MINUTES > 0 else None,
        "duration_seconds": int(time.monotonic() - started),
        "uptime_seconds": int(time.monotonic() - START_TIME),
    }
    with result_lock:
        last_result.clear()
        last_result.update(snapshot)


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
) -> str:
    """Apply the update decision table to one already-checked item.

    Returns ``"updated"``, ``"skipped"`` or ``"error"``. Failures are logged
    and recorded on the item's row before the caller bumps its counters.
    """
    item_id = item.get("Id")
    itype = item.get("Type") or "unknown"

    def fail(reason):
        _log_item_error(item, imdb_id, reason)
        db.mark_error(conn, item_id, reason)
        return "error"

    if force:
        # A manual retry ignores the decision table but still needs bytes: a
        # 304 or a source error cannot be uploaded. The reason is mapped from
        # the source status so the row and the HTTP error say the same thing.
        if status == "changed":
            if jellyfin.upload_image(item_id, data):
                db.save_poster(
                    conn,
                    item_id,
                    imdb_id,
                    jellyfin.get_fresh_tag(item_id, current_tag) or current_tag,
                    new_etag or db_etag,
                    name=item.get("Name"),
                    type=item.get("Type"),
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
            # poster is reported once for the series, not per season
            return "skipped"
        return fail("btttr.cc source returned an error")

    if status == "unchanged":
        if db_tag == current_tag:
            return "skipped"
        # Jellyfin replaced the poster -> restore the current btttr version
        status2, data2, _ = btttr.fetch_poster(imdb_id, None)
        if status2 == "changed" and jellyfin.upload_image(item_id, data2):
            db.save_poster(
                conn,
                item_id,
                imdb_id,
                jellyfin.get_fresh_tag(item_id, current_tag) or current_tag,
                db_etag,
                name=item.get("Name"),
                type=item.get("Type"),
            )
            return "updated"
        return fail(f"restore upload failed (source status: {status2})")

    # source changed (ratings / popularity) or new item -> upload
    if jellyfin.upload_image(item_id, data):
        db.save_poster(
            conn,
            item_id,
            imdb_id,
            jellyfin.get_fresh_tag(item_id, current_tag) or current_tag,
            new_etag or db_etag,
            name=item.get("Name"),
            type=item.get("Type"),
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
                status, data, new_etag = btttr.fetch_poster(imdb_id, None)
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
    items = jellyfin.get_media_items()

    if items is None:
        print("Jellyfin library unreachable — skipping run (no pruning).")
        conn.close()
        _publish_result(0, 0, 1, started)
        _publish_progress(
            running=False,
            phase=None,
            total=0,
            processed=0,
            started_at=None,
            reason=reason,
        )
        return 1

    fresh_tags = jellyfin.fetch_fresh_tags([item.get("Id") for item in items])

    if fresh_tags is None:
        print("Jellyfin tag fetch failed — skipping run (no pruning).")
        conn.close()
        _publish_result(0, 0, 1, started)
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
        item_id: (tag, etag)
        for item_id, tag, etag in conn.execute(
            "SELECT item_id, image_tag, source_etag FROM posters"
        )
    }

    # --- phase 1: parallel btttr.cc ETag checks ---
    tasks = []
    for item in items:
        item_id = item.get("Id")
        imdb_id = item.get("ProviderIds", {}).get("Imdb")
        if not imdb_id:
            continue
        db_tag, db_etag = rows.get(item_id, (None, None))
        tasks.append((item, imdb_id, db_tag, db_etag))

    def check(task):
        item, imdb_id, db_tag, db_etag = task
        if force:
            status, data, etag = btttr.fetch_poster(imdb_id, None)
        else:
            status, data, etag = btttr.fetch_poster(imdb_id, db_etag)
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
        with ThreadPoolExecutor(max_workers=config.CHECK_WORKERS) as pool:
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
            by_type.setdefault(itype, {"updated": 0, "skipped": 0, "errors": 0})[key] += 1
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


def main():
    _setup_logging()
    print("BetterPosters — Jellyfin poster updater")
    print("=" * 50)

    if not config.SERVER_URL or not config.API_KEY:
        print("Error: SERVER_URL and/or API_KEY are not configured. Fill in the .env file.")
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
        print(f"Continuous mode: update every {config.RUN_INTERVAL_MINUTES} min.")
        if config.API_PORT:
            # load the API module lazily, only when an API port is configured
            from .api import ApiDeps, start_http_server
            try:
                start_http_server(ApiDeps(
                    run_once=run_once,
                    sync_lock=sync_lock,
                    last_result=last_result,
                    start_time=START_TIME,
                    # routes read the locked copy, never the live dict
                    result_snapshot=result_snapshot,
                ), port=int(config.API_PORT))
            except OSError as e:
                print(f"Warning: could not start API server: {e}")

        if config.GUI_PORT:
            # load the GUI lazily: with GUI_PORT unset no GUI code runs at all
            from . import logbuf
            from .gui import GuiDeps, settings_snapshot, start_gui_server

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
                        settings=settings_snapshot(),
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

        deadline = time.monotonic() + config.RUN_INTERVAL_MINUTES * 60
        print(f"Next run in {config.RUN_INTERVAL_MINUTES} min...")
        while not shutdown_event.is_set() and time.monotonic() < deadline:
            time.sleep(1)

    print("Shutdown complete.")


if __name__ == "__main__":
    main()

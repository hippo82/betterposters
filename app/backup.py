"""Manual database snapshots: create them, list them, resolve a name, prune.

A snapshot is a copy of the SQLite database taken with
:meth:`sqlite3.Connection.backup`, never a file copy. That API reads the source
page by page through an ordinary read transaction, so a run that is writing is
not paused and the copy is a consistent point in time: every committed row,
never an uncommitted one, and never a torn file.

Publishing is atomic. The copy goes into ``<name>.part`` and only ``os.replace``
turns it into ``<name>.db``, so a process killed mid-copy leaves a ``.part``
that no reader sees - not in the list, not in a download, not in the retention
count - instead of a valid-looking file with half a database in it. Such a
leftover is not lost for good either: :func:`create` sweeps ``.part`` files older
than an hour before it reserves its own.

Files live in ``config.BACKUP_DIR``, or in ``backups/`` next to the database
when the variable is empty. The name carries the UTC second the snapshot was
taken - ``betterposters-YYYYMMDD-HHMMSS.db`` - and it is also the only thing a
client may send back, so :func:`path_for` validates it against a fixed pattern
*and* resolves it against the directory. That pair is what rejects ``../``, an
absolute path and a symlink that leaves the directory.

Retention keeps the newest :data:`RETENTION` snapshots. Only files that match
the name pattern are counted, so a ``.part`` and anything else an operator drops
into the directory are left alone.
"""

import errno
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config

logger = logging.getLogger(__name__)

#: How many snapshots are kept after a create.
RETENTION = 5

#: The only file names this module reads, writes or deletes. The timestamp is
#: fixed-width, so the names also sort chronologically.
_NAME = re.compile(r"^betterposters-(\d{8})-(\d{6})\.db$")
_NAME_FORMAT = "%Y%m%d-%H%M%S"
# The copy is written here and renamed to the final name when it is complete:
# a ``.part`` never matches ``_NAME``, so nothing can list, download or count it.
_PART_SUFFIX = ".part"
# One second-resolution name, so a second create in the same second collides.
_MAX_NAME_ATTEMPTS = 3
# A ``.part`` older than this was left by a killed process, not by a copy in
# flight: a copy of a library database takes seconds, not an hour.
_PART_MAX_AGE = 3600.0
# A batch small enough to let a concurrent writer commit between pages; the
# sleep only applies when the backup has to restart for that writer.
_BACKUP_PAGES = 256
_BACKUP_SLEEP = 0.01


class BackupError(RuntimeError):
    """A snapshot could not be written; the message names the cause."""


class DiskFullError(BackupError):
    """The volume holding the snapshots is full (the routes answer 507)."""


class CollisionError(BackupError):
    """A second create in the same second could not find a free name."""


def backup_dir(db_path: str | None = None) -> Path:
    """The snapshot directory, created ``0700`` when it is missing.

    ``config.BACKUP_DIR`` wins; an empty value means ``backups/`` next to the
    database, which is inside the existing data volume in the container. The
    directory is narrowed to the owner because every snapshot in it carries the
    Jellyfin key.
    """
    configured = config.BACKUP_DIR
    directory = (
        Path(configured)
        if configured
        else Path(db_path or config.DB_PATH).parent / "backups"
    )
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def create(db_path: str | None = None) -> str:
    """Snapshot ``db_path`` (default ``config.DB_PATH``) and return its name.

    ``db_path`` is the file the GUI actually serves; the routes pass their
    injected path so a console built on another database backs that one up,
    with the default directory following it.

    The copy is written into ``<name>.part`` and renamed into place only after
    it returns, so the final name never refers to a partial file. A second
    create in the same second waits for the next one instead of overwriting a
    snapshot an operator may already have downloaded; one that still finds the
    name taken is a :class:`CollisionError` (the route answers 409).
    A ``.part`` left by a killed process is swept before the new one is
    reserved, but only once it is an hour old (see :func:`_remove_stale_parts`).
    """
    source = Path(db_path or config.DB_PATH)
    if not source.is_file():
        raise FileNotFoundError(f"no database at {source}")
    try:
        directory = backup_dir(db_path)
    except OSError as exc:
        raise _translate(exc) from exc

    # Leftovers first, then the reservation: only copies older than any real one
    # are removed, so a create running in another request keeps its ``.part``.
    _remove_stale_parts(directory)
    name, target, part = _reserve(directory)

    published = False
    try:
        _copy(source, part)
        os.replace(part, target)
        published = True
    except (sqlite3.Error, OSError) as exc:
        raise _translate(exc) from exc
    finally:
        if not published:
            part.unlink(missing_ok=True)

    _prune(directory, name)
    return name


def _reserve(directory: Path) -> tuple[str, Path, Path]:
    """Reserve ``<name>.part`` and return ``(name, final, part)``.

    The part file is the only thing reserved: the final name appears when
    ``os.replace`` publishes a completed copy. A name already taken by an
    earlier snapshot makes the create wait for the next second - a double-click
    must not overwrite the file it just produced - and only a collision that
    survives that wait is reported.
    """
    for attempt in range(1, _MAX_NAME_ATTEMPTS + 1):
        moment = _utcnow()
        name = _name_for(moment)
        target = directory / name
        part = directory / f"{name}{_PART_SUFFIX}"
        try:
            part.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            pass
        except OSError as exc:
            raise _translate(exc) from exc
        else:
            if not target.exists():
                return name, target, part
            # Our reservation is not needed: this second is already published.
            part.unlink(missing_ok=True)
        if attempt == _MAX_NAME_ATTEMPTS:
            raise CollisionError(f"a snapshot named {name} already exists")
        time.sleep(1.0 - moment.microsecond / 1_000_000)
    raise CollisionError("could not reserve a backup file name")  # pragma: no cover


def list_backups(db_path: str | None = None) -> list[dict[str, Any]]:
    """Every snapshot, newest first, as ``{name, size, created_at}``.

    ``.part`` files are not in this list: ``_NAME`` does not match them, so a
    copy that a restart interrupted stays invisible until an operator removes it.
    """
    directory = backup_dir(db_path)
    return [describe(name, db_path) for name in _names(directory)]


def describe(name: str, db_path: str | None = None) -> dict[str, Any]:
    """The ``{name, size, created_at}`` row for one snapshot.

    ``created_at`` comes from the name rather than the file's timestamp: it is
    the moment the snapshot was taken, to the second, and it cannot be changed
    by a copy or a restore that touches the mtime. A stat that fails because a
    concurrent prune removed the file reports size 0: the caller is answering
    for a snapshot it already wrote, which must not turn into an error.
    """
    created_at = _moment(name).isoformat()
    try:
        size = (backup_dir(db_path) / name).stat().st_size
    except OSError:
        size = 0
    return {"name": name, "size": size, "created_at": created_at}


def path_for(name: str, db_path: str | None = None) -> Path:
    """The resolved path of one snapshot; ``ValueError`` for anything else.

    The pattern is the first guard - it admits no separator, no dot segment and
    no extension but ``.db`` - and the containment check is the second: a
    bare-looking name whose file is a symlink to somewhere else resolves
    outside the directory and is refused before any caller opens it.
    """
    if not isinstance(name, str):
        raise ValueError(f"backup name must be text, not {type(name).__name__}")
    _moment(name)
    directory = backup_dir(db_path)
    try:
        root = directory.resolve()
        resolved = (directory / name).resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"could not resolve the backup path: {exc}") from exc
    try:
        resolved.relative_to(root)
    except ValueError:
        raise ValueError(
            f"backup path escapes the backup directory: {name!r}"
        ) from None
    return resolved


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _name_for(moment: datetime) -> str:
    return f"betterposters-{moment.strftime(_NAME_FORMAT)}.db"


def _moment(name: str) -> datetime:
    """The creation instant encoded in the name; ``ValueError`` if it is not one."""
    match = _NAME.fullmatch(name)
    if match is None:
        raise ValueError(f"not a backup file name: {name!r}")
    try:
        return datetime.strptime(
            f"{match.group(1)}-{match.group(2)}", _NAME_FORMAT
        ).replace(tzinfo=timezone.utc)
    except ValueError as exc:
        # The pattern admits 99 as a month; the calendar does not.
        raise ValueError(f"not a backup file name: {name!r}") from exc


def _is_snapshot(name: str) -> bool:
    """Whether ``name`` is both shaped and dated like a snapshot we wrote."""
    try:
        _moment(name)
    except ValueError:
        return False
    return True


def _remove_stale_parts(directory: Path) -> None:
    """Delete ``.part`` copies that a killed process left behind.

    A ``.part`` is invisible to the listing and to the retention count, so one
    left by a hard kill would otherwise sit in the directory forever. Age is the
    only safe test - a copy in flight is seconds old, and another request's
    reservation must not be stolen from under it - so anything older than
    :data:`_PART_MAX_AGE` is removed, one log line per file. A directory this
    cannot read is a warning, not a failure: the caller's snapshot is the job.
    """
    try:
        entries = list(directory.iterdir())
    except OSError as exc:
        logger.warning("could not look for stale backup copies: %s", exc)
        return
    now = datetime.now(timezone.utc).timestamp()
    for entry in entries:
        if not entry.name.endswith(_PART_SUFFIX):
            continue
        try:
            if entry.is_symlink() or not entry.is_file():
                continue
            if now - entry.stat().st_mtime < _PART_MAX_AGE:
                continue
        except OSError as exc:
            logger.warning("could not inspect %s: %s", entry.name, exc)
            continue
        try:
            entry.unlink()
        except OSError as exc:
            logger.warning("could not remove the stale copy %s: %s", entry.name, exc)
            continue
        logger.info("removed the stale backup copy %s", entry.name)


def _names(directory: Path) -> list[str]:
    """The snapshots in ``directory``, newest first; symlinks are not backups.

    An unreadable directory is left to the caller: a listing reports it as a
    503, a prune only logs it (the snapshot itself was already written).
    """
    entries = list(directory.iterdir())
    names = [
        entry.name
        for entry in entries
        if _is_snapshot(entry.name) and not entry.is_symlink() and entry.is_file()
    ]
    return sorted(names, reverse=True)


def _copy(source_path: Path, target: Path) -> None:
    """Copy ``source_path`` into the already-reserved ``target``.

    Both connections are closed here; the caller translates a raised
    ``sqlite3.Error`` or ``OSError`` into the module's own exceptions.
    """
    source = sqlite3.connect(str(source_path), timeout=5)
    try:
        destination = sqlite3.connect(str(target), timeout=5)
        try:
            source.backup(destination, pages=_BACKUP_PAGES, sleep=_BACKUP_SLEEP)
        finally:
            destination.close()
    finally:
        source.close()


def _translate(exc: BaseException) -> BackupError:
    """The failure as a ``BackupError``, ``DiskFullError`` when it is ENOSPC.

    ``sqlite3`` does not expose the extended result code, so a full disk is
    recognised by its message - the only signal the module gets - as well as by
    a plain OSError from the filesystem itself.
    """
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        return DiskFullError("the disk is full")
    if isinstance(exc, sqlite3.OperationalError) and "disk is full" in str(exc).lower():
        return DiskFullError("the disk is full")
    return BackupError(f"could not copy the database: {exc}")


def _prune(directory: Path, keep: str) -> None:
    """Delete all but the newest :data:`RETENTION` snapshots, always ``keep``.

    ``keep`` is exempt from the count: a clock that moved backwards would
    otherwise sort the snapshot just written as the oldest and delete it
    immediately after its name was returned.
    """
    try:
        names = _names(directory)
    except OSError as exc:
        logger.warning("could not list the snapshots to prune: %s", exc)
        return
    survivors = set([name for name in names if name != keep][: RETENTION - 1])
    survivors.add(keep)
    for name in names:
        if name in survivors:
            continue
        try:
            (directory / name).unlink()
        except OSError as exc:
            logger.warning("could not remove the old snapshot %s: %s", name, exc)

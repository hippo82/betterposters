"""Manual database snapshots: create them, list them, resolve a name, prune.

A snapshot is a copy of the SQLite database taken with
:meth:`sqlite3.Connection.backup`, never a file copy. That API reads the source
page by page through an ordinary read transaction, so a run that is writing is
not paused and the copy is a consistent point in time: every committed row,
never an uncommitted one, and never a torn file.

Files live in ``config.BACKUP_DIR``, or in ``backups/`` next to the database
when the variable is empty. The name carries the UTC second the snapshot was
taken - ``betterposters-YYYYMMDD-HHMMSS.db`` - and it is also the only thing a
client may send back, so :func:`path_for` validates it against a fixed pattern
*and* resolves it against the directory. That pair is what rejects ``../``, an
absolute path and a symlink that leaves the directory.

Retention keeps the newest :data:`RETENTION` snapshots. Only files that match
the name pattern are counted, so anything else an operator drops into the
directory is left alone.
"""

import errno
import logging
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
# One second-resolution name, so a second create in the same second collides.
_MAX_NAME_ATTEMPTS = 3
# A batch small enough to let a concurrent writer commit between pages; the
# sleep only applies when the backup has to restart for that writer.
_BACKUP_PAGES = 256
_BACKUP_SLEEP = 0.01


class BackupError(RuntimeError):
    """A snapshot could not be written; the message names the cause."""


class DiskFullError(BackupError):
    """The volume holding the snapshots is full (the routes answer 507)."""


def backup_dir() -> Path:
    """The snapshot directory, created when it is missing.

    ``config.BACKUP_DIR`` wins; an empty value means ``backups/`` next to the
    database, which is inside the existing data volume in the container.
    """
    configured = config.BACKUP_DIR
    directory = (
        Path(configured) if configured else Path(config.DB_PATH).parent / "backups"
    )
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def create() -> str:
    """Snapshot the database now and return the new file's name.

    The file is reserved with ``O_EXCL`` before the copy starts, so a second
    create in the same second waits for the next one instead of overwriting a
    snapshot an operator may already have downloaded. A failed copy removes the
    reserved file: half a snapshot must never appear in the list.
    """
    source = Path(config.DB_PATH)
    if not source.is_file():
        raise FileNotFoundError(f"no database at {source}")
    try:
        directory = backup_dir()
    except OSError as exc:
        raise _translate(exc) from exc

    name = ""
    target = directory
    for attempt in range(1, _MAX_NAME_ATTEMPTS + 1):
        moment = _utcnow()
        name = _name_for(moment)
        target = directory / name
        try:
            # 0600 up front: the database holds the Jellyfin key, and SQLite
            # writes into the file it finds rather than creating a new one.
            target.touch(mode=0o600, exist_ok=False)
            break
        except FileExistsError:
            if attempt == _MAX_NAME_ATTEMPTS:
                raise BackupError(f"a snapshot named {name} already exists") from None
            time.sleep(1.0 - moment.microsecond / 1_000_000)
        except OSError as exc:
            raise _translate(exc) from exc

    written = False
    try:
        _copy(source, target)
        written = True
    except (sqlite3.Error, OSError) as exc:
        raise _translate(exc) from exc
    finally:
        if not written:
            target.unlink(missing_ok=True)

    _prune(directory, name)
    return name


def list_backups() -> list[dict[str, Any]]:
    """Every snapshot, newest first, as ``{name, size, created_at}``."""
    directory = backup_dir()
    rows: list[dict[str, Any]] = []
    for name in _names(directory):
        try:
            rows.append(describe(name))
        except FileNotFoundError:
            # Another request pruned it between the directory scan and the
            # stat. The next listing is the truth; a listing is not a lock.
            continue
    return rows


def describe(name: str) -> dict[str, Any]:
    """The ``{name, size, created_at}`` row for one snapshot.

    ``created_at`` comes from the name rather than the file's timestamp: it is
    the moment the snapshot was taken, to the second, and it cannot be changed
    by a copy or a restore that touches the mtime.
    """
    path = path_for(name)
    return {
        "name": name,
        "size": path.stat().st_size,
        "created_at": _moment(name).isoformat(),
    }


def path_for(name: str) -> Path:
    """The resolved path of one snapshot; ``ValueError`` for anything else.

    The pattern is the first guard - it admits no separator, no dot segment and
    no extension but ``.db`` - and the containment check is the second: a
    bare-looking name whose file is a symlink to somewhere else resolves
    outside the directory and is refused before any caller opens it.
    """
    if not isinstance(name, str):
        raise ValueError(f"backup name must be text, not {type(name).__name__}")
    _moment(name)
    directory = backup_dir()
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

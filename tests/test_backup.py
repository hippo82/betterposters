"""Tests for app.backup: snapshots, retention and the name guard.

Level: unit over a real SQLite file. The unit of interest is the snapshot
lifecycle - a copy that matches the source at creation time, the newest-five
retention, and the name validation that stands between a request parameter and
the filesystem. Only the module's clock is replaced, so six snapshots with
distinct names are produced without sleeping through the seconds they encode.

The uncommitted-write test is the point of using ``sqlite3.Connection.backup``
rather than a file copy: a writer may hold a transaction open while the snapshot
is taken, and the copy must contain every committed row and nothing else.
"""

import logging
import os
import sqlite3
import stat
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import backup, config, db


class FakeClock:
    """A ``datetime.now(timezone.utc)`` stand-in that advances one second."""

    def __init__(self, start: datetime) -> None:
        self.moment = start

    def __call__(self) -> datetime:
        self.moment += timedelta(seconds=1)
        return self.moment


def make_db(rows: int = 0) -> None:
    """Create the schema at ``config.DB_PATH`` and ``rows`` committed rows."""
    conn = db.init_db()
    try:
        db.upsert_items(
            conn,
            [
                {
                    "Id": f"id-{index}",
                    "Name": f"Item {index}",
                    "Type": "Movie",
                    "ProviderIds": {},
                }
                for index in range(rows)
            ],
        )
    finally:
        conn.close()


def seed_clock(
    monkeypatch, start: datetime = datetime(2026, 1, 1, tzinfo=timezone.utc)
):
    clock = FakeClock(start)
    monkeypatch.setattr(backup, "_utcnow", clock)
    return clock


def test_backup_dir_defaults_to_a_sibling_of_the_database(db_path):
    assert backup.backup_dir() == Path(db_path).parent / "backups"


def test_backup_dir_is_created_on_demand(db_path):
    directory = Path(db_path).parent / "backups"
    assert directory.exists() is False

    assert backup.backup_dir().is_dir() is True


def test_the_backup_directory_is_private(db_path):
    mode = backup.backup_dir().stat().st_mode

    # The files carry the Jellyfin key; the directory that holds them must not
    # be readable by another user either, whatever the process umask is.
    assert stat.S_IMODE(mode) & 0o077 == 0


def test_a_configured_directory_wins_and_is_created(tmp_path, monkeypatch):
    configured = tmp_path / "snapshots" / "nested"
    monkeypatch.setattr(config, "BACKUP_DIR", str(configured))

    assert backup.backup_dir() == configured
    assert configured.is_dir() is True


def test_create_copies_every_committed_row(db_path):
    make_db(rows=7)

    name = backup.create()

    assert len(name) > 0
    path = backup.path_for(name)
    assert path.is_file() is True
    copy = sqlite3.connect(path)
    try:
        assert copy.execute("SELECT COUNT(*) FROM posters").fetchone()[0] == 7
        assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        copy.close()


def test_create_names_the_snapshot_after_the_utc_second(db_path, monkeypatch):
    make_db()
    monkeypatch.setattr(
        backup,
        "_utcnow",
        lambda: datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone.utc),
    )

    assert backup.create() == "betterposters-20260304-050607.db"


def test_a_snapshot_is_not_readable_by_other_users(db_path):
    make_db()

    mode = backup.path_for(backup.create()).stat().st_mode

    # The database holds the Jellyfin key, so the copy must not be world- or
    # group-readable, whatever the process umask happens to be.
    assert stat.S_IMODE(mode) & 0o077 == 0


def test_create_excludes_an_uncommitted_write(db_path):
    """A writer mid-transaction neither blocks nor leaks into the snapshot."""
    make_db(rows=1)
    writer = db.init_db()
    try:
        writer.execute(
            "INSERT INTO posters (item_id, name, type) VALUES (?, ?, ?)",
            ("pending", "Pending", "Movie"),
        )
        # No commit: the row exists only in the writer's transaction.

        name = backup.create()
    finally:
        writer.rollback()
        writer.close()

    copy = sqlite3.connect(backup.path_for(name))
    try:
        ids = {row[0] for row in copy.execute("SELECT item_id FROM posters")}
    finally:
        copy.close()
    assert "id-0" in ids
    assert "pending" not in ids


def test_retention_keeps_exactly_the_newest_five(db_path, monkeypatch):
    make_db()
    seed_clock(monkeypatch)

    names = [backup.create() for _ in range(6)]

    remaining = [row["name"] for row in backup.list_backups()]
    assert len(remaining) == 5
    assert remaining == list(reversed(names[1:]))
    assert names[0] not in remaining
    assert sorted(path.name for path in backup.backup_dir().iterdir()) == sorted(
        remaining
    )


def test_retention_leaves_files_it_did_not_create(db_path, monkeypatch):
    make_db()
    seed_clock(monkeypatch)
    keep = backup.backup_dir() / "notes.txt"
    keep.write_text("not a snapshot")

    for _ in range(6):
        backup.create()

    assert keep.read_text() == "not a snapshot"


def test_a_same_second_collision_keeps_the_existing_snapshot(db_path, monkeypatch):
    make_db()
    directory = backup.backup_dir()
    first = directory / "betterposters-20260101-000000.db"
    first.write_bytes(b"earlier snapshot")
    moment = datetime(2026, 1, 1, tzinfo=timezone.utc)
    moments = iter([moment, moment, moment + timedelta(seconds=1)])
    monkeypatch.setattr(backup, "_utcnow", lambda: next(moments))
    monkeypatch.setattr(backup, "time", types.SimpleNamespace(sleep=lambda _s: None))

    name = backup.create()

    assert name == "betterposters-20260101-000001.db"
    assert first.read_bytes() == b"earlier snapshot"


def test_list_backups_is_newest_first_with_the_documented_shape(db_path, monkeypatch):
    make_db()
    seed_clock(monkeypatch)
    names = [backup.create() for _ in range(3)]

    rows = backup.list_backups()

    assert [row["name"] for row in rows] == list(reversed(names))
    for row, name in zip(rows, reversed(names)):
        assert set(row) == {"name", "size", "created_at"}
        assert row["size"] == backup.path_for(name).stat().st_size
        assert row["created_at"].endswith("+00:00")


def test_describe_reports_the_size_and_the_timestamp_from_the_name(
    db_path, monkeypatch
):
    make_db(rows=2)
    monkeypatch.setattr(
        backup,
        "_utcnow",
        lambda: datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone.utc),
    )
    name = backup.create()

    row = backup.describe(name)

    assert row == {
        "name": name,
        "size": backup.path_for(name).stat().st_size,
        "created_at": "2026-03-04T05:06:07+00:00",
    }


def test_create_without_a_database_raises_file_not_found(tmp_path, monkeypatch):
    missing = tmp_path / "missing.db"
    monkeypatch.setattr(config, "DB_PATH", str(missing))

    with pytest.raises(FileNotFoundError):
        backup.create()

    assert missing.exists() is False


def test_path_for_accepts_a_name_it_wrote(db_path):
    make_db()
    name = backup.create()

    assert backup.path_for(name) == backup.backup_dir() / name


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("../betterposters-20260101-000000.db", id="parent"),
        pytest.param("/etc/betterposters-20260101-000000.db", id="absolute"),
        pytest.param(
            "betterposters-20260101-000000.db/../../etc/passwd", id="trailing"
        ),
        pytest.param("sub/betterposters-20260101-000000.db", id="subdirectory"),
        pytest.param("betterposters-20260101-00000.db", id="short-timestamp"),
        pytest.param("betterposters-20260101-000000.db\n", id="newline"),
        pytest.param("betterposters-20260101-000000.db.bak", id="suffix"),
        pytest.param("betterposters-20260101-000000.db.part", id="part"),
        pytest.param("BetterPosters-20260101-000000.db", id="case"),
        pytest.param("", id="empty"),
        pytest.param("..%2fbetterposters-20260101-000000.db", id="encoded"),
    ],
)
def test_path_for_rejects_anything_but_a_backup_name(db_path, name):
    with pytest.raises(ValueError):
        backup.path_for(name)


def test_path_for_rejects_a_symlink_that_points_outside(db_path, tmp_path):
    outside = tmp_path / "outside.db"
    outside.write_bytes(b"secret")
    link = backup.backup_dir() / "betterposters-20260101-000000.db"
    link.symlink_to(outside)

    with pytest.raises(ValueError):
        backup.path_for(link.name)


def test_a_symlink_is_not_listed_as_a_backup(db_path, tmp_path):
    outside = tmp_path / "outside.db"
    outside.write_bytes(b"secret")
    (backup.backup_dir() / "betterposters-20260101-000000.db").symlink_to(outside)

    assert backup.list_backups() == []


def test_a_name_with_an_impossible_date_is_not_a_snapshot(db_path):
    directory = backup.backup_dir()
    (directory / "betterposters-99999999-999999.db").write_bytes(b"x")

    assert backup.list_backups() == []
    with pytest.raises(ValueError):
        backup.path_for("betterposters-99999999-999999.db")


def test_a_part_file_is_neither_listed_nor_counted(db_path, monkeypatch):
    """A copy a restart interrupted must not become a snapshot in anyone's eyes."""
    make_db()
    seed_clock(monkeypatch)
    names = [backup.create() for _ in range(5)]
    crashed = backup.backup_dir() / f"{names[-1]}{backup._PART_SUFFIX}"
    crashed.write_bytes(b"half a database")

    backup.create()  # the sixth must prune .db files and leave the .part alone

    rows = backup.list_backups()
    assert len(rows) == 5
    assert all(".part" not in row["name"] for row in rows)
    assert crashed.read_bytes() == b"half a database"


def test_a_stale_part_file_is_swept_by_the_next_create(db_path, monkeypatch, caplog):
    """A hard kill leaves a ``.part`` no listing and no retention count can see.

    Age is the only safe test: a copy in flight (or another request's
    reservation) is seconds old and must survive.
    """
    make_db()
    seed_clock(monkeypatch)
    directory = backup.backup_dir()
    stale = directory / f"betterposters-20260101-000000{backup._PART_SUFFIX}"
    stale.write_bytes(b"half a database")
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    os.utime(stale, (old.timestamp(), old.timestamp()))

    with caplog.at_level(logging.INFO):
        backup.create()

    assert stale.exists() is False
    assert stale.name in caplog.text


def test_a_fresh_part_file_is_left_alone(db_path, monkeypatch):
    """The sweep must not steal the reservation of a copy running right now."""
    make_db()
    seed_clock(monkeypatch)
    directory = backup.backup_dir()
    running = directory / f"betterposters-20260101-000000{backup._PART_SUFFIX}"
    running.write_bytes(b"a copy in flight")

    backup.create()

    assert running.read_bytes() == b"a copy in flight"


def test_the_snapshot_is_published_only_after_the_copy(db_path, monkeypatch):
    make_db()
    seen = {}
    real_copy = backup._copy

    def observe(source, target):
        seen["target"] = target
        final = Path(str(target)[: -len(backup._PART_SUFFIX)])
        seen["final_exists_during_copy"] = final.exists()
        real_copy(source, target)

    monkeypatch.setattr(backup, "_copy", observe)

    name = backup.create()

    assert seen["target"].name == f"{name}.part"
    assert seen["final_exists_during_copy"] is False
    assert backup.path_for(name).is_file() is True
    assert list(backup.backup_dir().glob("*.part")) == []


def test_a_copy_that_fails_publishes_nothing(db_path, monkeypatch):
    make_db()

    def broken(source, target):
        Path(target).write_bytes(b"half")
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(backup, "_copy", broken)

    with pytest.raises(backup.BackupError):
        backup.create()

    assert backup.list_backups() == []
    assert list(backup.backup_dir().iterdir()) == []


def test_a_collision_that_survives_the_next_second_is_reported(db_path, monkeypatch):
    make_db()
    directory = backup.backup_dir()
    (directory / "betterposters-20260401-000000.db").write_bytes(b"occupied")
    moment = datetime(2026, 4, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(backup, "_utcnow", lambda: moment)
    monkeypatch.setattr(backup, "time", types.SimpleNamespace(sleep=lambda _s: None))

    with pytest.raises(backup.CollisionError):
        backup.create()

    # The part reserved for each failed attempt was dropped again: nothing a
    # later listing could mistake for a snapshot, and nothing to clean up.
    assert sorted(path.name for path in directory.iterdir()) == [
        "betterposters-20260401-000000.db"
    ]


def test_create_can_back_up_another_database(db_path, tmp_path):
    make_db(rows=4)
    other = tmp_path / "instance" / "other.db"
    other.parent.mkdir()
    conn = sqlite3.connect(other)
    try:
        conn.execute("CREATE TABLE posters (item_id TEXT PRIMARY KEY)")
        conn.executemany("INSERT INTO posters VALUES (?)", [("a",), ("b",)])
        conn.commit()
    finally:
        conn.close()

    name = backup.create(db_path=str(other))

    # The snapshot and the default directory both follow the database named by
    # the caller, not config.DB_PATH.
    assert backup.path_for(name, str(other)).parent == other.parent / "backups"
    copy = sqlite3.connect(other.parent / "backups" / name)
    try:
        assert copy.execute("SELECT COUNT(*) FROM posters").fetchone()[0] == 2
    finally:
        copy.close()
    assert backup.list_backups(str(other))[0]["name"] == name
    assert (Path(db_path).parent / "backups").exists() is False


def test_describe_of_a_vanished_snapshot_reports_no_size(db_path):
    backup.backup_dir()

    row = backup.describe("betterposters-20260101-000000.db")

    assert row == {
        "name": "betterposters-20260101-000000.db",
        "size": 0,
        "created_at": "2026-01-01T00:00:00+00:00",
    }

"""Tests for app.tokens: issuing, verifying and revoking API tokens.

Level: unit over a real SQLite file. The unit of interest is the token store -
hashing, the revoked rule, the legacy ``API_TOKEN`` fallback and the in-memory
gate that keeps an authenticated request from writing ``last_used_at`` every
time. Only the module's clock is replaced, so the 60 s window is exercised
without a sleep.

The plaintext of a token never reaches the output: a token created here lives in
a local variable, and every ``tokens.verify`` call is evaluated into ``verified``
before the assertion, because pytest renders the arguments of a call it finds in
a *failing* assertion - and one of those arguments is the token. A wrong-token
case builds its own value from the published prefix.
"""

import sqlite3
import threading
import types
from datetime import datetime, timedelta
from hashlib import sha256

import pytest

from app import config, tokens


@pytest.fixture
def clock(monkeypatch):
    """A controllable ``time.monotonic`` for the 60 s last_used_at gate."""
    now = [1000.0]
    monkeypatch.setattr(tokens, "time", types.SimpleNamespace(monotonic=lambda: now[0]))
    return now


def _last_used(conn, token_id):
    row = conn.execute(
        "SELECT last_used_at FROM api_tokens WHERE id = ?", (token_id,)
    ).fetchone()
    assert row is not None, f"token {token_id!r} is missing from the store"
    return row[0]


def _stamp(conn, token_id, value):
    conn.execute(
        "UPDATE api_tokens SET last_used_at = ? WHERE id = ?", (value, token_id)
    )
    conn.commit()


SENTINEL = "2000-01-01T00:00:00+00:00"


def test_create_returns_the_plaintext_once_and_stores_only_the_hash(token_store):
    row, plaintext = tokens.create(token_store, "laptop")

    # The caller gets metadata only: the hash is not part of the public row.
    assert "token_hash" not in row
    assert set(row) == {
        "id",
        "name",
        "prefix",
        "source",
        "created_at",
        "last_used_at",
        "revoked_at",
    }
    assert row["name"] == "laptop"
    assert row["source"] == "gui"
    assert row["last_used_at"] is None
    assert row["revoked_at"] is None
    # 32 random bytes, base64url, so 43 characters and 8 in the prefix.
    assert len(plaintext) >= 40
    assert row["prefix"] == plaintext[:8]
    # created_at is UTC with an explicit offset, not a naive local timestamp.
    created = datetime.fromisoformat(row["created_at"])
    assert created.tzinfo is not None
    assert created.utcoffset() == timedelta(0)

    stored = token_store.execute(
        "SELECT token_hash FROM api_tokens WHERE id = ?", (row["id"],)
    ).fetchone()[0]
    assert stored == sha256(plaintext.encode("utf-8")).hexdigest()
    assert stored != plaintext

    # Nothing anywhere in the database file is the plaintext: the token exists
    # in the clear only in the value returned to the caller.
    assert plaintext.encode("utf-8") not in _file_bytes(config.DB_PATH)


def _file_bytes(path):
    with open(path, "rb") as handle:
        return handle.read()


def test_create_issues_a_different_token_every_time(token_store):
    _, first = tokens.create(token_store, "one")
    _, second = tokens.create(token_store, "two")

    assert first != second
    verified = tokens.verify(first, token_store)
    assert verified is True
    verified = tokens.verify(second, token_store)
    assert verified is True


def test_verify_accepts_the_plaintext_and_rejects_a_stranger(token_store):
    _, plaintext = tokens.create(token_store, "cli")

    verified = tokens.verify(plaintext, token_store)
    assert verified is True
    verified = tokens.verify(plaintext + "x", token_store)
    assert verified is False
    verified = tokens.verify("definitely-not-a-token", token_store)
    assert verified is False


def test_a_wrong_token_with_the_right_prefix_is_rejected(token_store):
    row, plaintext = tokens.create(token_store, "gui")
    forged = row["prefix"] + "X" * (len(plaintext) - len(row["prefix"]))

    assert forged != plaintext
    verified = tokens.verify(plaintext, token_store)
    assert verified is True
    verified = tokens.verify(forged, token_store)
    assert verified is False


def test_verify_ignores_a_revoked_token(token_store):
    row, plaintext = tokens.create(token_store, "old-laptop")

    assert tokens.revoke(row["id"], token_store) is True

    verified = tokens.verify(plaintext, token_store)
    assert verified is False
    stored = token_store.execute(
        "SELECT revoked_at FROM api_tokens WHERE id = ?", (row["id"],)
    ).fetchone()[0]
    assert stored is not None


def test_revoking_twice_and_revoking_an_unknown_id_report_false(token_store):
    row, _ = tokens.create(token_store, "gui")

    assert tokens.revoke(row["id"], token_store) is True
    assert tokens.revoke(row["id"], token_store) is False
    assert tokens.revoke("no-such-id", token_store) is False


def test_last_used_at_is_written_on_the_first_use_and_then_once_per_minute(
    token_store, clock
):
    row, plaintext = tokens.create(token_store, "gui")

    # First use: the column is still empty, so the write happens immediately.
    clock[0] = 1000.0
    verified = tokens.verify(plaintext, token_store)
    assert verified is True
    first = _last_used(token_store, row["id"])
    assert first is not None

    # An override that the throttle must not touch. Rewinding the column rather
    # than comparing ISO strings keeps "no write" observable at any resolution.
    _stamp(token_store, row["id"], SENTINEL)

    # 30 s later: inside the window, so the request is authenticated without a
    # second write - the sentinel survives.
    clock[0] = 1030.0
    verified = tokens.verify(plaintext, token_store)
    assert verified is True
    assert _last_used(token_store, row["id"]) == SENTINEL

    # 61 s after the first write: the window has passed, the write happens.
    clock[0] = 1061.0
    verified = tokens.verify(plaintext, token_store)
    assert verified is True
    written = _last_used(token_store, row["id"])
    assert written != SENTINEL
    assert datetime.fromisoformat(written).utcoffset() == timedelta(0)


def test_the_last_used_gate_is_per_token(token_store, clock):
    first_row, first = tokens.create(token_store, "one")
    second_row, second = tokens.create(token_store, "two")

    clock[0] = 1000.0
    verified = tokens.verify(first, token_store)
    assert verified is True
    _stamp(token_store, first_row["id"], SENTINEL)

    # A different token has its own window: the first use writes at once.
    verified = tokens.verify(second, token_store)
    assert verified is True
    assert _last_used(token_store, second_row["id"]) is not None
    assert _last_used(token_store, first_row["id"]) == SENTINEL


def test_a_revoked_token_does_not_touch_last_used_at(token_store):
    row, plaintext = tokens.create(token_store, "gui")
    assert tokens.revoke(row["id"], token_store) is True

    verified = tokens.verify(plaintext, token_store)
    assert verified is False
    assert _last_used(token_store, row["id"]) is None


def test_two_concurrent_verifications_write_last_used_at_once(token_store):
    """The gate is a reservation, so two request threads cannot both write.

    A trigger counts the writes: each thread opens its own connection, so there
    is no Python object to instrument instead.
    """
    row, plaintext = tokens.create(token_store, "gui")
    token_store.execute("CREATE TABLE touch_log (n INTEGER)")
    token_store.execute(
        "CREATE TRIGGER log_touch AFTER UPDATE ON api_tokens "
        "BEGIN INSERT INTO touch_log (n) VALUES (1); END"
    )
    token_store.commit()

    results = []
    start = threading.Barrier(2)

    def run():
        start.wait(timeout=5)
        results.append(tokens.verify(plaintext))

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert results == [True, True]
    assert token_store.execute("SELECT COUNT(*) FROM touch_log").fetchone()[0] == 1
    assert _last_used(token_store, row["id"]) is not None


def test_a_refused_audit_write_does_not_deny_a_valid_token(token_store):
    """A read-only store authenticates; only the audit write is lost.

    ``PRAGMA query_only`` turns the last-used UPDATE into a write error, which
    is what a read-only volume or a write lock held elsewhere looks like from
    here. The token is valid and must stay valid - and the gate must not stay
    closed, so the next request records the use.
    """
    row, plaintext = tokens.create(token_store, "gui")
    read_only = sqlite3.connect(config.DB_PATH)
    read_only.execute("PRAGMA query_only = ON")
    try:
        verified = tokens.verify(plaintext, read_only)
        assert verified is True
    finally:
        read_only.close()

    assert _last_used(token_store, row["id"]) is None

    verified = tokens.verify(plaintext, token_store)
    assert verified is True
    assert _last_used(token_store, row["id"]) is not None


def test_an_empty_store_still_accepts_the_legacy_env_token(token_store, monkeypatch):
    monkeypatch.setattr(config, "API_TOKEN", "legacy-env-token")

    assert tokens.has_any(token_store) is False
    verified = tokens.verify("legacy-env-token", token_store)
    assert verified is True
    verified = tokens.verify("legacy-env-tokeN", token_store)
    assert verified is False
    verified = tokens.verify("", token_store)
    assert verified is False


def test_an_empty_store_without_an_env_token_accepts_nothing(token_store, monkeypatch):
    monkeypatch.setattr(config, "API_TOKEN", "")

    verified = tokens.verify("", token_store)
    assert verified is False
    verified = tokens.verify("anything", token_store)
    assert verified is False


def test_a_populated_store_rejects_the_legacy_env_token(token_store, monkeypatch):
    monkeypatch.setattr(config, "API_TOKEN", "legacy-env-token")
    _, plaintext = tokens.create(token_store, "gui")

    # The fallback is for a deployment that has not been migrated to the store
    # yet; once a token exists the store is the only authority.
    verified = tokens.verify("legacy-env-token", token_store)
    assert verified is False
    verified = tokens.verify(plaintext, token_store)
    assert verified is True


def test_a_fully_revoked_store_does_not_resurrect_the_env_token(
    token_store, monkeypatch
):
    monkeypatch.setattr(config, "API_TOKEN", "legacy-env-token")
    row, _ = tokens.create(token_store, "gui")
    assert tokens.revoke(row["id"], token_store) is True

    # Revocation must stick even when it leaves no live token: falling back to
    # the environment here would silently resurrect a token the operator
    # revoked.
    assert tokens.has_any(token_store) is True
    verified = tokens.verify("legacy-env-token", token_store)
    assert verified is False


def test_a_revoked_only_store_rejects_its_own_token(token_store, monkeypatch):
    """The revoked flag is checked after the comparison - and it must be checked.

    Dropping the ``revoked_at is None`` condition in ``_verify`` would make a
    revoked token authenticate while every other test here stayed green.
    """
    monkeypatch.setattr(config, "API_TOKEN", "legacy-env-token")
    row, plaintext = tokens.create(token_store, "gui")
    assert tokens.revoke(row["id"], token_store) is True

    verified = tokens.verify(plaintext, token_store)
    assert verified is False
    verified = tokens.verify("legacy-env-token", token_store)
    assert verified is False


def test_verify_opens_the_configured_database_when_no_connection_is_given(token_store):
    _, plaintext = tokens.create(token_store, "gui")

    # No conn argument: the verifier opens its own connection, the way the API
    # calls it from a request thread.
    verified = tokens.verify(plaintext)
    assert verified is True
    replay = token_store.execute(
        "SELECT last_used_at FROM api_tokens ORDER BY created_at DESC LIMIT 1"
    ).fetchone()[0]
    assert replay is not None


def test_verify_fails_closed_when_the_store_cannot_be_opened(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "API_TOKEN", "legacy-env-token")
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "missing" / "x.db"))

    # A broken store never authenticates - not even through the env fallback,
    # whose answer depends on a query that did not run.
    verified = tokens.verify("legacy-env-token")
    assert verified is False


def test_verify_fails_closed_on_a_closed_connection(token_store):
    _, plaintext = tokens.create(token_store, "gui")
    token_store.close()

    with pytest.raises(sqlite3.ProgrammingError):
        token_store.execute("SELECT 1")

    # The fixture closes it again; closing twice is a no-op for sqlite3.
    verified = tokens.verify(plaintext, token_store)
    assert verified is False


def test_list_tokens_returns_the_public_fields_newest_first(token_store):
    first_row, _ = tokens.create(token_store, "first")
    second_row, _ = tokens.create(token_store, "second")
    assert tokens.revoke(first_row["id"], token_store) is True

    listed = tokens.list_tokens(token_store)

    assert [row["name"] for row in listed] == ["second", "first"]
    assert all("token_hash" not in row for row in listed)
    assert listed[0]["id"] == second_row["id"]
    # Revoked tokens stay visible: the list is an inventory, not a live set.
    assert listed[1]["revoked_at"] is not None


def test_has_any_reflects_the_store(token_store):
    assert tokens.has_any(token_store) is False

    tokens.create(token_store, "gui")

    assert tokens.has_any(token_store) is True

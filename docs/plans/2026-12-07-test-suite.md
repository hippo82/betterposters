# Test suite Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a network-free pytest suite covering the poster-update decision table, the HTTP API, and the four support modules, plus a CI job that runs it on every push.

**Architecture:** Tests live in `tests/`, one file per application module. No production code changes: the suite patches module attributes (`jellyfin.SESSION`, `btttr._session`, `config.*`) with fakes defined in `tests/support.py`. The API is tested over real HTTP against `ThreadingHTTPServer` bound to `127.0.0.1:0`, with a stub `ApiDeps`.

**Tech Stack:** Python 3.13, pytest (plain, no plugins), stdlib `http.server`/`sqlite3`/`urllib`, `requests` (already a runtime dependency) for the API client side, `uv` as the environment manager.

**Spec:** `docs/specs/2026-12-07-test-suite-design.md` (canonical; the `docs/` copies are the published versions)

## Global Constraints

- No changes to application code under `app/`, `main.py`, `entrypoint.py`. If a test reveals a real defect, stop and report it — do not fix the app in this plan.
- Tests must never reach the network. Only `jellyfin.SESSION`, `btttr._session()`, `api.db.log_api_request` and `jellyfin.time.sleep` are patched; every fake records its calls so a vacuous test (fake never used) can be detected.
- No real sleeping: `jellyfin.time.sleep` is patched in every test that can reach `get_fresh_tag`.
- `config` is patched per-attribute (`monkeypatch.setattr(config, "DB_PATH", ...)`). Only `test_config.py` reloads the module.
- Tests may never write to `betterposters.db`, `data/` or the repo root. `config.DB_PATH` is always redirected to `tmp_path`.
- Python 3.13; pytest only, no `responses`, `respx`, `pytest-mock` or coverage plugins. `pytest` is installed into the project venv with `uv pip install pytest` (never system pip).
- The dev dependency group goes in `pyproject.toml`, which is gitignored in this repo — the edit is local-only by design.
- Work happens on branch `tests/test-suite`. Do not push and do not merge.
- The whole suite must pass offline with `uv run --no-sync pytest -q`.

## Review Focus

- A Jellyfin item whose `ProviderIds` has an empty-string `Imdb` — must be treated as "no IMDb id": not fetched, not counted, not pruned. Owned by Task 5.
- A library with Seasons but no Series item — Seasons get no IMDb id, nothing is updated, run returns 0 and does not crash. Owned by Task 5.
- A btttr 200 response without an `ETag` header — the previous etag must be kept in the DB (`new_etag or db_etag`), otherwise the next run re-downloads forever. Owned by Task 5.
- A 200 response with an empty body — upload is still attempted with `b""`, no crash. Owned by Task 5.
- Two `/refresh` requests in flight at once — exactly one `run_once` runs; the other gets `202 already running`. Owned by Task 6.

---

### Task 1: Harness and SQLite persistence

**Files:**
- Create: `pytest.ini`
- Create: `tests/conftest.py`
- Create: `tests/test_db.py`
- Modify: `pyproject.toml` (add dev group)

**Interfaces:**
- Consumes: `app.db.init_db() -> sqlite3.Connection`, `app.db.save_poster(conn, item_id, imdb_id, image_tag, source_etag) -> None`, `app.db.log_api_request(endpoint, method, status) -> None`, `app.config.DB_PATH`.
- Produces: fixture `db_path` (str path to a temp DB, `config.DB_PATH` already patched); fixture `reset_config` (autouse, snapshots and restores every `config` attribute); helper `fetch_one(path, sql)`; the `tests/` package layout every later task extends.

- [ ] **Step 1: Create the harness**

`pytest.ini`:
```ini
[pytest]
testpaths = tests
pythonpath = .
```

Add to `pyproject.toml` under `[project]`:
```toml
[dependency-groups]
dev = ["pytest>=8"]
```

Install: `uv pip install pytest`.

- [ ] **Step 2: Write `tests/conftest.py`**

```python
import sqlite3

import pytest

from app import config

_CONFIG_KEYS = [k for k in vars(config) if k.isupper()]


@pytest.fixture(autouse=True)
def reset_config(monkeypatch):
    """Snapshot and restore every upper-case config attribute."""
    saved = {k: getattr(config, k) for k in _CONFIG_KEYS}
    yield
    for k, v in saved.items():
        setattr(config, k, v)


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = str(tmp_path / "test.db")
    monkeypatch.setattr(config, "DB_PATH", path)
    return path


def fetch_all(path, sql, params=()):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()
```

- [ ] **Step 3: Write `tests/test_db.py`**

Six tests, each with the assertion that makes it non-vacuous:

```python
def test_init_db_creates_posters_table(db_path):
    conn = db.init_db(); conn.close()
    cols = [r[1] for r in fetch_all(db_path, "PRAGMA table_info(posters)")]
    assert cols == ["item_id", "imdb_id", "image_tag", "source_etag", "updated_at"]
```

```python
def test_init_db_migrates_legacy_table_without_source_etag(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE posters (item_id TEXT PRIMARY KEY, imdb_id TEXT, "
                 "image_tag TEXT, updated_at TEXT)")
    conn.commit(); conn.close()
    db.init_db().close()
    assert "source_etag" in [r[1] for r in fetch_all(db_path, "PRAGMA table_info(posters)")]
```

```python
def test_save_poster_upserts_single_row(db_path):
    conn = db.init_db()
    db.save_poster(conn, "a", "tt1", "tag1", '"e1"')
    db.save_poster(conn, "a", "tt1", "tag2", '"e2"')
    rows = fetch_all(db_path, "SELECT item_id, image_tag, source_etag FROM posters")
    assert rows == [("a", "tag2", '"e2"')]
```

```python
def test_save_poster_refreshes_updated_at(db_path):
    conn = db.init_db()
    db.save_poster(conn, "a", "tt1", "tag1", None)
    first = fetch_all(db_path, "SELECT updated_at FROM posters")[0][0]
    db.save_poster(conn, "a", "tt1", "tag1", None)
    second = fetch_all(db_path, "SELECT updated_at FROM posters")[0][0]
    assert second >= first and first.endswith("+00:00")
```

```python
def test_log_api_request_increments_existing_aggregate(db_path):
    db.log_api_request("/status", "GET", 200)
    db.log_api_request("/status", "GET", 200)
    assert fetch_all(db_path, "SELECT count FROM api_stats") == [(2,)]
```

```python
def test_log_api_request_separates_rows_and_swallows_errors(db_path, tmp_path, monkeypatch):
    db.log_api_request("/status", "GET", 200)
    db.log_api_request("/status", "POST", 202)
    assert fetch_all(db_path, "SELECT method, status, count FROM api_stats ORDER BY method") == [
        ("GET", 200, 1), ("POST", 202, 1)]
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path))  # a directory, not a file
    db.log_api_request("/status", "GET", 200)  # must not raise
```

- [ ] **Step 4: Run and verify**

Run: `uv run --no-sync pytest -q`
Expected: `6 passed`. If a test fails, the failure is either a wrong assumption in the test or a real defect — report it, do not edit `app/`.

- [ ] **Step 5: Commit**

```bash
git checkout -b tests/test-suite
git add pytest.ini tests/ && git commit -m "test: add pytest harness and db tests"
```

---

### Task 2: Configuration parsing

**Files:**
- Create: `tests/test_config.py`

**Interfaces:**
- Consumes: module-level attributes of `app.config` (`SERVER_URL`, `UPDATE_SEASONS`, `RUN_INTERVAL_MINUTES`, `CHECK_WORKERS`, `API_PORT`, `API_TOKEN`).
- Produces: nothing consumed by later tasks; later tasks rely only on `reset_config` restoring integrity after these reloads.

- [ ] **Step 1: Write the tests**

`chdir` to `tmp_path` alone does not stop the repository `.env` being loaded:
`find_dotenv()` searches upwards from `app/config.py`, not from the cwd. The
helper therefore also disables dotenv loading via `PYTHON_DOTENV_DISABLED`
(honoured by `python-dotenv>=1.2`), clears the variables it sets, then reloads
the module.

```python
def _reload(monkeypatch, tmp_path, **env):
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    monkeypatch.chdir(tmp_path)
    for key in ("SERVER_URL", "API_KEY", "UPDATE_SEASONS", "RUN_INTERVAL_MINUTES",
                "CHECK_WORKERS", "API_PORT", "API_TOKEN", "DB_PATH"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return importlib.reload(config)
```

```python
def test_defaults(monkeypatch, tmp_path):
    c = _reload(monkeypatch, tmp_path)
    assert (c.SERVER_URL, c.POSTER_LANG, c.UPDATE_SEASONS, c.RUN_INTERVAL_MINUTES,
            c.CHECK_WORKERS, c.API_PORT, c.IDS_CHUNK) == \
           ("", "en", True, 0, 10, "", 100)
```

```python
@pytest.mark.parametrize("value", ["0", "false", "no", ""])
def test_update_seasons_falsey_values(monkeypatch, tmp_path, value):
    assert _reload(monkeypatch, tmp_path, UPDATE_SEASONS=value).UPDATE_SEASONS is False
```

```python
def test_server_url_trailing_slash_stripped(monkeypatch, tmp_path):
    assert _reload(monkeypatch, tmp_path, SERVER_URL="https://x/jellyfin/").SERVER_URL \
        == "https://x/jellyfin"
```

```python
def test_empty_numeric_env_falls_back_to_int_defaults(monkeypatch, tmp_path):
    c = _reload(monkeypatch, tmp_path, RUN_INTERVAL_MINUTES="", CHECK_WORKERS="")
    assert (c.RUN_INTERVAL_MINUTES, c.CHECK_WORKERS) == (0, 10)
```

- [ ] **Step 2: Run and verify**

Run: `uv run --no-sync pytest -q tests/test_config.py`
Expected: `7 passed` (4 functions, one parametrized four times). Then run the whole suite to confirm the reloaded module did not leak into Task 1's tests: `uv run --no-sync pytest -q` → `13 passed`.

- [ ] **Step 3: Commit**

```bash
git add tests/test_config.py && git commit -m "test: cover config parsing and defaults"
```

---

### Task 3: btttr.cc source client

**Files:**
- Create: `tests/test_btttr.py`
- Create: `tests/support.py` (the `FakeResponse`/`FakeSession` fakes)
- Modify: `tests/conftest.py` (add `reset_btttr_cache` autouse fixture)

**Interfaces:**
- Consumes: `app.btttr.fetch_poster(imdb_id, etag=None) -> tuple[str, bytes|None, str|None]`, `app.btttr.clear_cache()`, `app.btttr._session()`, `app.config.POSTER_LANG`.
- Produces: `FakeResponse` and `FakeSession` classes in `tests/support.py`, consumed by Tasks 4 and 6 as well:
  - `FakeResponse(status_code, content=b"", headers=None, json_data=None)` with attributes `status_code`, `content`, `headers` (dict, `{}` default), `text` (str), and method `json()` returning `json_data`.
  - `FakeSession(responses)` — `responses` is a list consumed in order by `get`; `post` consumes `post_responses`; both append `{"method", "url", "headers", "params", "data"}` to `self.calls` and return the next item. Empty queue raises `AssertionError("unexpected request …")`.

- [ ] **Step 1: Add the fakes and the cache-reset fixture**

Create `tests/support.py` with the two fake classes and append the cache-reset
fixture to `tests/conftest.py`. The fakes live in `tests/support.py` because
pytest loads `conftest.py` twice — once as a plugin and once as a module — so
classes defined there can be imported under two identities:

```python
@pytest.fixture(autouse=True)
def reset_btttr_cache():
    btttr.clear_cache()
    yield
    btttr.clear_cache()
```

- [ ] **Step 2: Write `tests/test_btttr.py`**

```python
@pytest.fixture
def fake(monkeypatch):
    session = FakeSession([])
    monkeypatch.setattr(btttr, "_session", lambda: session)
    return session
```

- `test_304_returns_unchanged` — response `FakeResponse(304)`; `assert fetch_poster("tt1", '"abc"') == ("unchanged", None, '"abc"')`; `assert fake.calls[0]["headers"] == {"If-None-Match": '"abc"'}`
- `test_200_returns_changed_with_bytes_and_etag` — `FakeResponse(200, content=b"jpg", headers={"ETag": '"new"'})`; `assert fetch_poster("tt1") == ("changed", b"jpg", '"new"')`; `assert fake.calls[0]["headers"] == {}`
- `test_404_and_500_return_error` — parametrized `[404, 500]`; result `("error", None, None)`; `assert fake.calls` is non-empty
- `test_network_exception_returns_error_without_raising` — `FakeSession` whose `get` raises `requests.exceptions.ConnectionError`; result `("error", None, None)`
- `test_url_uses_poster_lang` — `monkeypatch.setattr(config, "POSTER_LANG", "pl")`; `assert fake.calls[0]["url"] == "https://btttr.cc/poster/imdb/poster-default/tt1.jpg?lang=pl"`
- `test_result_is_cached_per_key` — two `fetch_poster("tt1", '"a"')` calls, `FakeResponse(304)` queued once; `assert len(fake.calls) == 1`
- `test_clear_cache_forces_refetch` — call, `clear_cache()`, call again; `assert len(fake.calls) == 2`
- `test_error_is_cached_too` — two `fetch_poster("tt1")` with a 404 queued once; `assert len(fake.calls) == 1`

- [ ] **Step 3: Run and verify**

Run: `uv run --no-sync pytest -q tests/test_btttr.py` → `9 passed` (one parametrized twice). Then `uv run --no-sync pytest -q` → `22 passed`.

- [ ] **Step 4: Commit**

```bash
git add tests/support.py tests/conftest.py tests/test_btttr.py && git commit -m "test: cover btttr conditional GET and cache"
```

---

### Task 4: Jellyfin client

**Files:**
- Create: `tests/test_jellyfin.py`
- Modify: `tests/conftest.py` (add `no_sleep` autouse fixture)

**Interfaces:**
- Consumes: `app.jellyfin.get_media_items() -> list|None`, `_attach_series_imdb(items)`, `fetch_fresh_tags(ids) -> dict|None`, `get_fresh_tag(item_id, previous_tag=None) -> str|None`, `upload_image(item_id, image_bytes) -> bool`, `app.jellyfin.SESSION`, `app.config.UPDATE_SEASONS`, `app.config.IDS_CHUNK`.
- Produces: `no_sleep` fixture; reused by Task 5.

- [ ] **Step 1: Add the `no_sleep` fixture**

```python
@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(jellyfin, "time", types.SimpleNamespace(sleep=lambda s: None))
```

(The module imports `time` directly, so patch the attribute `jellyfin.time`.)

- [ ] **Step 2: Write `tests/test_jellyfin.py`**

Local helper for an item:

```python
def item(item_id, itype="Movie", name="X", imdb=None, series_id=None, index=1, tag=None):
    return {"Id": item_id, "Type": itype, "Name": name,
            "ProviderIds": {"Imdb": imdb} if imdb else {},
            "IndexNumber": index, "SeriesId": series_id,
            "ImageTags": ({"Primary": tag} if tag else {})}
```

`get_media_items`:
- `test_include_types_include_season_when_enabled` — `UPDATE_SEASONS=True`; assert `fake.calls[0]["params"]["IncludeItemTypes"] == "Movie,Series,Season"`
- `test_include_types_exclude_season_when_disabled` — `UPDATE_SEASONS=False`; assert `== "Movie,Series"`
- `test_returns_none_on_http_error` — `FakeResponse(500, json_data={})` → `None`
- `test_returns_none_on_network_error` — `ConnectionError` → `None`
- `test_season_inherits_series_imdb` — series `tt9`, season with `series_id="s1"`; `assert items[1]["ProviderIds"]["Imdb"] == "tt9"`
- `test_season_without_index_number_is_left_alone` — `index=None`; `assert items[1]["ProviderIds"] == {}`
- `test_season_with_series_lacking_imdb_is_left_alone` — series without Imdb; `assert items[1]["ProviderIds"] == {}`
- `test_season_with_empty_imdb_string_is_left_alone` — series `imdb=""`; `assert items[1]["ProviderIds"] == {}`

`fetch_fresh_tags`:
- `test_chunks_ids` — 250 ids, `IDS_CHUNK=100`; `assert len(fake.calls) == 3`; `assert len(fake.calls[0]["params"]["Ids"].split(",")) == 100`
- `test_failing_chunk_is_skipped` — two chunks: first raises, second returns one item; `assert result == {"b": "tag"}`
- `test_all_chunks_failing_returns_none` — every call raises; `assert fetch_fresh_tags(["a"]) is None`
- `test_empty_input_returns_empty_dict` — `assert fetch_fresh_tags([]) == {}`

`get_fresh_tag`:
- `test_returns_tag_when_changed` — first response tag `"new"`, previous `"old"`; `assert result == "new"` and `assert len(fake.calls) == 1`
- `test_retries_past_unchanged_tag` — responses `["old", "old", "new"]`; `assert result == "new"`; `assert len(fake.calls) == 3`
- `test_returns_none_after_five_attempts` — five `"old"` responses; `assert result is None`; `assert len(fake.calls) == 5`

`upload_image`:
- `test_posts_base64_with_token` — `assert fake.calls[0]["data"] == base64.b64encode(b"jpg").decode()`; `assert 'Token=' in fake.calls[0]["headers"]["Authorization"]`; returns `True` for 200 and for 204 (parametrized)
- `test_returns_false_on_rejected_upload` — `FakeResponse(400, ...)`; `assert upload_image("a", b"jpg") is False`
- `test_returns_false_on_network_error` — raises; `assert ... is False`

- [ ] **Step 3: Run and verify**

Run: `uv run --no-sync pytest -q tests/test_jellyfin.py` → `19 passed`. Then `uv run --no-sync pytest -q` → `41 passed`.

- [ ] **Step 4: Commit**

```bash
git add tests/conftest.py tests/test_jellyfin.py && git commit -m "test: cover jellyfin client behaviours"
```

---

### Task 5: The run_once decision table

**Files:**
- Create: `tests/test_main_run_once.py`
- Modify: `tests/conftest.py` (add `reset_run_state` autouse fixture)

**Interfaces:**
- Consumes: `app.main.run_once(force, reason="scheduled") -> int`, `app.main.last_result`, `app.main.shutdown_event`, `app.db.init_db`, `app.db.save_poster`, `app.btttr.fetch_poster`, `app.jellyfin.*`.
- Produces: fixture `run_env` returning a `RunEnv` object with a `calls` list and stubs attached, used by every test in this task:

```python
class RunEnv:
    items          # list returned by get_media_items
    fresh_tags     # dict returned by fetch_fresh_tags (None -> unreachable)
    posters        # callable(imdb_id, etag) -> (status, bytes, etag)
    upload_ok      # bool returned by upload_image
    fresh_tag      # value returned by get_fresh_tag
    calls          # dict of lists: "fetch", "upload", "fresh_tag"
```

- [ ] **Step 1: Add `reset_run_state` and `run_env`**

```python
@pytest.fixture(autouse=True)
def reset_run_state():
    main.shutdown_event.clear()
    main.last_result.clear()
    main.last_result.update({k: None for k in _LAST_RESULT_KEYS})
    yield
    main.shutdown_event.clear()
```

`run_env` patches `jellyfin.get_media_items`, `jellyfin.fetch_fresh_tags`,
`jellyfin.upload_image`, `jellyfin.get_fresh_tag` and `btttr.fetch_poster` with
recording stubs, and sets `config.RUN_INTERVAL_MINUTES` to the given value.

- [ ] **Step 2: Write the tests**

Seed helper: `seed(db_path, item_id, image_tag, etag)` reuses `db.init_db()`.

| Test | Setup | Assertions |
|---|---|---|
| `test_new_item_is_uploaded` | one Movie, no DB row, source `("changed", b"jpg", '"e1"')` | returns 0; `upload` called with `("m1", b"jpg")`; DB row `("tt1", 'e1')`; `last_result["updated"] == 1` |
| `test_new_item_records_fresh_tag` | `fresh_tag="tag2"`, `fresh_tags={"m1": "tag1"}` | DB `image_tag == "tag2"` |
| `test_unchanged_and_same_tag_is_skipped` | DB row tag `t1`/etag `e1`; `fresh_tags={"m1":"t1"}`; source 304 | no upload; `last_result["skipped"] == 1` and `["updated"] == 0` |
| `test_unchanged_but_tag_changed_is_restored` | DB tag `t1`; `fresh_tags={"m1":"t9"}`; first call 304, second 200 | `fetch` called twice, second with etag `None`; one upload; `updated == 1` |
| `test_source_error_counts_as_error_for_movie` | source `("error", None, None)`, type Movie | `errors == 1`, `errors_movies == 1`; no upload; `caplog` contains `Update failed: Movie` |
| `test_source_error_counts_as_skipped_for_season` | type Season | `skipped == 1`, `errors == 0` |
| `test_item_without_imdb_is_ignored` | `ProviderIds={"Imdb": ""}` on a Movie, DB row exists | `fetch` never called; `updated == skipped == errors == 0`; DB row still present |
| `test_force_fetches_without_etag` | DB etag `e1`, `force=True`, source `("changed", b"x", '"e2"')` | `fetch` called with `(imdb_id, None)`; upload happens; `updated == 1` |
| `test_force_logs_error_when_upload_fails` | `upload_ok=False`, `force=True` | `errors == 1`; DB row untouched |
| `test_upload_failure_on_changed_source_counts_as_error` | non-force, `upload_ok=False`, source 200 | `errors == 1`; no DB row |
| `test_missing_etag_keeps_previous_etag` | DB etag `e1`, source `("changed", b"x", None)` | DB `source_etag == "e1"` |
| `test_empty_body_is_still_uploaded` | source `("changed", b"", None)`, no DB row | `upload` called with `b""`; `updated == 1` |
| `test_jellyfin_unreachable_returns_1_without_pruning` | `get_media_items` → `None`, stale DB row seeded | returns 1; stale row still present; `errors == 1` |
| `test_tag_fetch_failure_returns_1_without_pruning` | `fresh_tags=None`, stale row seeded | returns 1; stale row present |
| `test_prunes_rows_missing_from_library` | two DB rows, library has one | returns 0; pruned row absent |
| `test_shutdown_stops_processing_but_still_prunes` | `shutdown_event.set()` before call, stale row seeded | no `upload` calls; stale row pruned |
| `test_last_result_reports_totals_and_next_run` | `RUN_INTERVAL_MINUTES=0`, one upload, one skip | `last_result["next_run_at"] is None`; `duration_seconds` is `int`; `last_run` parses with `datetime.fromisoformat` |
| `test_next_run_at_is_set_in_continuous_mode` | `RUN_INTERVAL_MINUTES=60` | `last_result["next_run_at"]` is an ISO string in the future |
| `test_unicode_item_name_logs_without_error` | `Name="Żółć 日本語"`, source error | `caplog` contains `Żółć`; no exception |
| `test_seasons_only_library_is_a_noop` | library has one Season with no series, no DB | returns 0; no fetch, no upload, `updated == 0` |

- [ ] **Step 3: Run and verify**

Run: `uv run --no-sync pytest -q tests/test_main_run_once.py` → `22 passed`. Then `uv run --no-sync pytest -q` → `63 passed`.

- [ ] **Step 4: Commit**

```bash
git add tests/conftest.py tests/test_main_run_once.py && git commit -m "test: cover run_once decision table"
```

---

### Task 6: HTTP API over real sockets

**Files:**
- Create: `tests/test_api.py`
- Modify: `tests/conftest.py` (add `api_state` autouse fixture)

**Interfaces:**
- Consumes: `app.api.ApiHandler`, `app.api.ApiDeps(run_once, sync_lock, last_result, start_time)`, `app.api._metrics_text(result, start_time)`, `app.api._auth_failures/_refresh_hits/_status_hits/_refresh_global`, `app.config.API_TOKEN` and the limit settings.
- Produces: fixture `server` yielding `(base_url, deps)` where `deps.run_once` records calls and sets a `threading.Event`; `base_url` is `http://127.0.0.1:<port>`.

- [ ] **Step 1: Add `api_state` autouse fixture**

```python
API_LOG_CALLS = []


@pytest.fixture(autouse=True)
def api_state(monkeypatch):
    API_LOG_CALLS.clear()
    for store in (api._auth_failures, api._refresh_hits, api._status_hits, api._refresh_global):
        store.clear()
    monkeypatch.setattr(api.db, "log_api_request", lambda **kw: API_LOG_CALLS.append(kw))
    monkeypatch.setattr(config, "API_TOKEN", "secret")
    monkeypatch.setattr(config, "API_RATE_LIMIT", 100)
    monkeypatch.setattr(config, "API_GLOBAL_REFRESH_LIMIT", 100)
    monkeypatch.setattr(config, "API_STATUS_RATE_LIMIT", 100)
    monkeypatch.setattr(config, "AUTH_FAIL_LIMIT", 5)
```

Patching `api.db.log_api_request` keeps the repo's `betterposters.db` untouched and lets tests assert that `/health` is not recorded. Limits are raised here so they only apply where a test lowers them.

- [ ] **Step 2: Write `tests/test_api.py`**

`server` fixture:

```python
@pytest.fixture
def server():
    deps = FakeDeps()
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), api.ApiHandler)
    httpd.deps = deps
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", deps
    httpd.shutdown(); httpd.server_close()
```

`FakeDeps.run_once(force, reason)` appends `(force, reason)` to `deps.calls`, sets `deps.called`, returns 0. `sync_lock` is a real `threading.Lock()`.

| Test | Request | Assertion |
|---|---|---|
| `test_health_from_loopback` | `GET /health` | 200, `uptime_seconds` int; `API_LOG_CALLS == []` |
| `test_health_rejected_for_non_loopback` | `object.__new__(api.ApiHandler)` with `client_address=("10.0.0.5", 1)` | `_is_loopback()` is False |
| `test_status_requires_token` | `GET /status` | 401 |
| `test_status_accepts_three_token_channels` | parametrized: header `X-API-Token`, `Authorization: Bearer`, `?token=` | 200 and body has `updated` key |
| `test_status_rejects_wrong_token_then_locks_out` | `AUTH_FAIL_LIMIT=3`; two wrong tokens, third wrong | 401, 401, 403 with `Retry-After: 600` |
| `test_correct_token_clears_failed_attempts` | 2 wrong (limit 3), correct, 2 wrong | 401, 401, 200, 401, 401 |
| `test_refresh_starts_run_once` | `POST /refresh` with token | 202 `refresh started`; `deps.called.wait(2)` is True; `deps.calls == [(False, "api")]` |
| `test_refresh_returns_202_when_run_in_progress` | acquire `deps.sync_lock` first | 202 `already running`; `deps.calls == []` |
| `test_one_run_for_two_concurrent_refreshes` | two threads posting simultaneously; `run_once` sleeps 0.2 s inside | exactly one `(False, "api")` in `deps.calls`; one response is `already running` |
| `test_refresh_per_client_rate_limit` | `API_RATE_LIMIT=1`; two posts | second is 429 |
| `test_refresh_global_rate_limit` | `API_GLOBAL_REFRESH_LIMIT=1`, `API_RATE_LIMIT=10`; two posts with different `X-Forwarded-For` | second is 429 with `global rate limit exceeded` |
| `test_status_rate_limit` | `API_STATUS_RATE_LIMIT=1`; two GETs | second is 429 |
| `test_unsupported_method_returns_405` | `PUT /status` | 405 and `Allow: GET, POST` |
| `test_unknown_path_returns_404` | `GET /nope` | 404 |
| `test_metrics_content_type_and_labels` | `GET /metrics` | `text/plain; version=0.0.4`; body contains `betterposters_updated 3`, `{type="movie"}`, `# TYPE betterposters_errors gauge` |
| `test_metrics_text_formats_missing_values_as_zero` | call `_metrics_text({}, 0.0)` | contains `betterposters_updated 0`, `last_run_timestamp_seconds 0` |
| `test_api_disabled_without_token` | `API_TOKEN=""` | `/status` returns 503 |

- [ ] **Step 3: Run and verify**

Run: `uv run --no-sync pytest -q tests/test_api.py` → `23 passed`. Then `uv run --no-sync pytest -q` → `86 passed`. Confirm no `betterposters.db` mtime change: `git status --short` shows only `tests/`.

- [ ] **Step 4: Commit**

```bash
git add tests/conftest.py tests/test_api.py && git commit -m "test: cover HTTP API auth, limits and metrics"
```

---

### Task 7: CI workflow and documentation

**Files:**
- Create: `.github/workflows/tests.yml`
- Create: `docs/specs/2026-12-07-test-suite-design.md` (copy of the approved design)
- Create: `docs/plans/2026-12-07-test-suite.md` (copy of this plan)
- Modify: `README.md` (add a short "Tests" section after "Project layout")

**Interfaces:**
- Consumes: the whole suite.
- Produces: nothing consumed by code.

- [ ] **Step 1: Write the workflow**

```yaml
name: Tests

on:
  push:
  pull_request:

jobs:
  pytest:
    runs-on: ubuntu-latest
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.13"
      - run: pip install pytest requests python-dotenv
      - run: pytest -q
```

The YAML was checked once when written by parsing it:

```bash
python -c "import yaml; yaml.safe_load(open('.github/workflows/tests.yml')); print('yaml ok')"
```

PyYAML exists only in the local environment and is not a declared dependency, so this parse check is a one-off and is not repeated in Step 4.

- [ ] **Step 2: Add the README section**

```markdown
## Tests

The suite runs offline (no Jellyfin or btttr.cc access required). From a fresh
clone, which has no virtual environment and no published project manifest:

```bash
uv venv
uv pip install pytest requests python-dotenv
uv run --no-sync pytest -q
```

On a fresh clone `--no-sync` is harmless — there is no project environment to
sync. It is passed so that running from a directory that holds the local,
gitignored `pyproject.toml` avoids a resolve/sync against that manifest, which
needs the registry and can rewrite the venv. CI
(`.github/workflows/tests.yml`) runs `pip install pytest requests python-dotenv`
followed by `pytest -q` on every push and pull request.
```

- [ ] **Step 3: Copy the documents**

```bash
mkdir -p docs/specs docs/plans
cp .plans/2026-12-07-test-suite-design.md docs/specs/2026-12-07-test-suite-design.md
cp .plans/2026-12-07-test-suite.md docs/plans/2026-12-07-test-suite.md
```

`.plans/` stays in place (it is excluded via `.git/info/exclude`) and is not published.

- [ ] **Step 4: Verify the suite still passes**

The virtual environment already exists from Tasks 1–6. From the repo root:

```bash
uv run --no-sync pytest -q
```

Expected: `90 passed`.

- [ ] **Step 5: Commit**

```bash
git add .github/workflows/tests.yml README.md docs/ && git commit -m "ci: run test suite on every push; document tests"
```

---

## Self-Review

**Spec coverage:** every section of the design maps to a task — layout and fixtures (Task 1, extended by 3–6), `test_db` (1), `test_config` (2), `test_btttr` (3), `test_jellyfin` (4), `test_main_run_once` (5), `test_api` (6), tooling/CI/README (7). Non-goals are respected: no `app/` edits appear in any task.

**Step scan:** each step names the file, the test names and the assertions that make the test non-vacuous. No step says "handle edge cases" or leaves a name undefined; the `FakeSession`/`FakeResponse`/`RunEnv`/`FakeDeps` interfaces are defined in the task that introduces them.

**Type consistency:** `fetch_poster` always returns `(status, bytes|None, etag|None)`; `upload_image` always returns `bool`; `fetch_fresh_tags` returns `dict` or `None`; `run_once` returns `int` (error count). Test-name prefixes match their module under test.

**Review Focus:** five uncovered inputs listed at the top, each pinned to an owning task —
empty `Imdb` string (Task 5), seasons-only library (Task 5), 200 without `ETag` (Task 5), empty body (Task 5), two concurrent refreshes (Task 6).

**Proportion:** the plan is roughly twice the design's length, and most of it is table rows rather than code, so an implementer still writes the bodies.

## Notes for the executor

- Run `uv run --no-sync pytest -q` after every task; a task is not done until the cumulative count matches the number stated in it.
- Any test that fails on first run means either a wrong assumption or a real defect in `app/`. Stop and report, do not "fix" the app.
- Do not commit `pyproject.toml` (gitignored) and do not push the branch.

---

## Deviations during execution

- Task 1: `pytest.ini` has no `addopts = -q`. It was removed so the `-q` already
  present in the verification commands is not doubled.
- Task 2: `chdir` to `tmp_path` does not prevent the repository `.env` being
  loaded — `find_dotenv()` searches upwards from `app/config.py`. The helper
  sets `PYTHON_DOTENV_DISABLED=1`, honoured by `python-dotenv>=1.2`.
- Task 3: `FakeResponse` and `FakeSession` live in `tests/support.py`, not
  `conftest.py`. pytest loads `conftest.py` twice (plugin and module), which
  produced the Task 3 finding; the fakes are imported from a single module.
- Test counts were corrected during execution: Task 5 → 22, Task 6 → 23,
  cumulative total 90. The last four tests came from the whole-branch review
  wave: the cache-clear contract test and three truthy `UPDATE_SEASONS` cases.

# Test suite for BetterPosters — design

Date: 2026-12-07
Status: proposed (awaiting approval)

## Intent

The application has no automated tests. Every change to the update logic (which
posters get uploaded, when a poster is restored, when rows are pruned) or to the
optional HTTP API (auth, lockout, rate limits) is currently verified by hand
against a real Jellyfin instance. The goal is a fast, network-free suite that
catches regressions in exactly those two areas and runs in CI on every push.

## Goals

1. Cover the `run_once` decision table in `app/main.py` — the place where a
   silent regression would overwrite posters or skip updates.
2. Cover the security-relevant behaviour of `app/api.py` through a real HTTP
   server on an ephemeral port: token channels, failed-attempt lockout, rate
   limits, method rejection, loopback-only health, Prometheus output.
3. Cover the small modules (`db`, `btttr`, `jellyfin`, `config`) where a changed
   return contract breaks `run_once` silently.
4. Run in GitHub Actions on every push, without network access to Jellyfin or
   btttr.cc.

## Non-goals

- No changes to production code. Tests patch module attributes
  (`jellyfin.SESSION`, `config.*`, `btttr._session`).
- No coverage threshold, mutation testing or property-based tests.
- No test for `entrypoint.py` (privilege drop) or the Docker image.
- No fake Jellyfin/btttr HTTP servers (approach C, rejected).
- No refactor to dependency injection; that would be a separate change.

## Approaches considered

**A. Unit only.** Monkeypatch `requests.Session`, temp SQLite file. Cheapest,
but leaves the API's real request path (headers, 405, `Retry-After`, content
type) untested.

**B. Unit + API end-to-end — chosen.** As A, plus `ThreadingHTTPServer` bound to
`127.0.0.1:0` with stub `ApiDeps`, exercised over real HTTP. Auth, lockout and
limits are security-relevant and cost little through a socket.

**C. Unit + stub upstream servers.** Local HTTP servers imitating Jellyfin and
btttr.cc, driving `run_once` over real HTTP. Closest to production wiring, but
the stubs become untested code and roughly double the effort; the upstream
protocol is two endpoints, so a fake Session gives nearly the same confidence.

## Test layout

```
pytest.ini                  # testpaths = tests, pythonpath = .
tests/conftest.py           # shared fixtures
tests/test_db.py
tests/test_btttr.py
tests/test_jellyfin.py
tests/test_main_run_once.py
tests/test_api.py
tests/test_config.py
```

### Fixtures (`tests/conftest.py`)

- `db_path` — `tmp_path / "test.db"`, monkeypatched onto `config.DB_PATH`.
- `fake_session` — object with `get`/`post` recording calls and returning
  scripted responses (`status_code`, `content`, `headers`, `json()`, `text`).
- `reset_module_state` (autouse) — clears `btttr` cache, `api` rate/auth stores,
  `main.shutdown_event`, `main.last_result`; restores `config` values.
- `no_sleep` — patches `jellyfin.time.sleep`, so `get_fresh_tag` retries do not
  cost real seconds.

### `test_db.py` (~6 tests)

Schema creation; `source_etag` migration on a legacy table; `save_poster` keeps
one row and refreshes `updated_at`; `log_api_request` increments an existing
aggregate row; separate rows per (endpoint, method, status); errors from
`sqlite3` are swallowed when the path is invalid.

### `test_btttr.py` (~8 tests)

304 → `("unchanged", None, etag)`; 200 → `("changed", bytes, ETag)`; 404 and 500
→ `("error", None, None)`; `RequestException` → error, no raise; `If-None-Match`
sent only with an etag; `lang` follows `config.POSTER_LANG`; identical
`(imdb_id, etag)` fetched once; `clear_cache` forces a refetch.

### `test_jellyfin.py` (~12 tests)

`get_media_items`: include list respects `UPDATE_SEASONS`; `None` on
`RequestException` and on non-200; a Season inherits its series IMDb id; a
Season without `IndexNumber` is untouched; a Season whose series has no IMDb id
is untouched. `fetch_fresh_tags`: chunking at `IDS_CHUNK`; failing chunk skipped;
all chunks failing → `None`; empty input → `{}`. `get_fresh_tag`: returns a
changed tag, retries past an identical one, `None` after 5 attempts.
`upload_image`: base64 body, `Authorization` header, 200/204 → `True`, 400 →
`False` without raising.

### `test_main_run_once.py` (~15 tests) — the core table

Driven with `btttr.fetch_poster`, `jellyfin.upload_image`,
`jellyfin.get_fresh_tag`, `jellyfin.fetch_fresh_tags` stubbed:

| Scenario | Expected |
|---|---|
| item not in DB, source 200 | uploaded, row written with new etag |
| unchanged (304) and tag matches DB | skipped, no upload, no DB write |
| unchanged (304) but tag differs (Jellyfin replaced it) | refetch without etag, upload, row updated |
| source error, Movie/Series | error logged, `errors` incremented |
| source error, Season | counted as `skipped`, not `errors` |
| item without IMDb id | not fetched, not counted, not pruned |
| `force=True` | unconditional fetch, upload on change |
| upload returns `False` | `errors` incremented, DB untouched |
| `get_fresh_tag` returns `None` | previous tag stored |
| Jellyfin library unreachable | returns 1, no pruning, error published |
| tag fetch returns `None` | returns 1, no pruning |
| run prunes rows missing from the library | row deleted |
| shutdown set mid-run | remaining items untouched, pruning still runs |
| `last_result` publication | totals, per-type split, duration |
| `next_run_at` is `None` when `RUN_INTERVAL_MINUTES == 0` | verified |

### `test_api.py` (~12 tests) — real HTTP

Server: `ThreadingHTTPServer(("127.0.0.1", 0), ApiHandler)` with stub deps
(`run_once` records calls and honours a fake lock, `sync_lock`, `last_result`,
`start_time`).

- `/health` from loopback → 200 with uptime; non-loopback asserted by overriding
  `client_address`.
- `/status` without token → 401; with `X-API-Token`, `Bearer`, `?token=` → 200.
- `POST /refresh` → 202 and `run_once(force=False, reason="api")` called once.
- refresh while the lock is held → 202 `already running`, no second `run_once`.
- `AUTH_FAIL_LIMIT` wrong tokens → 401 for the first `limit-1`, then 403 with
  `Retry-After`; a correct token clears the counter.
- per-client and global refresh limits → 429 after the configured count.
- `PUT /status` → 405 with `Allow: GET, POST`.
- `/metrics` → `text/plain; version=0.0.4`, one gauge per family, `{type="movie"}`
  and `{type="series"}` labels present.
- unknown path → 404; `API_TOKEN` empty → 503.

### `test_config.py` (~4 tests)

Module reload with patched environment: defaults; `UPDATE_SEASONS` falsey values
(`0`, `false`, `no`, empty); `SERVER_URL` trailing slash stripped; unset
`API_PORT` leaves the API disabled.

## Tooling and CI

- `pytest` only; no `responses`/`respx` — plain fakes keep the dependency surface
  small.
- `pyproject.toml` gets `[dependency-groups] dev = ["pytest"]`. That file and
  `uv.lock` are gitignored ("kept out of the public repo"), so this helps local
  development only.
- Because the repo does not publish `pyproject.toml`, Actions cannot resolve a
  dev group. New workflow `.github/workflows/tests.yml` installs
  `pytest requests python-dotenv` with pip and runs `pytest -q` on Python 3.13
  for every push and pull request. No pins: the Dockerfile already installs
  unpinned ranges.
- `docker.yml` stays untouched. A failing test run does not block publishing
  (the maintainer can still ship a hotfix). Gating the build on tests is a
  possible follow-up.

## Constraints and risks

- The app keeps mutable state in module globals (`last_result`,
  `shutdown_event`, `api` stores). The autouse reset fixture is mandatory;
  without it tests pass alone and fail together.
- `config.py` reads the environment at import time, so `test_config.py` reloads
  the module; other modules patch attributes instead.
- Tests must never reach the network. Every call site goes through
  `jellyfin.SESSION`, `btttr._session()` or `jellyfin.time.sleep`, all patched.
- `run_once` runs the ETag phase in a `ThreadPoolExecutor`; stubs must be
  thread-safe (plain functions returning scripted values are).

## Left to the implementer

File-by-file test names, fixture internals, assertion style.

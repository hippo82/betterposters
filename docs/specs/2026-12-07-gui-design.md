# Web GUI for BetterPosters — design

Date: 2026-12-07
Status: implemented (this document is the design as approved; the shipped
surface is described where it differs)
Related: `docs/specs/2026-12-07-test-suite-design.md` (the suite this builds on)
Superseded in part: settings are no longer read-only — since phase 2 they are
edited in the console. See `docs/specs/2026-12-10-faza2-design.md`; this document
remains the record of the phase-1 console design.

## Intent

The maintainer wants a local web console for BetterPosters in the visual idiom of
[autobrr/qui](https://github.com/autobrr/qui): a dark, dense operations dashboard.
The public API on `API_PORT` is exposed to the internet through a reverse proxy, so
the console must live on its own port and be reachable only from the host.

Today there is no way to see *what* was updated beyond the log, no way to retry a
single failed poster, and no way to browse the state table without `sqlite3`.

## Goals

1. Show the last run: counts by type, duration, start time, next scheduled run.
2. Show live progress while a run is in flight (phase, processed/total), by polling.
3. Browse the poster state table: name, type, IMDb id, image tag, last update, last error.
4. Retry a single item, and trigger a full run (ETag-based or forced) from the browser.
5. Tail the process log in the browser, with a level filter.
6. Show the effective settings, so the operator sees what the container is running with
   *(read-only in phase 1; editable since phase 2 — see `docs/specs/2026-12-10-faza2-design.md`)*.
7. Stay reachable only from the host; never widen the public API.

## Non-goals

- Editing settings from the GUI *(phase-1 scope; reversed in phase 2 — see
  `docs/specs/2026-12-10-faza2-design.md`)*. `env` was the single source of truth then; the
  GUI displays values and states that changes require a container restart.
- No authentication or multi-user accounts. The security boundary is the host loopback.
- No poster image preview and no Jellyfin browsing. The GUI reads our own SQLite table.
- No history of past runs (only the last run plus live progress).
- No push/websocket/SSE; polling only.
- No changes to the public API's endpoints or auth model.

## Constraints

- Python 3.13 runtime, `requests` and `python-dotenv` are the only Python dependencies today;
  the GUI must not add a Python web framework.
- Frontend stack chosen by the maintainer: **React 19 + TypeScript + Vite + Tailwind CSS 4**.
  Build artefacts ship in the Docker image; Node is not a runtime dependency.
- The container publishes the API as `8080:8080` (all interfaces). The GUI publishes as
  `127.0.0.1:8081:8081`, so the host can reach it and the LAN cannot.
- `app/main.py` already has a `sync_lock`, a `last_result` dict and a run loop; the GUI
  must reuse them rather than invent a second scheduler.
- A scheduler run and a GUI-triggered run must never overlap.
- `pyproject.toml` and `uv.lock` are gitignored in this repo; `web/package.json` and
  `web/pnpm-lock.yaml` must be committed, otherwise CI cannot build the frontend.

## Approaches considered

**A. Same process, in-process GUI API — chosen.** `app/gui.py` starts a second
`ThreadingHTTPServer` on `GUI_PORT` which serves the built SPA and a JSON `/api/*`
surface. Handlers call the same functions the scheduler calls; no token, no CORS, no
self-HTTP. `main.py` already injects dependencies into `api.ApiDeps`, so the pattern
exists.

**B. Separate GUI container.** SPA behind nginx or Node, proxying to the app API over an
internal Docker network with `API_TOKEN`. Independent updates, but a second service, a
network, token distribution into a second container, and a second process that can fail
without the app knowing. Rejected: no benefit for a single-operator NAS deployment.

**C. Python serves the SPA, browser calls the public API.** Keeps the GUI decoupled from
app internals but puts `API_TOKEN` in the browser and adds an HTTP hop to itself. Rejected:
strictly worse than A on both security and complexity.

## Architecture

```
host browser ──► 127.0.0.1:8081 ─┐
                                 │  one Python process
internet ──► :8080 (token) ──────┤
                                 ├─ gui.py   :8081  /api/* + dist/   (host only)
                                 ├─ api.py   :8080  /status /metrics /refresh
                                 └─ main.py  scheduler loop, sync_lock, last_result
                                        └─ run_once / update_item ──► btttr, jellyfin, db
```

New modules and changes:

| Path | Responsibility |
|---|---|
| `app/gui.py` | HTTP server for the SPA and `/api/*`; `GuiDeps` injection; static file serving with SPA fallback; same-origin guard |
| `app/logbuf.py` | bounded in-memory log ring buffer (`deque(maxlen=2000)`); a `logging.Handler` plus a `sys.stdout`/`sys.stderr` tee feed it |
| `app/main.py` | extract `update_item()` from `run_once`; publish `progress`; install the log handler when the GUI is enabled; start `gui.py` when `GUI_PORT` is set |
| `app/db.py` | `posters` gains `name`, `type`, `last_error`, `error_at`; `save_poster` records them; `mark_error()`; query helpers for listing |
| `app/config.py` | `GUI_PORT` (empty = disabled), `GUI_BIND` (default `0.0.0.0` in the container), `GUI_DEV_ORIGIN` (empty = none), `GUI_ALLOWED_HOSTS` (default loopback names) |
| `web/` | React 19 + TS + Vite + Tailwind 4 SPA, Vitest tests |
| `Dockerfile` | multi-stage: `node:24` builds `web/dist`, Python stage copies it to `/app/gui_dist` |
| `docker-compose*.yml` | `127.0.0.1:${GUI_PORT:-8081}:8081` and `GUI_PORT: "8081"` |
| `.github/workflows/docker.yml` | build context already includes `web/`; add the frontend build to the image build only |
| `.github/workflows/tests.yml` | second job: `pnpm install --frozen-lockfile`, `pnpm build`, `pnpm test` |

## API surface (all on the GUI port, JSON)

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/status` | `last_result` + `progress` + `running` flag |
| GET | `/api/items?offset=&limit=&q=&type=&state=` | paged rows from `posters`; `state` ∈ `all,ok,error` |
| POST | `/api/items/{id}/refresh` | forced re-fetch and re-upload for one item; clears that item's cached btttr result first; `202` accepted, `409` when a run holds the lock, `404` for an unknown id, `503` when the database is unavailable. Outcome of the accepted retry is reported through the item row (`last_error`) and the log, not through the HTTP status: the work outlives the request. |
| POST | `/api/run` | body `{"force": false}`; `202 {"status": "refresh started"}`, or `202 {"status": "already running"}` when a run holds the lock |
| GET | `/api/logs?after=<id>&level=` | log entries newer than `id`, capped at 500 |
| GET | `/api/settings` | settings snapshot with the key redacted, interval, language, seasons flag, limits *(read-only in phase 1; `PATCH` added in phase 2)* |
| GET | `/` and assets | the SPA; unknown non-`/api` paths fall back to `index.html` |

`GET /api/logs` answers the ring window plus the metadata the SPA pages with:

```json
{
  "entries": [{"id": 41, "ts": "<iso>", "level": "ERROR", "name": "stderr", "message": "…"}],
  "truncated": true,
  "dropped": true,
  "limited": false,
  "epoch": "<uuid hex>",
  "next_after": 41,
  "oldest_id": 12
}
```

- `epoch` identifies the process. Entry ids restart at 1 after a restart, so the
  SPA compares the epoch before trusting a cursor and resets to `oldest_id` when
  it changed.
- `oldest_id` is the oldest id still retained, `null` when the ring is empty.
- `dropped` means the caller's `after` cursor fell out of the ring, so lines were
  lost; `limited` means more matches were pending than one page holds, so only
  the newest were returned. `truncated` is `dropped or limited` and is the single
  flag the SPA replaces its tail on.

Every mutating request must carry `X-Requested-With: betterposters-gui`; the handler
rejects others with `400`. The header forces a CORS preflight, which a hostile page
cannot satisfy, and the handler also rejects a mutation whose `Origin` is present and
is neither the GUI's own origin nor a configured dev origin. This closes drive-by POSTs
from a browser on the same host.

Reads are guarded too, because DNS rebinding defeats the origin check: a page served
from `attacker.example` can resolve that name to `127.0.0.1` after load, and the browser
then treats the request as same-origin while the server sees `Host: attacker.example`.
Every route therefore requires `Host` to be in `GUI_ALLOWED_HOSTS` (default
`localhost`, `127.0.0.1`, `[::1]`, each with the configured port; empty items are
ignored), and answers `421 Misdirected Request` otherwise.

## Data and state

`posters` gains four nullable columns, added with the same best-effort `ALTER TABLE`
pattern already used for `source_etag`:

```sql
name       TEXT     -- Jellyfin item name at the time of the update
type       TEXT     -- Movie | Series | Season
last_error TEXT     -- reason of the last failed update, NULL after a success
error_at   TEXT     -- ISO timestamp of that failure
```

`save_poster(conn, item_id, imdb_id, image_tag, source_etag, name=None, type=None)`
clears `last_error`/`error_at`. `mark_error(conn, item_id, reason)` sets them; it is
called from the same places that currently only call `_log_item_error`.

Rows must exist before an upload is attempted, otherwise the table is nameless for every
unchanged item (the common case) and blind to an item whose *first* fetch fails — the one
the operator most wants to retry. `run_once` therefore calls a new
`db.upsert_items(conn, items)` once per run, before phase 2, writing `item_id`, `imdb_id`,
`name`, `type` for every library item in one transaction and leaving the image/ETag/error
fields of existing rows untouched. `mark_error` therefore updates an existing row rather
than inserting. Old databases keep working: missing columns are added on start, existing
rows have NULLs until the next run fills the metadata.

Progress lives in `main.progress`, a dict replaced atomically (single assignment, no
mutation) so `/api/status` never reads a half-built value:

```python
{"running": True, "phase": "checking"|"uploading", "total": 812, "processed": 300,
 "started_at": "<iso>", "reason": "scheduled"}
```

The ETag phase currently uses `pool.map`, which only yields after everything finishes.
It becomes `as_completed`, with `progress` updated per completed check — that is the
only structural change to `run_once`, and the existing 22 tests pin its behaviour.

## Security

- The GUI server binds `GUI_BIND` (default `0.0.0.0` inside the container) and the port is
  published only on the host's loopback. A bare-metal run should set `GUI_BIND=127.0.0.1`.
- No token: possession of the host's loopback is the credential. Documented in the README,
  including the warning that publishing `8081:8081` (without the `127.0.0.1:` prefix)
  exposes an unauthenticated console.
- Mutating routes require the custom header and same-origin `Origin` (see above).
- `/api/settings` never returns `API_KEY` or `API_TOKEN`; the key is redacted to `***` and
  the URL is shown as configured.
- The GUI never writes posters, never writes settings, and never calls Jellyfin directly.
- The existing public API is untouched; `/health` stays loopback-only for Docker.

## Failure handling

| Failure | Behaviour |
|---|---|
| `GUI_PORT` empty | no GUI server, no log handler, zero cost; container behaves as today |
| `gui_dist/` missing (dev run without a build) | `/` returns 503 with the build command; `/api/*` still works |
| A run is already in progress | `POST /api/run` → `202 {"status": "already running"}`; per-item refresh → `409` with a reason, because it cannot safely interleave with the upload phase |
| Item retry while Jellyfin is unreachable | accepted with `202`; the worker writes `last_error = "Jellyfin library unreachable"` on the row and logs it, so the table shows the failure on the next poll |
| Log buffer full | oldest entries dropped; `after` older than the window returns what exists, with a `truncated: true` flag |
| SQLite busy | GUI reads use a 5 s busy timeout and return `503` rather than blocking the server thread |
| Browser polls during shutdown | handler threads are daemon; the process exits as today |
| Frontend rebuild needed | image rebuild; the SPA version is reported in `/api/status` for cache-busting |

## Operability

- `GET /api/status` carries `gui_version` (build date) and `uptime_seconds`.
- The log ring buffer is the same stream the container log shows, so nothing is lost from
  `docker logs`; the buffer is additive.
- No new persistence: no run history, no metrics endpoint change.
- README gains a "Web GUI" section: how to enable, how to publish loopback-only, what the
  retry button does, and that settings were read-only *(superseded in phase 2 — see
  `docs/specs/2026-12-10-faza2-design.md`)*.

## Migration

1. Ship `app/gui.py`, `app/logbuf.py`, the `main.py` extraction and the `db.py` columns with
   the GUI **disabled** (`GUI_PORT` empty). Behaviour and tests unchanged; this is the risky
   part, and it lands first so the suite can prove it.
2. Add the frontend, the image stage and the compose port. Enabling the GUI is then a
   configuration change, reversible by unsetting `GUI_PORT`.
3. Old databases migrate on start; no downgrade path is needed because the columns are
   additive and ignored by older code.

## Testing

- Backend: pytest cases per route in the style of `tests/test_api.py` (real socket on
  `127.0.0.1:0`, stub deps), plus `update_item` parity tests against `run_once` and a
  migration test for the four new columns. Target: every route has one success and one
  failure case; the same-origin guard has its own test.
- Frontend: Vitest + Testing Library for the three views' rendering and the polling hook
  (fake timers), no browser e2e.
- CI: `tests.yml` gains a `web` job (typecheck, build, vitest) next to the Python job.

## Decisions taken during the builder check

1. **What the log view shows.** The operator's narrative is `print()` (`Update started`,
   `Summary: …`, `Pruned …`), not `logging` records. Converting ~20 print sites to
   `logger.info` would change the existing `docker logs` format for no benefit, and a
   level filter over prints is meaningless. `logbuf` therefore feeds from both: a
   `logging.Handler` for records, and a tee on `sys.stdout`/`sys.stderr` (written through,
   not swallowed) tagging those lines `INFO` with the logger name `stdout`. Labels differ
   in origin only. `LOG_LEVEL` still decides which *records* reach the handlers.
2. **Per-item retry is forced.** A user pressing "retry" on a row whose upload failed must
   get an upload attempt. The ETag fast path would take the `skipped` branch (the stored
   tag already equals the current one), and `btttr._cache` would replay the previous
   `error` result. The route clears that item's cached entry, fetches without
   `If-None-Match`, and uploads on `200`. It sets `progress` to a one-item run so
   `/api/status` shows it as in flight; it does not touch `last_result`.
3. **Rows are upserted every run.** See "Data and state". Without it the table is nameless
   for unchanged items and blind to first-run failures.
4. **Dev loop.** `pnpm dev` on `:5173` proxies `/api` to `:8081` (`web/vite.config.ts`).
   The guard accepts an origin listed in `GUI_DEV_ORIGIN` (comma separated, empty by
   default), which is also how the preflight is answered. In the container the variable is
   unset, so the dev allowance does not exist in production.
5. **Rebinding is in scope.** `GUI_ALLOWED_HOSTS` with a loopback default, `421` otherwise.
   Cheap, and the alternative was declaring the data non-confidential.
6. **The GUI implies continuous mode.** A one-shot run (`.env.example`: `0 = run once and
   exit`) exits the process, so a GUI would be unreachable by construction. When
   `RUN_INTERVAL_MINUTES=0` and `GUI_PORT` is set, the process logs a warning and does not
   start the GUI; `.env.example` and the README say so. Restructuring one-shot mode to stay
   alive is a behaviour change nobody asked for.
7. **Layout: three views, controls on the dashboard.** Dashboard = status cards + progress
   + `Refresh` / `Force` buttons + a settings block (read-only in phase 1; editable since
   phase 2 — see `docs/specs/2026-12-10-faza2-design.md`); Library = table with search,
   type/state filters, pagination and a per-row retry; Logs = tail with level filter and
   autoscroll. One page, tab state, no router.

## Alternatives rejected

- SSE or websockets for progress: polling at 1–2 s meets the need with far less machinery.
- TanStack Router: three views on one page; tab state is enough.
- Storing run history in SQLite: nothing would read it yet (YAGNI).
- Adding FastAPI: the stdlib server plus four handlers does not justify a framework.

## Open questions

- Should `POST /api/run` default to ETag mode only, with `force` reachable behind a
  confirmation checkbox? (Proposed: yes, force requires an explicit toggle in the UI.)
- Should failed items be retryable in bulk ("retry all failed")? (Proposed: later, after
  the single-item path is proven.)
- Is a poster thumbnail worth fetching from btttr.cc for the table row? (Proposed: no —
  it would put the GUI in the business of remote image loading.)

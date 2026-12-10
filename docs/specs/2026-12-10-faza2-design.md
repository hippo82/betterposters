# Phase 2 — runtime configuration, poster options, previews, backups (design)

Date: 2026-12-10
Status: implemented. Task-level plan: `docs/plans/2026-12-10-faza2.md`
Builds on: `docs/specs/2026-12-07-gui-design.md` (host-only console), `docs/plans/2026-12-07-gui.md`

## Intent

The console currently shows state and triggers runs; every setting lives in `env` and needs a
container restart. The maintainer wants to operate the whole application from the browser:
connect Jellyfin, choose how posters look, issue API keys, see covers, preview the generated
poster, take a backup, and copy ready-to-use API URLs.

This reverses one earlier decision on purpose: settings become **editable**, stored in the
database, and applied without a restart. Infrastructure (ports, paths, bind, PUID) stays in
`env` — a container cannot rebind its own port from a web form anyway.

## Goals

1. Jellyfin URL + API key configured in the GUI, validated before saving, applied immediately.
2. Poster options from btttr.cc: Trend Tags, Quality Tags, Genre, Rating, Source, Age Rating, language.
3. A live preview of the generated poster for the current (or unsaved) options.
4. A preview of the Jellyfin cover of a library item, proxied by the app.
5. API keys issued from the GUI, shown once, revocable, and listed with a prefix.
6. Manual database backup with retention and download.
7. A panel that displays the API URL, the GUI URL, and copy-paste `curl` examples.
8. Every change applies without restarting the container.

## Non-goals

- No user accounts; the host loopback remains the only boundary for the GUI.
- No Trakt/MDBList/PublicMetaDB integration, no watch progress, no catalogs — those belong to
  btttr.cc's addon flow and are out of scope.
- No editing of infrastructure values (ports, paths, bind, log level): still `env` + restart.
- No run history, no scheduling editor beyond the existing interval.
- No encryption of the database (decided: `0600` on the file, no key to lose).

## Constraints

- No new Python dependencies.
- `env` remains the bootstrap: an empty settings row is seeded from `env`, so existing
  deployments keep behaving exactly as before.
- Secrets never leave the server: `GET /api/settings` returns `has_value` flags and masks,
  never the Jellyfin key or token hashes.
- A run in progress keeps the snapshot it started with; nothing changes mid-run.
- The public API contract stays backwards compatible: `X-API-Token`, `Bearer` and `?token=`
  keep working, and a token imported from `env` keeps working.

## Approaches considered

**A. Typed single-row `settings` table — chosen.** One row with typed columns and a
monotonic `revision`; `app/settings.py` exposes an immutable snapshot. Validation lives in one
place, the GUI form maps 1:1 to columns, and `revision` doubles as the ETag invalidation key.

**B. `settings(key, value)`.** No migrations for new options, but every read parses text, every
key is a string literal, and the GUI still needs a schema to build a form. Rejected: the typing
we would lose is exactly what the poster options need (`rs` and `lang` are closed sets, and the
path segment is a 16-way combination).

**C. `config.json` on the volume + secrets in the DB.** Easy to hand-edit, but two sources of
truth, a backup that must cover both, and file permissions to get right. Rejected.

## Architecture

```
env ──seed on empty──► settings (SQLite, 1 row) ──snapshot──► jellyfin / btttr / run_once / gui
                                  │
                                  ├── revision (monotonic) → poster ETag invalidation, preview cache key
                                  └── api_tokens (hash, prefix, revoked_at)
```

| Path | Responsibility |
|---|---|
| `app/settings.py` (new) | `Settings` dataclass, `load()`, `save(patch)` with per-field validation, `current()` snapshot, `revision` |
| `app/posters.py` (new) | `poster_url(imdb_id, opts)`, `options_hash(opts)` — the verified btttr scheme in one place |
| `app/db.py` | `settings` + `api_tokens` + `meta` tables, idempotent seeding/migration, `posters.options_hash` column |
| `app/jellyfin.py` | reads the run's snapshot (`cfg` argument, default `current()`); `probe()` for validation |
| `app/btttr.py` | builds URLs through `posters.poster_url`, compares `options_hash` |
| `app/api.py` | verifies tokens through an injected `verify_token` callable instead of `config.API_TOKEN` |
| `app/main.py` | snapshot at run start, passed down explicitly; boots without credentials when the GUI is on |

### Settings fields

| Column | Values | Notes |
|---|---|---|
| `jellyfin_url` | http(s) URL, no trailing slash | validated by a probe |
| `jellyfin_api_key` | secret | write-only; `has_value` on read |
| `poster_lang` | `en, es, fr, de, it, nl, pl, ru, tr, ar, ja, ko, zh, hi, sv, cs` | |
| `poster_trend_tags` | bool | off ⇒ `?tag=none` |
| `poster_quality_tags` | bool | adds `q` |
| `poster_show_genre` | bool | part of the path base |
| `poster_show_rating` | bool | part of the path base |
| `poster_age_rating` | bool | adds `a` |
| `poster_rating_source` | `avg, IM, TM, RT, MC, TR, LB, RE` | `avg` ⇒ no `rs` |
| `api_rate_limit`, `api_global_refresh_limit`, `api_status_rate_limit`, `auth_fail_limit`, `auth_lockout_minutes` | ints ≥ 1 | moved from `env` for completeness |
| `update_seasons` | bool | live: changes the include list on the next run |
| `check_workers` | int 1–50 | live: the next run's pool size |
| `run_interval_minutes` | int ≥ 1 | live from the next cycle; `0` (one-shot) stays env-only |
| `revision` | int | bumped on every successful save |

`posters` gains `options_hash TEXT`. `revision` is not stored per row: the hash is.

### Poster URL

```python
base = "poster" + {"": "", "-g": ...}  # genre/rating combination
suffix = ("q" if quality else "") + ("a" if age else "")
segment = base + ("-" + suffix if base == "poster" and suffix else suffix)
url = f"https://btttr.cc/{segment}/imdb/poster-default/{imdb_id}.jpg"
query: tag=none (if trend off), lang (if != en), rs (if != avg)
```

The default option set must reproduce today's URL byte for byte
(`poster/imdb/poster-default/{id}.jpg?lang=xx`), so upgrading changes no poster.

### ETag and cache invalidation

- Each `posters` row stores the `options_hash` it was fetched with.
- A run treats `row.options_hash != current` as "changed": refetch without `If-None-Match`,
  upload, store the new hash. This is what makes an option change actually reach Jellyfin.
- Migration sets existing rows to the hash of the **legacy default options**, so the first run
  after the upgrade does not re-upload the whole library.
- The preview proxy caches by `(imdb_id, options_hash)` for 10 minutes in memory.

### Live apply

`settings.current()` returns the snapshot object; `save()` builds the next snapshot, bumps
`revision`, writes the row, then swaps the module-level reference in one assignment. A run
captures `settings.current()` once at start. Readers never see a partial update.

## API surface (additions on the GUI port)

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/settings` | values; secrets replaced by `has_value` |
| PATCH | `/api/settings` | partial update; per-field errors as `422 {"errors": {...}}`; returns the new snapshot |
| POST | `/api/settings/test-jellyfin` | probes `{url, api_key}` (or the stored ones) and reports server name/version |
| POST | `/api/tokens` | body `{name}` → `201 {id, name, prefix, token}` — the only time `token` appears |
| GET | `/api/tokens` | `[{id, name, prefix, created_at, last_used_at, revoked_at}]` |
| DELETE | `/api/tokens/{id}` | revokes; `204`; the env-imported token can be revoked too |
| GET | `/api/preview/poster/{imdb_id}?<opts>` | proxied btttr image; `opts` default to current settings |
| GET | `/api/preview/jellyfin/{item_id}` | proxied Jellyfin cover (server-side key) |
| POST | `/api/backup` | runs `sqlite3.backup()`, prunes to the newest 5, returns the file name |
| GET | `/api/backups` | the bare array `[{name, size, created_at}]` |
| GET | `/api/backups/{name}` | downloads a backup (`application/octet-stream`) |
| GET | `/api/info` | public API URL, GUI URL, versions, and ready `curl` examples |

All of these sit behind the existing `_guard()` (Host allowlist) and the mutation
header/origin check; previews and `/api/info` are read-only.

## Security

- `chmod 0600` on `betterposters.db` at `init_db()` (best effort; the volume may be a bind mount).
- Tokens: `secrets.token_urlsafe(32)`, stored as `sha256(token)` plus the first 8 characters as
  `prefix`; comparison stays timing-safe and works for many tokens.
- `GET /api/settings` never returns `jellyfin_api_key` or any token; it returns
  `jellyfin_api_key_set: true/false`.
- Preview routes are host-guarded like every other route; they proxy only btttr.cc and the
  configured Jellyfin URL (SSRF guard: the Jellyfin host is normalised and must be http/https,
  no redirects followed to other hosts).
- Backup download is host-only, and the file name is validated against
  `^betterposters-\d{8}-\d{6}\.db$` — no traversal.
- `PUBLIC_API_URL` (env) is what `/api/info` prints; a wrong value is a display bug, never a
  routing one.

## Failure handling

| Case | Behaviour |
|---|---|
| Invalid settings field | `422` with a field map; nothing written |
| Jellyfin probe fails | `200 {"ok": false, "error": "..."}` — the form shows it and keeps the value unsaved until confirmed |
| Jellyfin unreachable during a run | unchanged: skip the run, no pruning |
| btttr unreachable for a preview | `502` with a short reason; the UI falls back to a placeholder |
| Backup while a run is writing | `sqlite3.backup()` handles it; the run is not paused |
| Backup directory full | `507`; the previous backups stay |
| Token revoked mid-flight | next request is `401`; the run in progress is unaffected |
| Unknown `options_hash` (old row) | treated as changed once, then healed |

## Migration

1. Create `settings` (one row) and `api_tokens`; add `posters.options_hash`.
2. If the settings row is empty, seed from `env` (URL, key, language, seasons, limits) and record
   it in the log.
3. Import `API_TOKEN` (if set) as a token named `env-import`, hashed; the env value is no longer
   read afterwards, so rotation is a GUI action.
4. Set every `posters.options_hash` to the legacy-default hash.
5. Old code cannot read the new columns but ignores them; rollback is a deploy, not a data fix.

## Testing

- pytest: settings validation table (every field, one bad value), seeding from env, revision
  bump, snapshot immutability during a run, token lifecycle (create/verify/revoke/last-used),
  `poster_url` for all 16 path combinations plus the three query modifiers, legacy-default URL
  equality, options-hash invalidation (a run re-uploads when the hash differs and skips when it
  matches), preview proxy (upstream 200/404/502, SSRF guard), backup (create/prune/download/
  traversal), `/api/info` with and without `PUBLIC_API_URL`.
- Frontend: settings form (dirty state, field errors, secret left untouched when blank, save
  applies new values), poster preview reacting to option changes, Jellyfin cover in the library
  row, tokens list/create-once/revoke, backup list/create/download link, API panel with copy.
- CI: unchanged jobs; the new tests join the existing suites.

## Deliverable order

1. `settings` + `api_tokens` + seeds + `options_hash` migration (behaviour identical, GUI off).
2. `posters.py` + btttr/jellyfin/main switch to the snapshot; legacy URL equality test.
3. Settings, tokens, preview, backup and info routes.
4. GUI: settings form, previews, tokens, backups, API panel.
5. Image/compose: `PUBLIC_API_URL`, backup volume note, docs.

## Decisions from the builder check

1. **The app must boot without Jellyfin credentials when the GUI is on.** `main()` keeps
   `sys.exit(1)` only for a GUI-less CLI start. With `GUI_PORT` set it logs one warning, starts
   the servers, and every `run_once` until configuration exists returns early with
   `errors: 0` plus `error_reason: "Jellyfin is not configured"` — no DB writes, no pruning.
   `init_db()` runs in `main()` before the servers start, so the settings row exists before the
   first request.
2. **The snapshot is threaded explicitly, not pinned globally.** `run_once` captures
   `settings.current()` once and passes a `cfg` argument into `jellyfin`, `btttr` and
   `update_item`; each accepts `cfg=None` and falls back to `current()`, which keeps every
   existing test call working. `retry_item` uses `current()` — a single operation has nothing
   to freeze. No module-level mutable snapshot, so a GUI save during a run cannot leak into it.
3. **Migration is idempotent by construction, not by a one-shot runner.** A `meta(key, value)`
   table holds `env_token_imported`. Seeding writes the settings row only when it does not
   exist; the env token is imported only when that marker is absent (a *revoked* env token is
   never resurrected); `options_hash` is backfilled only for rows where it `IS NULL`. All three
   run inside `init_db()`, which is called from every run and retry.
4. **The public API verifies against the token store.** `ApiDeps` gains
   `verify_token(token) -> bool`, injected by `main.py`; when the DB holds no tokens it falls
   back to the legacy `config.API_TOKEN` comparison. `last_used_at` is written at most once per
   token per 60 s (in-memory gate), so an authenticated request is not a DB write each time.
5. **The legacy `options_hash` is computed from the seeded values**, including the seeded
   `poster_lang` — never a hardcoded `en`. That is what keeps a Polish or German install from
   re-uploading its whole library on upgrade. The flip side: a `POSTER_LANG` change made *as
   part of the upgrade* does not reach the existing posters. The backfill stamps the rows with
   the hash of the language the seeding just stored (the new one), so every row looks generated
   with the current options and the run skips it — the library keeps the posters it had. The
   path out is self-correcting: a row with no `image_tag` was never stamped and heals on its
   first run, any later change of a poster option in the console produces a hash the stamped
   rows do not match (so the whole library refreshes once), and a forced run
   (`python main.py --force`, or the console's Force refresh) refetches everything regardless.
6. **Backups live in `BACKUP_DIR`**, defaulting to `<dirname(DB_PATH)>/backups`, i.e.
   `/app/data/backups` in the image, inside the existing `./data` bind mount. Add the variable
   to `.env.example`; no new volume.
7. **`update_seasons`, `check_workers` and `run_interval_minutes` become settings.** Seasons and
   workers apply on the next run; the interval applies from the next cycle. `0` (one-shot mode)
   is not a setting — it changes process lifetime and stays env-only, documented as such.
8. **Seeding is lenient, never fatal.** An env value outside a closed set (e.g. `POSTER_LANG=xx`)
   or below a floor (rate limit `0`) falls back to the default and logs a warning; the app never
   refuses to boot because of an old `.env`.

## Open questions

- Should a Jellyfin key change force a full library refresh (hash of the key in `options_hash`),
  or only new items? (Proposed: no — the key does not change the image.)
- Should the backup also be downloadable as a `.zip` with the `web/dist` build? (Proposed: no.)
- Should `/api/info` include a ready `curl` with the real token for the host operator?
  (Proposed: no — masked, with a "copy token" action in the tokens view instead.)

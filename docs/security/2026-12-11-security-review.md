# BetterPosters — defensive security review

- **Date:** 2026-12-11
- **Revision reviewed:** `main`, HEAD `5f86ac5`
- **Mode:** `thorough`, passive/static only
- **Skills used:** `security:security-and-hardening` (OWASP boundary checklist, SSRF, secrets,
  three-tier always/ask/never rules); STRIDE per trust boundary.
- **Overall:** the console's CSRF/DNS-rebinding model and the secret-handling paths are
  genuinely well built; the weak side is the **public API's client identity and resource
  accounting**, which are unauthenticated and attacker-controlled.

---

## 1. Scope and method

### Reviewed

| Area | Files |
| --- | --- |
| Application | `app/api.py`, `app/gui.py`, `app/settings.py`, `app/tokens.py`, `app/backup.py`, `app/logbuf.py`, `app/posters.py`, `app/jellyfin.py`, `app/btttr.py`, `app/db.py`, `app/main.py`, `app/config.py`, `app/net.py` |
| Entry points | `main.py`, `entrypoint.py`, `healthcheck.py` |
| Infrastructure | `Dockerfile`, `.dockerignore`, `docker-compose.yml`, `docker-compose.inline.yml`, `.github/workflows/tests.yml`, `.github/workflows/docker.yml` |
| Frontend | `web/src/api.ts`, `components/*.tsx`, `views/*.tsx`, `hooks/usePolling.ts` (reads; `.test.tsx` skimmed for intent) |
| Docs | `docs/specs/2026-12-07-gui-design.md`, `docs/specs/2026-12-10-faza2-design.md`, `docs/specs/2026-12-07-test-suite-design.md`, `README.md`, `.env.example` |
| Existing tests | `tests/test_api.py`, `tests/test_gui.py`, `tests/conftest.py` — used as evidence of *intended* behaviour, not as proof of control |

### How it was tested

Static analysis only. No request was sent to the API or the console, no container was
started, no maintainer Jellyfin instance was contacted. I read the code paths end to end,
cross-checked the runtime defaults of the platform against the interpreter on the review
host (`socketserver.StreamRequestHandler.setup`, `BaseHTTPRequestHandler.timeout`,
`ThreadingHTTPServer.daemon_threads`, `protocol_version`), and used the test suite to
confirm which behaviours are deliberate (for example that `X-Forwarded-For` is *meant* to
select the per-client bucket — `tests/test_api.py:449`).

Secrets: nothing was printed. The only query against a database was
`SELECT length(jellyfin_api_key) > 0` (a boolean), used solely to confirm whether a
file on disk currently holds a key for the file-permission finding.

### Not verified — and what would settle it

| Question | Check that settles it |
| --- | --- |
| Does the deployment's reverse proxy replace or append `X-Forwarded-For` / `CF-Connecting-IP`? | Read the proxy config. nginx's `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;` **appends**, which makes F-01 exploitable even with the API bound to loopback. |
| Is the origin port reachable without the proxy (host firewall)? | `ss -lntp` on the host + firewall rules; `docker compose ps`. |
| Real memory ceiling and container limits | `docker stats`, compose `mem_limit` (none is set today). |
| Whether a future SPA change introduces an injection sink | A CI grep for `innerHTML`/`dangerouslySetInnerHTML`; none exist today. |

---

## 2. Threat model

Corrected where the code disagrees with the brief. Everything else in the brief holds.

| # | Actor | Reachability in this codebase | Assets at risk |
| --- | --- | --- | --- |
| A | Internet | Reaches the API on `API_PORT` through the proxy — **and, with the shipped compose, directly on the host's `:8080`** (see F-04). Token auth, per-client rate limits, lockout. | Availability of the updater; the Jellyfin library metadata in `/status`; the Jellyfin key is *not* reachable from this surface. |
| B | LAN | Cannot reach the console (`127.0.0.1:8081` publish). Can reach `:8080` directly where the host firewall allows it. | Same as A, plus cleartext API tokens on the wire if the publish is used (F-04). |
| C | Malicious page in the operator's browser | Can reach `http://127.0.0.1:8081` **as an origin** (that is exactly what the Host allowlist and the `X-Requested-With` gate defend against). Cannot read cross-origin responses. | Console actions (run, revoke, backup create), and — if a header guard were ever dropped — the Jellyfin key and token issuance. |
| D | Local unprivileged user/process | Can reach the loopback console **and** can read any file whose mode allows it. | The Jellyfin key, all API tokens, full DB backups. |
| S | Supply chain | Base images, `pip install` (unpinned), pnpm lockfile (pinned), GH Actions (tag-pinned). | The image that runs with the operator's credentials. |

Two corrections to the brief:

1. **The console boundary is the host, not the user.** Anything running as any uid on the
   host reaches `127.0.0.1:8081`. The `0600` DB therefore does not hide the key from
   attacker D — the console hands it back out (F-08).
2. **"Loopback-only" is only true for the console.** The API is an internet-facing surface
   whose client identity is derived from request headers, which actor A can set (F-01).

Assets, in the order they matter here: the Jellyfin API key (full library write access) →
the API tokens → availability of the update loop → the library metadata (titles, IMDb ids).

---

## 3. Findings

Ranked by argued severity. "Confirmed" means I traced the exact code path;
"conditional" names the precondition.

### F-01 — HIGH (confirmed) — Client identity is taken from spoofable headers, so the per-client rate limit and the auth lockout can be bypassed, and the failure map grows without bound

**Component:** public API — `app/api.py:222-226`, `app/api.py:112-126`, `app/api.py:257-276`

**Evidence.**

```python
def _client_key(self):
    xff = self.headers.get("CF-Connecting-IP") or self.headers.get("X-Forwarded-For")
    if xff:
        return xff.split(",")[0].strip()
    return self.client_address[0]
```

Every per-client decision — `_refresh_hits`, `_status_hits`, and the failed-attempt lockout
`_auth_failures` — is keyed on this value, and the value comes from a request header with
no check that the request arrived from a trusted proxy. `tests/test_api.py:449` shows this
is deliberate: two requests with different `X-Forwarded-For` values are expected to be
treated as two clients.

`_register_auth_failure` (`app/api.py:112`) then does:

```python
dq = _auth_failures.setdefault(key, deque())
```

with no size check anywhere — unlike `_rate_limited`, which bounds its stores at
`_STORE_MAX_KEYS = 5000` (`app/api.py:89`, applied at `:106-108`). `_auth_failures` is a
separate dict and is never pruned except per key.

**Reproduction (reasoned from the code; no live request was sent).** Send
`GET /status` with a unique `X-Forwarded-For: <random>` and a wrong token. Each request
(a) adds one map entry that is never removed, (b) is evaluated against a fresh failure
deque, so the `403` lockout never fires, and (c) opens a SQLite connection and reads the
whole `api_tokens` table in `tokens._verify`. A header line may be up to ~64 KiB
(`http.client._MAXLINE`), so 100k requests with 64 KiB values is on the order of 6 GB of
resident memory that is never released.

**Impact.** The lockout is decorative, the per-client limit is decorative, and an
unauthenticated remote party can exhaust the process (OOM kill, container restart loop).
The global `/refresh` cap (`api_global_refresh_limit`) still holds, and the tokens are
256-bit, so this is an availability and brute-force-amplification issue, not a token
compromise.

**Fix.**

1. Do not read `CF-Connecting-IP`/`X-Forwarded-For` unless the peer address is in an
   explicit trusted-proxy allowlist (`TRUSTED_PROXIES`, default empty → peer address).
2. Cap `_auth_failures` the same way `_rate_limited` caps its stores, and prune keys whose
   last failure is outside the lockout window on insert.
3. Truncate the key to a sane length (e.g. 45 chars, enough for IPv6) before using it.
4. Optionally keep the 403 lockout as a *global* brake as well (e.g. N failures per minute
   across all clients), so header rotation cannot remove every cost.

**Verify.** A new test: 100 requests with distinct `X-Forwarded-For` values and a wrong
token must leave `len(api._auth_failures)` bounded (e.g. ≤ `_STORE_MAX_KEYS`) and must
produce at least one `403`; with `TRUSTED_PROXIES` empty, the same 100 requests must share
one bucket.

**Detection.** Today: `api_stats` would show a flood of 401/404 rows and the container
would eventually be OOM-killed, with nothing naming the cause. After the fix, log one
warning when a client key is generated from a header on an untrusted peer.

---

### F-02 — MEDIUM (confirmed) — `api_stats` grows without bound on attacker-chosen paths

**Component:** `app/api.py:212-220` + `app/api.py:307-331` + `app/db.py:440-460`

**Evidence.** `do_GET`/`do_POST` end with `self._log_stats(path)`, where `path` is the raw
request path with the query string stripped. `_log_stats` calls `db.log_api_request`,
which upserts `(endpoint, method, status)`. The 404 branch is included — the tests assert
it (`tests/test_api.py:502-520`, `"endpoint": "/nope"`), and the table has no retention.

**Impact.** An unauthenticated request to any novel path writes a row. The path may be tens
of kilobytes long, so a few thousand requests with long paths can add hundreds of megabytes
to the SQLite file inside the data volume. This is a cheap disk-fill DoS on the same volume
as the database and the backups, and it is not covered by any rate limit (the limits apply
only once a token is accepted).

**Fix.** Record only known routes: map any path not in the fixed route set to `"<other>"`
and clamp the stored endpoint to e.g. 64 characters. Add a prune (keep N days) or drop
`api_stats` entirely if nothing consumes it.

**Verify.** A request to `/aaaa…` (8 KiB) followed by `/bbbb…` must leave exactly one
`<other>` row and zero rows holding the request path.

**Detection.** `sqlite3 … "select count(*), sum(length(endpoint)) from api_stats"` growing
monotonically is the signal; `docker system df` on the data volume is the late one.

---

### F-03 — MEDIUM (confirmed) — Neither HTTP server sets a socket timeout or caps concurrent connections (slowloris)

**Component:** `app/api.py:366-371`, `app/gui.py:1679-1689`

**Evidence.** Both servers are `http.server.ThreadingHTTPServer(..., Handler)` with no
`timeout` on the handler class. Verified against the interpreter used here:

```
BaseHTTPRequestHandler.timeout = None
ThreadingHTTPServer.daemon_threads = True
protocol_version = HTTP/1.0
```

`StreamRequestHandler.setup` only calls `connection.settimeout()` when `timeout is not
None`, and `ThreadingHTTPServer` spawns one unbounded thread per connection.

**Impact.** Attacker A (or B, on the directly published port) opens N sockets and sends a
partial request line, or `Content-Length: 1000` and one byte. Each pins a thread and its
stacks for as long as the peer holds the connection. The process has no connection cap, so
the same availability outcome as F-01 is reachable without even a valid path. On the
console the same pattern applies to `_read_json` (`app/gui.py:1484-1502`) — locally only.

**Fix.** Set `timeout = 15` on both handler classes (a class attribute is enough), and put
a hard cap on concurrent handlers (semaphore acquired in `process_request`, or a
`ThreadingHTTPServer` subclass that refuses beyond N). A proxy in front mitigates the API
but must not be the only control (see F-04).

**Verify.** Open 20 sockets, send `"GET /status HTTP/1."`, and confirm each is closed with
408/connection-reset inside the timeout rather than held open.

**Detection.** Thread count of the process (`/proc/<pid>/status: Threads`) climbing with
no matching request rate is the signal; nothing currently watches it.

---

### F-04 — MEDIUM (confirmed) — Compose publishes the API on every host interface over plaintext HTTP

**Component:** `docker-compose.yml:24`, `docker-compose.inline.yml:29`

**Evidence.**

```yaml
ports:
  - "${API_PORT:-8080}:8080"
  # Host-only: the GUI has no authentication.
  - "127.0.0.1:${GUI_PORT:-8081}:8081"
```

The GUI mapping is correctly narrowed with the comment explaining why. The API mapping is
not, while `README.md:216` and `docs/specs/2026-12-07-gui-design.md:49` describe the API as
reached "through your reverse proxy / Cloudflare" (the design doc does record
`8080:8080` as an accepted constraint, so this is a documented decision rather than drift —
but the consequence is not stated).

**Impact.** Two concrete effects. (1) The API is reachable on the LAN and, on a host
without an inbound firewall, on the WAN, in cleartext — every `X-API-Token` and every
`/status` response is readable by anyone able to observe the path. (2) It gives attacker A
a route that bypasses Cloudflare entirely, which is the precondition that turns F-01 from
conditional into routine.

**Fix.** Publish the API on loopback (`127.0.0.1:${API_PORT:-8080}:8080`) and let the
proxy on the host reach it, exactly as the GUI mapping already does; or bind to the Docker
bridge address and firewall it. If a remote operator really needs the port, put a TLS
terminator in front and say so in the compose comment.

**Verify.** `docker compose port betterposters 8080` must start with `127.0.0.1:`; from
another LAN host, `curl` to the host's `:8080` must fail.

**Detection.** A port scan from the LAN; nothing in the app would notice.

---

### F-05 — LOW (confirmed) — A token passed as `?token=` is written to the access log in clear

**Component:** `app/api.py:185-188` (logger) + `app/api.py:241-242` (accepted channel)

**Evidence.** The access line is written as `self.address_string()` plus the formatted
request line, and the request line contains the full target including the query string.
`README.md:151` warns that a URL token "ends up in access logs (nginx/Cloudflare)" — true,
and the application contributes its own copy to the container log, which is also where
`docker logs` and any log shipper read it.

**Impact.** A token used in a `curl` example, a bookmark or a browser tab is stored
verbatim in the container log, from which it is readable by anyone with `docker logs` /
journal access, and by the console's Logs view if the line were ever captured there (it is
not, by design — `_STDERR` is bound at import to keep API lines out of the GUI buffer).

**Fix.** Redact in `log_message`: replace `token=…` (case-insensitive, up to `&` or EOL)
with `token=<redacted>` before writing. Keep supporting the channel for backwards
compatibility, but log it redacted.

**Verify.** `GET /status?token=abc` must produce a log line containing `token=<redacted>`
and not `abc`.

**Detection.** `grep -c 'token=' ` over the container logs today would find real tokens;
that is the audit to run once before and once after the fix.

---

### F-06 — LOW (confirmed) — The console sends no framing or content-security headers, so it can be clickjacked

**Component:** `app/gui.py:944-975` (`_send_bytes`), `app/gui.py:1626-1640` (`_send_file`)

**Evidence.** No response carries `X-Frame-Options`, `Content-Security-Policy:
frame-ancestors`, or a CSP at all. Only the preview route sets one
(`default-src 'none'`, `app/gui.py:1363`) and only the static/backup routes set
`nosniff`.

**Impact.** Attacker C can frame `http://127.0.0.1:8081/` and UI-redress the operator into
clicking console controls: "Run", "Revoke", "Create backup", or "Save" on a form the
attacker positioned under the cursor. It cannot read responses and it cannot type a URL
into the Jellyfin field, so the demonstrated impact is unwanted actions, not key theft.
The larger cost is the missing defence in depth: if a future SPA change ever introduces an
injection sink (none exists today, see §4), there would be no CSP to contain it.

**Fix.** Add to every HTML/JSON response in `_send_bytes`:
`X-Frame-Options: DENY`, `Content-Security-Policy: default-src 'self'; img-src 'self' data:;
style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'`,
`Referrer-Policy: no-referrer`. (`'unsafe-inline'` for styles is required by Tailwind's
injected stylesheet; scripts need no inline allowance in the built bundle — confirm with
`vite build` output before deploying.)

**Verify.** A page that frames the console must be refused (`frame-ancestors`), and the
console must still render and pass its Vitest suite.

**Detection.** Not detectable from the server side; this is a prevention control.

---

### F-07 — LOW (confirmed) — Supply-chain inputs are not pinned

**Component:** `Dockerfile:2,16,31,39`, `docker-compose.yml:7`, `.github/workflows/*.yml`

**Evidence.**

- `FROM node:24-alpine`, `FROM python:3.13-slim` — mutable tags, no digest.
- `RUN pip install --no-cache-dir requests python-dotenv` — no versions at all, so two
  builds of the same commit can ship different runtime code. (The pnpm side *is* done
  right: `pnpm@10.34.9` pinned and `--frozen-lockfile`.)
- Compose runs `ghcr.io/hippo82/betterposters:latest` — a mutable tag on the deployed
  artefact.
- GH Actions are pinned by major version (`actions/checkout@v4`,
  `docker/build-push-action@v6`), not by commit SHA, and `docker.yml` has
  `packages: write`.

**Impact.** A compromised or retagged upstream (base image, PyPI release of a transitive
dependency, or a moved action tag) executes in the image that holds the Jellyfin key and
publishes a new `:latest`. The image build is the highest-value step in this project
because the runtime container holds live credentials.

**Fix.** Pin the two base images by digest; add a `requirements.txt` (or pin in the
Dockerfile) with `requests`/`python-dotenv` versions; deploy by digest or by
`:<git-sha>` rather than `:latest`; pin the four actions to commit SHAs. Have `docker.yml`
push an SBOM or at least run `pip list`/`pnpm list` into the build log.

**Verify.** Rebuild twice and diff `pip freeze` in the image; both must be identical.

**Detection.** Dependabot/Renovate on the pinned refs; the build log currently records
nothing that would show a silent dependency swap.

---

### F-08 — LOW (confirmed, design-accepted) — The unauthenticated loopback console is reachable by every local user and re-exposes the key the `0600` DB protects

**Component:** `app/gui.py:1142-1166` (probe), `app/gui.py:1183-1232` (token issue/revoke),
`app/gui.py:1267-1348` (backup create/download); `app/db.py:428-437` (`0600`)

**Evidence.** The console has no authentication by design and is bound to `127.0.0.1`
inside the container. Any process on the host — including an unprivileged user — can send
`POST /api/settings/test-jellyfin` with `{"url": "https://attacker.example"}` and the
required `X-Requested-With` header; `app/gui.py:1151` falls back to the **stored** key when
the body carries none, and `_jellyfin_probe` sends it as an `Authorization` header to that
URL. The same caller can issue itself an API token, or download a full DB snapshot that
contains the key and every token hash.

**Impact.** On a single-operator host this is the intended model and the residual risk is
the operator's own account. On a shared host it silently converts "the key is in a `0600`
file" into "the key is one loopback HTTP request away", and the `0600` control creates a
false expectation. Attacker D is explicitly in the threat model, so this has to be stated
rather than assumed away.

**Fix (choose one, in order of cost).** (a) Document it: "any local user can read the
Jellyfin key through the console; the host must be single-user" — add it to the *Accepted
risks* section of the README next to the existing "whoever can reach the console holds the
key". (b) Require the stored URL when the body names a URL that differs from it, or require
an explicit `use_stored_key: true` flag, so a bare `{"url": …}` cannot exfiltrate the key
by accident. (c) Put the console on a Unix socket with a `0660` socket file, or add a
console token — both are larger changes than this project needs today.

**Verify.** With the console running, a request from a second local account (or
`sudo -u nobody curl …`) must either be refused or be documented as allowed. For (b), a
probe with a foreign URL and no key must answer `ok: false` without an outbound request
(assert with a stub session).

**Detection.** Any outbound connection from the container to an address that is not the
configured Jellyfin host is the signal. There is no egress logging today.

---

### F-09 — LOW (confirmed) — The container starts as root and drops privileges in-process, with no runtime hardening

**Component:** `Dockerfile` (no `USER`), `entrypoint.py:19-29`, both compose files

**Evidence.** `ENTRYPOINT ["python", "/app/entrypoint.py"]` runs as root; `entrypoint.py`
chowns `/app/data` and the DB, then `setgroups([])` / `setgid` / `setuid` to
`PUID:PGID` (default 1000) and `execv`s `main.py`. No `USER` directive, and neither compose
file sets `cap_drop`, `security_opt: no-new-privileges`, `read_only`, or `mem_limit`. A
`PUID=0` in `.env` keeps root.

**Impact.** The window between container start and `setuid` runs Python as root; the chown
follows `/app/data` and the DB path, which are operator-controlled values. After the drop
the process is unprivileged, so the practical impact is limited — this is hardening, not a
break. The absence of `no-new-privileges` and a read-only root filesystem is what turns a
future RCE in the Python process into a more useful foothold than it needs to be.

**Fix.** `USER 1000:1000` in the image with the entrypoint's chown kept as a rootless
no-op, plus in compose: `security_opt: [no-new-privileges:true]`, `cap_drop: [ALL]`,
`read_only: true` with `tmpfs: /tmp`, and a `mem_limit`. Do not set `PUID`/`PGID` to 0.

**Verify.** `docker inspect` shows the process UID as non-zero from the first instruction;
`capsh --print` inside the container shows no effective capabilities; writing outside the
mounted volume fails.

**Detection.** Runtime security tooling or a trivial startup assertion on `os.geteuid()`.

---

### F-10 — INFO — The API `Server` header discloses the Python version; the console deliberately does not

**Component:** `app/api.py:178-179` vs `app/gui.py:928-932`

**Evidence.** `ApiHandler` sets `server_version = "BetterPosters/1.0"` but leaves
`sys_version` at its default, so the response carries `Server: BetterPosters/1.0
Python/3.13.x`. `GuiHandler` explicitly sets `sys_version = ""` with a comment explaining
why. The two surfaces disagree.

**Impact.** Free fingerprinting input for attacker A, and an inconsistency that suggests one
of the two was an oversight.

**Fix.** `sys_version = ""` on `ApiHandler` too. Note that a reverse proxy usually
overwrites the header anyway; this only matters on the direct path (F-04).

**Verify.** `curl -sD- http://127.0.0.1:8080/status` shows no `Python/` token.

---

### F-11 — INFO — `X-Client` and client keys are printed verbatim into the log

**Component:** `app/api.py:345-346`, `app/api.py:357-358`

**Evidence.** `print(f"API: refresh requested by {self._client_key()} [client={self._client_name()}]")`
— both values are request headers. Header lines cannot contain a newline (the parser splits
on them), so this is not log-line forgery, but the value can contain terminal escape
sequences and arbitrary length.

**Impact.** Escape sequences rendered in the operator's terminal, and unbounded line length
in the console's log ring. Cosmetic to low.

**Fix.** `%r`-format or strip non-printable characters and clamp to ~64 chars before
printing.

**Verify.** A refresh with `X-Client: \x1b[2J…` must produce a printable, clamped line.

---

### F-12 — INFO — `.env` on the review host is world-readable and holds live credentials

**Component:** deployment hygiene, not application code (`ls -l .env` = `0644`)

**Evidence.** On this machine `.env` is `-rw-r--r--` and contains a populated `API_TOKEN`
and `API_KEY`; `betterposters.db` next to `main.py` is `0600` (the app tightened it) and
holds a key (`length(jellyfin_api_key) > 0` returned true — value not read). The container
path is better: `init_db()` chmods `DB_PATH` to `0600` (`app/db.py:428-437`), and
`backups/` is `0700` with `0600` files.

**Impact.** Any local account can read the Jellyfin key and API token directly from `.env`,
which is exactly what `0600` on the database was meant to prevent. Nothing in the repo
manages `.env`'s mode, and neither the README nor `.env.example` mentions it.

**Fix.** `chmod 600 .env` and say so in the README ("`.env` holds the token and the Jellyfin
key; keep it `0600`"), ideally enforced by a startup warning if `stat().st_mode` is
group/other-readable and the file contains a non-empty `API_TOKEN`.

**Verify.** `stat -c %a .env` → `600`; the startup warning does not fire.

---

## 4. What holds up

These are correct as written. Do not "simplify" them.

1. **The console's cross-origin model.** `_mutation_guard` (`app/gui.py:1456-1468`) requires
   the exact `X-Requested-With: betterposters-gui` value before anything state-changing.
   A browser cannot add that header to a form, an image or a `no-cors` fetch without a
   preflight; `do_OPTIONS` answers `405` with no CORS headers, so the preflight fails and
   the request is never sent. `Origin`, when present, must equal the request's own `Host`
   (`_origin_allowed`, `app/gui.py:572-607`), and a missing origin still faces the header
   check. Verified against every mutating route: settings PATCH, probe, token POST/DELETE,
   `/api/run`, item retry, backup create.

2. **DNS rebinding.** `_host_allowed` (`app/gui.py:558-569`) compares the `Host` header —
   with and without its port — against `GUI_ALLOWED_HOSTS` (default `localhost,127.0.0.1,
   [::1]`, `app/config.py:59`) and answers `421` otherwise. A rebound name carries the
   attacker's hostname in `Host`, so it cannot reach any route. The only route that runs
   before the guard is `/health`, which is loopback-only and carries no data
   (`app/gui.py:1004-1023`).

3. **No SQL injection.** Every value is bound; the only interpolated SQL is column names
   from `_PATCHABLE` (`app/settings.py:369-376`) and fixed `WHERE` fragments plus bound
   parameters in `db.list_items` (`app/db.py:581-610`). The `LIKE` pattern escapes `\`, `%`
   and `_` with an explicit `ESCAPE` clause (`app/db.py:590`), so a search cannot become a
   wildcard scan. Backup and item/token ids are shape-checked and then bound.

4. **Tokens.** 32 random bytes from `secrets`, stored only as SHA-256, compared with
   `hmac.compare_digest` against **every** row so the loop cost does not reveal a prefix
   match (`app/tokens.py:151-173`), revocation applied to the result rather than the query,
   a store read failure failing closed, and `token_hash` absent from `PUBLIC_COLUMNS` so no
   route can serialise it. The legacy env token is a fallback for an *empty* store only, so
   revoking it cannot be undone by a restart (`app/tokens.py:19-25`). No hash was logged or
   printed on any path I traced.

5. **Secret handling in the console.** `settings_snapshot` replaces the key with a boolean
   and reads the flag from the same snapshot it returns (`app/gui.py:195-213`); the key is
   `repr=False` in the dataclass (`app/settings.py:88`); the key is validated for control
   characters before it can reach an HTTP header, with the `requests.InvalidHeader` echo
   path explicitly closed (`app/settings.py:259-271`, `app/gui.py:1158-1165`); the SPA
   blanks the field after a successful save (`web/src/views/Settings.tsx:463-479`) and never
   prefills it; the token plaintext exists in exactly one response (`app/gui.py:1207-1208`)
   and is never written to storage (`grep localStorage|sessionStorage|document.cookie` →
   none).

6. **No XSS sink in the SPA.** No `innerHTML`, `dangerouslySetInnerHTML`, `outerHTML`,
   `insertAdjacentHTML`, `eval`, `new Function` or `document.write` anywhere in
   `web/src` (grep, 0 hits). Log lines, item names, error strings and probe messages are all
   rendered as React text nodes, so a Jellyfin item named `<img onerror=…>` is displayed as
   text. The preview `<img src>` is built only from a shape-checked IMDb id and a fixed
   option set (`web/src/components/PosterPreview.tsx:26-41`), and the backup download uses
   `anchor.download` with a server-validated name.

7. **Path traversal on the console.** Static files resolve and are containment-checked
   against `dist` with symlinks followed (`app/gui.py:1602-1617`), so `..%2f` and a symlink
   out of the tree both fail. Backup names must match
   `^betterposters-\d{8}-\d{6}\.db$` *and* resolve inside the backup directory
   (`app/backup.py:194-217`), which defeats `../`, absolute paths and an escaping symlink.
   Tests cover both (`tests/test_gui.py:609`, `:620`, `:3060`, `:3068`).

8. **SSRF containment on the read-only proxies.** The poster proxy can only build a
   `btttr.cc` URL (`app/posters.py:109-120`), the Jellyfin proxy only
   `<configured base>/Items/<shape-checked id>/Images/Primary` (`app/gui.py:1417-1454`), and
   neither follows redirects (`allow_redirects=False`). The settings probe follows a
   redirect only when scheme *and* netloc are unchanged (`_probe_get`,
   `app/gui.py:306-337`), which is the right test. Bodies are streamed under a 4 MB cap and
   a 10 s wall-clock deadline, and the content type is allowlisted so upstream cannot make
   the console's origin serve `image/svg+xml` (`app/gui.py:687-698`, `:718-781`). No
   `verify=False` anywhere in the codebase.

9. **Resource bounds that do exist.** The preview cache is capped by entries and bytes and
   evicts oldest-first (`app/gui.py:784-861`); the log ring is a `deque(maxlen=2000)` with
   a 64 KiB limit on a never-terminated line (`app/logbuf.py:28-31`); request bodies on the
   console are capped at 64 KiB with an explicit `413` (`app/gui.py:1484-1502`); the
   `_rate_limited` stores are keyed-bounded at 5000 (`app/api.py:106-109`).

10. **Database and backup permissions.** `0600` on the DB is applied before the first row is
    written and re-applied after migrations (`app/db.py:103-146`); the backup directory is
    created `0700` and each snapshot is reserved `0600` before SQLite writes into it
    (`app/backup.py:75-90`, `:145-164`); backups are taken with `sqlite3.Connection.backup`
    into a `.part` file and published by `os.replace`, so a crash cannot produce a
    half-written snapshot.

11. **Concurrency choices.** `sync_lock` is acquired non-blocking in both API and console
    paths before spawning a run, so a request cannot queue a second run; `result_snapshot`
    copies under the run's lock so `/status` can never serialise a mutating dict;
    `_publish_progress` rebinds instead of mutating.

12. **Failing closed.** An exception in `verify_token` denies the request
    (`app/api.py:247-251`); an unreadable token store denies (`app/tokens.py:146-148`); a
    settings save writes nothing when validation fails; a missing database is a `503`, never
    a newly created file (`_connect_read_only`/`_connect_write`, `app/gui.py:223-227`,
    `:864-867`).

13. **Docs match the code.** The phase-2 claims I checked — token store, one-time plaintext,
    key never echoed, traversal-proof backup names, same-host-only probe redirects, `0600`
    on the DB — are all implemented as described. I found no doc claim the code contradicts;
    the one gap is a *consequence* the docs do not state (F-04, F-08).

---

## 5. Accepted risks

These are design decisions. Stating the residual risk is not a request to change the
architecture.

| Risk | Residual exposure | What would change the calculus |
| --- | --- | --- |
| **Unauthenticated console on host loopback** | Whoever reaches `127.0.0.1:8081` holds the Jellyfin key: they can issue API tokens, spend the stored key against Jellyfin (including sending it to a host of their choosing, F-08), and download the whole database. The Host allowlist and the CSRF gate stop a *browser page*, not a local process. | A multi-user host, a container runtime shared with untrusted workloads, or remote access to the host (SSH/VPN) that is broader than "the operator". Any of those turns this into a Medium finding and argues for the Unix-socket or console-token option. |
| **The Jellyfin key and token hashes live unencrypted in the SQLite file** | Anyone who obtains the file (backup copy, volume snapshot, `cp` before `chmod`) has the key and can compute nothing from the hashes but can replay nothing either (tokens are hashed, not stored). The trade-off — `0600`, no key to lose — is sound for an appliance. | The data volume leaving the host (NAS snapshot replication, cloud backup of `/app/data`) or a second user on the volume. Encryption at rest with a key outside the volume would then be required. |
| **Backups contain the key and every token hash** | A downloaded snapshot is a full credential dump; the console will hand it to any local caller. Retention is five files, `0600`, in the data volume. | Backups being copied off-host or into a shared location. If that ever happens, the snapshot should be stripped of `settings.jellyfin_api_key` (or the key moved out of the DB into the environment) before it leaves. |
| **No authentication on the public API's `/status` beyond a shared token** | A single token grants read access to library metadata (titles, IMDb ids, counts) and the ability to trigger a run. There are no per-token scopes. | Multiple consumers with different trust levels; scoped tokens (`status` vs `refresh`) would then be the smallest change. |
| **The console trusts the operator's `jellyfin_url`** | An operator can point the app at any host, including internal ones, and the probe will follow it. That is the feature. | A hosted/multi-tenant deployment where the operator is not the owner. Not the case here. |

Note that F-08 and `.env` (F-12) are the two places where the *implemented* controls
(`0600`, loopback) and the *stated* asset ("only the operator can reach this") disagree.
Documenting both in the README's security section is the cheapest honest fix.

---

## 6. Recommended next actions

Ordered so that each step is independently useful. The first three are the smallest set that
materially reduces risk.

1. **Stop trusting proxy headers unless the peer is a known proxy** (F-01) and cap
   `_auth_failures`. One function (`_client_key`), one dict bound, one new test. This removes
   the only remotely reachable, unauthenticated fatigue vector.
2. **Publish the API on `127.0.0.1` in both compose files** (F-04) and set
   `sys_version = ""` (F-10) while you are in the file. One line each; removes the
   plaintext-on-LAN token path and makes step 1's precondition explicit rather than assumed.
3. **Bound `api_stats`** (F-02): collapse unknown paths to `<other>` and clamp the length.
   Also fix the socket timeout (F-03) in the same change — both are resource accounting and
   both belong to the API hardening commit.
4. **Redact `token=` in the API access log** (F-05), then grep the existing container logs
   once for real tokens and rotate any you find.
5. **Add the console response headers** (F-06) — `X-Frame-Options`, `frame-ancestors`,
   `Referrer-Policy` — and a Vitest/`curl -D-` assertion so they cannot silently disappear.
6. **Pin the supply chain** (F-07): digests for the two base images, a pinned
   `requirements.txt`, commit SHAs for the four actions, and deploy a `:<git-sha>` tag
   instead of `:latest`.
7. **Container hardening** (F-09): `USER`, `cap_drop: ALL`, `no-new-privileges`,
   `read_only` + tmpfs, `mem_limit`.
8. **Write the accepted risks into the README** (F-08, F-12): the console is reachable by
   every local user and re-exposes the key; `.env` must be `0600`; the backups are
   credential dumps. Add the `PUID != 0` note at the same time.

### Checks that would settle the open questions

- `ss -lntp` on the host and the firewall rules, to confirm whether `:8080` is really
  reachable off-host (F-04).
- The reverse-proxy configuration, to confirm whether it **replaces** both forwarding
  headers or **appends** to `X-Forwarded-For` (F-01). If it appends, F-01 stays exploitable
  even after step 2.
- `docker stats` / a `mem_limit` experiment, to size the OOM floor before deciding how hard
  to cap connections (F-02, F-03).

---

## 7. Remediation status

Recorded after the fixes below; check the named code before relying on a row.

| ID | Severity | Status | Where fixed |
| --- | --- | --- | --- |
| F-01 | HIGH | Fixed | `9ea8b12` — `TRUST_PROXY_HEADERS` (default off), `_header_text` rejects control characters and caps at 64, `_auth_failures` pruned and bounded at `_STORE_MAX_KEYS` |
| F-02 | MEDIUM | Fixed | `9ea8b12` — `_STATS_ENDPOINTS` allowlist, endpoint clamped to 64 characters, 30-day prune in `_prune_api_stats` |
| F-03 | MEDIUM | Fixed | `9ea8b12` — `timeout = 10` on the handler, `BoundedThreadingHTTPServer` capped at `_MAX_CONNECTIONS = 32` and answers 503 over the cap |
| F-04 | MEDIUM | Fixed | `d21d26d` — compose publishes `127.0.0.1:${API_PORT:-8080}:8080`, adds `no-new-privileges` and `cap_drop: ALL` (CHOWN/SETGID/SETUID added back for the entrypoint) |
| F-05 | LOW | Fixed | `9ea8b12` — `log_request` logs the path without the query string, clamped by `_header_text` |
| F-06 | LOW | Fixed | `9ea8b12` — `_SECURITY_HEADERS` on every console response (`X-Frame-Options: DENY`, CSP with `frame-ancestors 'none'`, `Referrer-Policy: no-referrer`) |
| F-07 | LOW | Partial | `d21d26d` pins the Python dependencies in CI and pnpm 10.34.9; the base images (`node:24-alpine`, `python:3.13-slim`) and the GitHub Actions still float by tag |
| F-08 | LOW | Accepted risk | Documented in the README ("The console has no authentication, by design; the loopback mapping is the boundary") |
| F-09 | LOW | Partial | `d21d26d` adds `no-new-privileges` and `cap_drop: ALL` in compose; the image still has no `USER` and the entrypoint still starts as root and drops, with no `read_only` or `mem_limit` |
| F-10 | INFO | Fixed | `9ea8b12` — `sys_version = ""` on `ApiHandler`, matching the console |
| F-11 | INFO | Fixed | `9ea8b12` — `_client_key`/`_client_name` clamp and strip control characters through `_header_text`/`_printable` |
| F-12 | INFO | Partial | Operator action: `.env` is `0600` on this host, and the README requires it; nothing in the repository enforces the mode |

The residual items are the unpinned build inputs (F-07), the root-then-drop startup with
incomplete runtime hardening (F-09) and the unenforced `.env` mode (F-12); the console's
loopback exposure (F-08) remains an accepted design risk.

---

*Read-only review. No file was modified except this report; no container was started; no
request was sent to the API, the console or the maintainer's Jellyfin; no secret value was
read out or printed.*

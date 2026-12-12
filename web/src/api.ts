/**
 * Typed client for the GUI's same-origin `/api/*` surface (app/gui.py).
 *
 * Every mutation carries `X-Requested-With: betterposters-gui`; the server
 * rejects the request without it (400), which is what stops a hostile page
 * from driving the console through a cross-origin form post.
 */

/** Header the server requires on `POST /api/run` and `POST /api/items/{id}/refresh`. */
export const MUTATION_HEADERS: Record<string, string> = {
  "X-Requested-With": "betterposters-gui",
};

/** A non-2xx answer from the GUI API, carrying the server's `error` text. */
export class ApiError extends Error {
  readonly status: number;
  /** Per-field messages a settings `422` carries; empty for every other answer. */
  readonly errors: Record<string, string>;

  constructor(
    status: number,
    message: string,
    errors: Record<string, string> = {},
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.errors = errors;
  }
}

export interface RunSummary {
  updated: number | null;
  skipped: number | null;
  errors: number | null;
  updated_movies: number | null;
  skipped_movies: number | null;
  errors_movies: number | null;
  updated_series: number | null;
  skipped_series: number | null;
  errors_series: number | null;
  last_run: string | null;
  next_run_at: string | null;
  duration_seconds: number | null;
  uptime_seconds: number | null;
}

/** The summary `GET /api/status` publishes for the last run. */
export interface LastResult extends RunSummary {
  /** Why a run that could never start did not start; `null` after a run that
   * did its work. A run stopped this early reports zero item errors, so this
   * field is the only place the reason survives it. */
  error_reason: string | null;
}

export interface Progress {
  running: boolean;
  phase: "checking" | "uploading" | "retrying" | null;
  total: number;
  processed: number;
  started_at: string | null;
  reason: string | null;
}

export interface StatusResponse {
  last_result: Partial<LastResult>;
  progress: Partial<Progress>;
  gui_version: string;
  uptime_seconds: number;
}

/**
 * The server's `last_error` for an item whose source has no poster at all.
 * It is a skip, not a failure: the row is written so it can explain itself.
 */
export const MISSING_SOURCE_ERROR = "no poster at source";

export interface PosterItem {
  item_id: string;
  imdb_id: string | null;
  image_tag: string | null;
  source_etag: string | null;
  updated_at: string | null;
  name: string | null;
  type: string | null;
  last_error: string | null;
  error_at: string | null;
}

export interface ItemsQuery {
  offset?: number;
  limit?: number;
  q?: string;
  type?: string;
  state?: "all" | "ok" | "error";
}

export interface ItemsResponse {
  items: PosterItem[];
  total: number;
  offset: number;
  limit: number;
}

export interface LogEntry {
  id: number;
  ts: string;
  level: string;
  name: string;
  message: string;
}

export interface LogsQuery {
  after?: number;
  level?: string;
}

export interface LogsResponse {
  entries: LogEntry[];
  /** `dropped || limited`; the client reads it as "replace the tail". */
  truncated: boolean;
  /** The server's ring evicted lines older than the cursor. */
  dropped: boolean;
  /** More matches were queued than one page holds. */
  limited: boolean;
  /** Per-process id space; a different value means ids restarted at 1. */
  epoch: string;
  next_after: number;
  oldest_id: number | null;
}

/** The stored configuration as `GET /api/settings` returns it.
 *
 * The Jellyfin key never leaves the server: the payload carries
 * `jellyfin_api_key_set` instead, so no component can render a secret.
 */
export interface Settings {
  jellyfin_url: string;
  jellyfin_api_key_set: boolean;
  poster_lang: string;
  poster_trend_tags: boolean;
  poster_quality_tags: boolean;
  poster_show_genre: boolean;
  poster_show_rating: boolean;
  poster_age_rating: boolean;
  poster_rating_source: string;
  update_seasons: boolean;
  check_workers: number;
  run_interval_minutes: number;
  api_rate_limit: number;
  api_global_refresh_limit: number;
  api_status_rate_limit: number;
  auth_fail_limit: number;
  auth_lockout_minutes: number;
  revision: number;
}

/** A partial update; every field the server accepts on `PATCH /api/settings`.
 *
 * `jellyfin_api_key` is write-only and blank means "keep the stored one".
 */
export type SettingsPatch =
  & Partial<Omit<Settings, "revision" | "jellyfin_api_key_set">>
  & { jellyfin_api_key?: string };

/** What `POST /api/settings/test-jellyfin` reports either way. */
export type JellyfinProbe =
  | { ok: true; name: string; version: string }
  | { ok: false; error: string };

export interface RunResponse {
  status: string;
}

/** A row of the API-key list. The plaintext token never appears here.
 *
 * `source` is issued by this console (`"gui"`); the field is optional so a
 * caller can build a fixture from the documented shape alone.
 */
export interface ApiToken {
  id: string;
  name: string;
  /** First eight characters of the plaintext, for recognition only. */
  prefix: string;
  source?: string;
  created_at: string;
  last_used_at: string | null;
  revoked_at: string | null;
}

/** The only answer that carries the plaintext, and only once. */
export interface CreatedToken extends ApiToken {
  token: string;
}

/** One database snapshot as `GET /api/backups` lists it. */
export interface BackupEntry {
  name: string;
  size: number;
  created_at: string;
}

/** One row of the public API catalog `GET /api/info` publishes, in a fixed
 * order. `summary` carries the live rate-limit figures the API enforces. */
export interface ApiEndpoint {
  method: string;
  path: string;
  summary: string;
  /** `"token"`, or `"none (loopback only)"` for `/health`. */
  auth: string;
  rate_limited: boolean;
  /** Ready-to-run `curl` command; the token is masked as `<token>`. */
  example: string;
}

/** The public API's addresses and the `curl` strings `GET /api/info` builds.
 *
 * `api_enabled` is false when the deployment has no `API_PORT`: the API is then
 * not listening, and the addresses and examples below would describe a dead
 * endpoint.
 */
export interface ApiInfo {
  api_enabled: boolean;
  public_api_url: string;
  gui_url: string;
  gui_version: string;
  uptime_seconds: number;
  curl_examples: {
    status: string;
    metrics: string;
    refresh: string;
  };
  /** Every public route, whether or not `api_enabled` is true: the console
   * decides what to show. */
  endpoints: ApiEndpoint[];
}

interface RequestOptions {
  method?: "GET" | "POST" | "PATCH" | "DELETE";
  body?: unknown;
  headers?: Record<string, string>;
  signal?: AbortSignal;
}

/** The `errors` map of a `422`, keeping only the entries a form can show. */
function fieldErrors(value: unknown): Record<string, string> {
  const errors: Record<string, string> = {};
  if (value === null || typeof value !== "object") return errors;
  for (
    const [field, message] of Object.entries(value as Record<string, unknown>)
  ) {
    if (typeof message === "string") errors[field] = message;
  }
  return errors;
}

async function readFailure(
  response: Response,
): Promise<{ message: string; errors: Record<string, string> }> {
  try {
    const payload: unknown = await response.json();
    if (payload !== null && typeof payload === "object") {
      const record = payload as Record<string, unknown>;
      const errors = fieldErrors(record.errors);
      if (typeof record.error === "string") {
        return { message: record.error, errors };
      }
      if (Object.keys(errors).length > 0) {
        return { message: Object.values(errors).join("; "), errors };
      }
    }
  } catch {
    // A non-JSON error body (proxy page, truncated response) falls back below.
  }
  return {
    message: `request failed with status ${response.status}`,
    errors: {},
  };
}

async function request<T>(
  path: string,
  options: RequestOptions = {},
): Promise<T> {
  const headers: Record<string, string> = {
    Accept: "application/json",
    ...options.headers,
  };
  const init: RequestInit = {
    method: options.method ?? "GET",
    headers,
    signal: options.signal,
  };
  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(options.body);
  }

  const response = await fetch(path, init);
  if (!response.ok) {
    const failure = await readFailure(response);
    throw new ApiError(response.status, failure.message, failure.errors);
  }
  const text = await response.text();
  return (text ? JSON.parse(text) : undefined) as T;
}

export function getStatus(signal?: AbortSignal): Promise<StatusResponse> {
  return request<StatusResponse>("/api/status", { signal });
}

export function getItems(
  query: ItemsQuery = {},
  signal?: AbortSignal,
): Promise<ItemsResponse> {
  const params = new URLSearchParams();
  if (query.offset !== undefined) params.set("offset", String(query.offset));
  if (query.limit !== undefined) params.set("limit", String(query.limit));
  if (query.q) params.set("q", query.q);
  if (query.type) params.set("type", query.type);
  if (query.state) params.set("state", query.state);
  const suffix = params.toString();
  return request<ItemsResponse>(`/api/items${suffix ? `?${suffix}` : ""}`, {
    signal,
  });
}

export function getLogs(
  query: LogsQuery = {},
  signal?: AbortSignal,
): Promise<LogsResponse> {
  const params = new URLSearchParams();
  if (query.after !== undefined) params.set("after", String(query.after));
  if (query.level) params.set("level", query.level);
  const suffix = params.toString();
  return request<LogsResponse>(`/api/logs${suffix ? `?${suffix}` : ""}`, {
    signal,
  });
}

export function getSettings(signal?: AbortSignal): Promise<Settings> {
  return request<Settings>("/api/settings", { signal });
}

/** Store a partial update; a rejected value throws an `ApiError` with `422` and
 * a per-field `errors` map. The answer is the new redacted snapshot. */
export function patchSettings(
  patch: SettingsPatch,
  signal?: AbortSignal,
): Promise<Settings> {
  return request<Settings>("/api/settings", {
    method: "PATCH",
    body: patch,
    headers: MUTATION_HEADERS,
    signal,
  });
}

/** Probe a Jellyfin server; an unreachable one is a `200` with `ok: false`. */
export function testJellyfin(
  payload: { url?: string; api_key?: string } = {},
  signal?: AbortSignal,
): Promise<JellyfinProbe> {
  return request<JellyfinProbe>("/api/settings/test-jellyfin", {
    method: "POST",
    body: payload,
    headers: MUTATION_HEADERS,
    signal,
  });
}

export function run(force = false, signal?: AbortSignal): Promise<RunResponse> {
  return request<RunResponse>("/api/run", {
    method: "POST",
    body: { force },
    headers: MUTATION_HEADERS,
    signal,
  });
}

export function retryItem(
  id: string,
  signal?: AbortSignal,
): Promise<RunResponse> {
  return request<RunResponse>(`/api/items/${encodeURIComponent(id)}/refresh`, {
    method: "POST",
    headers: MUTATION_HEADERS,
    signal,
  });
}

/** Every API key, revoked rows included so the history stays visible. */
export function getTokens(signal?: AbortSignal): Promise<ApiToken[]> {
  return request<ApiToken[]>("/api/tokens", { signal });
}

/** Issue a key; the answer is the only place its plaintext ever appears. */
export function createToken(
  name: string,
  signal?: AbortSignal,
): Promise<CreatedToken> {
  return request<CreatedToken>("/api/tokens", {
    method: "POST",
    body: { name },
    headers: MUTATION_HEADERS,
    signal,
  });
}

/** Revoke one key; `404` when the id is unknown or already revoked. */
export function revokeToken(
  id: string,
  signal?: AbortSignal,
): Promise<void> {
  return request<void>(`/api/tokens/${encodeURIComponent(id)}`, {
    method: "DELETE",
    headers: MUTATION_HEADERS,
    signal,
  });
}

/** Snapshot the database now; `507` disk full, `409` same-second collision. */
export function createBackup(signal?: AbortSignal): Promise<BackupEntry> {
  return request<BackupEntry>("/api/backup", {
    method: "POST",
    headers: MUTATION_HEADERS,
    signal,
  });
}

export function getBackups(signal?: AbortSignal): Promise<BackupEntry[]> {
  return request<BackupEntry[]>("/api/backups", { signal });
}

/** One snapshot as bytes; `404` when a concurrent prune already removed it. */
export async function getBackupFile(
  name: string,
  signal?: AbortSignal,
): Promise<Blob> {
  const response = await fetch(`/api/backups/${encodeURIComponent(name)}`, {
    headers: { Accept: "application/octet-stream" },
    signal,
  });
  if (!response.ok) {
    const failure = await readFailure(response);
    throw new ApiError(response.status, failure.message, failure.errors);
  }
  return response.blob();
}

/** Public API addresses, versions and the masked `curl` examples. */
export function getInfo(signal?: AbortSignal): Promise<ApiInfo> {
  return request<ApiInfo>("/api/info", { signal });
}

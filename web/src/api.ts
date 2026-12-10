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

  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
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

export interface Progress {
  running: boolean;
  phase: "checking" | "uploading" | "retrying" | null;
  total: number;
  processed: number;
  started_at: string | null;
  reason: string | null;
}

export interface StatusResponse {
  last_result: Partial<RunSummary>;
  progress: Partial<Progress>;
  gui_version: string;
  uptime_seconds: number;
}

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

export interface Settings {
  server_url: string;
  run_interval_minutes: number;
  poster_lang: string;
  update_seasons: boolean;
  check_workers: number;
  api_port: number | null;
  gui_port: number | null;
  gui_bind: string;
  api_key: string;
  api_token: string;
}

export interface RunResponse {
  status: string;
}

interface RequestOptions {
  method?: "GET" | "POST";
  body?: unknown;
  headers?: Record<string, string>;
  signal?: AbortSignal;
}

async function readError(response: Response): Promise<string> {
  try {
    const payload: unknown = await response.json();
    if (
      payload !== null &&
      typeof payload === "object" &&
      "error" in payload &&
      typeof (payload as { error: unknown }).error === "string"
    ) {
      return (payload as { error: string }).error;
    }
  } catch {
    // A non-JSON error body (proxy page, truncated response) falls back below.
  }
  return `request failed with status ${response.status}`;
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
    throw new ApiError(response.status, await readError(response));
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

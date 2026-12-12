import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useCallback, useEffect, useId, useState } from "react";
import {
  ApiError,
  getItems,
  type ItemsQuery,
  MISSING_SOURCE_ERROR,
  type PosterItem,
  retryItem,
  type RunResponse,
} from "../api";
import { type Column, DataTable } from "../components/DataTable";
import { type ItemState, StatusPill } from "../components/StatusPill";

const PAGE_SIZE = 50;
const SEARCH_DEBOUNCE_MS = 300;
const RETRY_POLL_MS = 2_000;
const RETRY_MAX_MS = 30_000;
const RETRY_TIMEOUT_MS = 10_000;
/** A retry on a row with no poster at its source usually changes nothing, so it
 * stops showing progress after a couple of polls. The row can still move - the
 * poster may reappear at the source - so the watch itself stays for the full
 * window and a later change is still picked up. */
const RETRY_NO_SOURCE_MS = 4_000;
/** What a retry that ends as a skip says once the row settles unchanged. */
const NO_CHANGE_NOTICE = "No change";
const MISSING_SOURCE_NOTICE = "No poster at source — nothing to update";
const MISSING = "—";

const FILTER_TYPES = ["Movie", "Series", "Season"] as const;
const FILTER_STATES = ["all", "ok", "error"] as const;
type StateFilter = (typeof FILTER_STATES)[number];

const CONTROL =
  "min-h-11 rounded-panel border border-line bg-surface text-[12px] text-ink md:min-h-8";
const SECONDARY =
  "inline-flex min-h-11 items-center justify-center rounded-panel border border-line bg-surface px-2.5 text-[12px] text-ink transition-colors duration-150 ease-out hover:border-accent active:scale-[0.98] disabled:cursor-not-allowed disabled:opacity-50 md:min-h-8";

const STATE_LABELS: Record<StateFilter, string> = {
  all: "Any state",
  ok: "No error",
  // The server's `error` filter is `last_error IS NOT NULL`, so it also
  // returns the rows whose source simply has no poster.
  error: "Error or missing poster",
};

/** Why a row with no IMDb id has nothing to retry; shown on its Retry button. */
const NO_IMDB_RETRY_REASON =
  "No IMDb id: there is no source to fetch a poster from, so a retry cannot succeed.";

const TYPE_LABELS: Record<string, string> = {
  "": "Any type",
  Movie: "Movie",
  Series: "Series",
  Season: "Season",
};

function itemState(item: PosterItem): ItemState {
  if (item.last_error === MISSING_SOURCE_ERROR) return "missing-source";
  if (item.last_error) return "error";
  if (!item.imdb_id) return "no-imdb";
  if (item.image_tag) return "ok";
  return "pending";
}

/** The stored message only when it is a real failure; the missing source is a
 * skip with its own state, so it gets no error disclosure. */
function itemError(item: PosterItem): string | null {
  if (!item.last_error) return null;
  return item.last_error === MISSING_SOURCE_ERROR ? null : item.last_error;
}

function itemLabel(item: PosterItem): string {
  return item.name ?? item.item_id;
}

function detailsId(item: PosterItem): string {
  return `library-detail-${encodeURIComponent(item.item_id)}`;
}

/**
 * The Jellyfin cover, proxied by the console so the key never reaches the page.
 * An item the server cannot render (no key, upstream 404) leaves a blank block
 * rather than a broken-image icon; the name beside it is the real information.
 */
function Cover({ item }: { item: PosterItem }) {
  const [failed, setFailed] = useState(false);
  if (failed) {
    return (
      <span
        data-testid="cover-fallback"
        aria-hidden="true"
        className="block h-[60px] w-[40px] rounded-panel border border-line-subtle bg-canvas"
      />
    );
  }
  return (
    <img
      src={`/api/preview/jellyfin/${encodeURIComponent(item.item_id)}`}
      alt=""
      width={40}
      height={60}
      loading="lazy"
      decoding="async"
      data-testid="cover-image"
      onError={() => setFailed(true)}
      className="h-[60px] w-[40px] rounded-panel border border-line-subtle bg-canvas object-cover"
    />
  );
}

function formatAbsolute(value: string | null | undefined): string {
  if (!value) return MISSING;
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? MISSING
    : date.toLocaleString(undefined, {
      dateStyle: "medium",
      timeStyle: "short",
    });
}

/** Compact age of a timestamp; the exact local time rides along as a tooltip. */
function relativeTime(value: string | null | undefined): {
  short: string;
  full: string;
} {
  if (!value) return { short: MISSING, full: "Never updated" };
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return { short: MISSING, full: "Unknown timestamp" };
  }
  const full = formatAbsolute(value);
  const age = Date.now() - date.getTime();
  if (age < 60_000) return { short: "just now", full };
  const minutes = Math.floor(age / 60_000);
  if (minutes < 60) return { short: `${minutes}m ago`, full };
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return { short: `${hours}h ago`, full };
  const days = Math.floor(hours / 24);
  if (days < 7) return { short: `${days}d ago`, full };
  const sameYear = date.getFullYear() === new Date().getFullYear();
  return {
    short: date.toLocaleDateString(undefined, {
      month: "short",
      day: "numeric",
      ...(sameYear ? {} : { year: "numeric" }),
    }),
    full,
  };
}

/** IMDb ids that appear on more than one row *of the current page*. */
function repeatedImdbIds(items: PosterItem[]): Set<string> {
  const seen = new Set<string>();
  const repeated = new Set<string>();
  for (const item of items) {
    const id = item.imdb_id;
    if (!id) continue;
    if (seen.has(id)) repeated.add(id);
    else seen.add(id);
  }
  return repeated;
}

function describeRetryError(error: Error): string {
  if (error.name === "TimeoutError" || error.name === "AbortError") {
    return `The console got no answer in ${
      RETRY_TIMEOUT_MS / 1000
    } seconds. Try again.`;
  }
  if (error instanceof ApiError) {
    if (error.status === 409) {
      return "A run or a retry is in progress — try again in a moment.";
    }
    if (error.status === 404) return "This item no longer exists.";
    if (error.status === 503) return "The database is unavailable right now.";
  }
  return error.message || "The retry could not be started.";
}

interface RetryWatch {
  /** Row state at acceptance; any change means the retry has landed. */
  signature: string;
  startedAt: number;
  /** How long the row may still change before the watch gives up. */
  deadlineMs: number;
  /** When to stop showing progress; the watch keeps polling until `deadlineMs`. */
  quietAtMs: number;
  /** The neutral note shown once the watch goes quiet. */
  settledNotice: string;
  /** True past `quietAtMs`: no spinner and a note, but still watching for a change. */
  quiet: boolean;
}

interface RetryNotice {
  /** Row state when the watch gave up; a later change drops the note. */
  signature: string;
  text: string;
}

interface RetryState {
  watches: Record<string, RetryWatch>;
  /** Notes left by watches that settled unchanged, one per row. */
  notices: Record<string, RetryNotice>;
}

/** Everything a retry can move, in one comparable value. */
function retrySignature(item: PosterItem): string {
  return [item.last_error, item.image_tag, item.error_at, item.updated_at].join(
    "\u0000",
  );
}

/** How a retry on this row can end, and how long to wait before saying so.
 *
 * The endpoint is fire-and-forget (`202` for both an update and a skip), so
 * only the row itself can tell the two apart. A row already marked as having
 * no poster at its source *probably* has nothing to update, so its spinner
 * stops after a few seconds and a neutral note takes over. That note is only a
 * reading of the row as it was: the poster can reappear at the source and the
 * retry can still land afterwards, so the watch keeps polling for the whole
 * window and a change there replaces the note with the updated row.
 */
function retryWatch(item: PosterItem): RetryWatch {
  const missingSource = item.last_error === MISSING_SOURCE_ERROR;
  return {
    signature: retrySignature(item),
    startedAt: Date.now(),
    deadlineMs: RETRY_MAX_MS,
    quietAtMs: missingSource ? RETRY_NO_SOURCE_MS : RETRY_MAX_MS,
    settledNotice: missingSource ? MISSING_SOURCE_NOTICE : NO_CHANGE_NOTICE,
    quiet: false,
  };
}

interface RetryButtonProps {
  itemId: string;
  label: string;
  /** True while the parent is polling this row towards its new state. */
  retrying: boolean;
  /** Why this row can never be retried; a value disables the button. */
  blockedReason?: string;
  /** A neutral note the parent left when a retry settled without changing. */
  settledNotice?: string;
  onAccepted: () => void;
}

/**
 * The per-row action. It owns its request, so one row's retry never disables
 * another's. The "Retrying…" state is the parent's: a `202` only means the
 * work was queued, so the row stays busy until the table actually changes.
 *
 * A row with nothing to fetch (no IMDb id) keeps the button, disabled and
 * explained, rather than hiding it: the row stays comparable with its
 * neighbours and the reason is in the page instead of in a log.
 */
function RetryButton({
  itemId,
  label,
  retrying,
  blockedReason,
  settledNotice,
  onAccepted,
}: RetryButtonProps) {
  const [notice, setNotice] = useState<string | null>(null);
  const reasonId = useId();

  const mutation = useMutation<RunResponse, Error, void>({
    mutationFn: () => retryItem(itemId, AbortSignal.timeout(RETRY_TIMEOUT_MS)),
    onSuccess: () => {
      setNotice(null);
      onAccepted();
    },
    onError: (error) => setNotice(describeRetryError(error)),
  });

  const blocked = blockedReason !== undefined;
  const busy = mutation.isPending || retrying;
  // A request-level failure is red and wins; the parent's note is neutral and
  // only describes a retry that settled without changing anything.
  const outcome = notice ?? (busy ? null : settledNotice);

  return (
    <div className="flex flex-col items-end gap-1">
      <button
        type="button"
        onClick={() => {
          setNotice(null);
          mutation.mutate();
        }}
        disabled={busy || blocked}
        title={blockedReason}
        aria-describedby={blocked ? reasonId : undefined}
        className={SECONDARY}
      >
        {busy ? "Retrying…" : "Retry"} <span className="sr-only">{label}</span>
      </button>
      {blocked
        ? <span id={reasonId} className="sr-only">{blockedReason}</span>
        : null}
      {outcome
        ? (
          <p
            role="status"
            className={`max-w-[32ch] text-right text-[11px] ${
              notice ? "text-danger" : "text-muted"
            }`}
          >
            {outcome}
          </p>
        )
        : null}
    </div>
  );
}

export function Library() {
  const queryClient = useQueryClient();
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [type, setType] = useState("");
  const [state, setState] = useState<StateFilter>("all");
  const [offset, setOffset] = useState(0);
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [retryState, setRetryState] = useState<RetryState>({
    watches: {},
    notices: {},
  });

  useEffect(() => {
    if (search === query) return;
    const id = window.setTimeout(() => {
      setQuery(search);
      setOffset(0);
    }, SEARCH_DEBOUNCE_MS);
    return () => window.clearTimeout(id);
  }, [search, query]);

  const params: ItemsQuery = {
    offset,
    limit: PAGE_SIZE,
    q: query || undefined,
    type: type || undefined,
    state,
  };

  const itemsQuery = useQuery({
    queryKey: ["items", params],
    queryFn: ({ signal }) => getItems(params, signal),
    placeholderData: keepPreviousData,
  });

  const data = itemsQuery.data;

  // A `202` only queues the work; the row changes when the worker is done, so
  // every unsettled retry keeps the table on a slow poll. The watch ends when
  // the row's state actually moves, when the row leaves the page, or when its
  // own deadline passes; a retry that ends as a skip moves nothing, so the
  // deadline is what settles it - with a neutral note instead of silence.
  //
  // A watch can go quiet before its deadline: the row then shows the note and
  // no spinner, but keeps being polled, so a change that lands late (a poster
  // back at the source, an upload that took longer than the note) is still seen
  // and removes the note rather than leaving it beside an updated row.
  const watching = Object.keys(retryState.watches).length > 0;

  useEffect(() => {
    if (!watching) return;
    const id = window.setInterval(() => {
      void queryClient.invalidateQueries({ queryKey: ["items"] });
      setRetryState((current) => {
        const now = Date.now();
        const watches: Record<string, RetryWatch> = {};
        const notices = { ...current.notices };
        let changed = false;
        for (const [itemId, watch] of Object.entries(current.watches)) {
          const age = now - watch.startedAt;
          if (age >= watch.deadlineMs) {
            notices[itemId] = {
              signature: watch.signature,
              text: watch.settledNotice,
            };
            changed = true;
          } else if (!watch.quiet && age >= watch.quietAtMs) {
            notices[itemId] = {
              signature: watch.signature,
              text: watch.settledNotice,
            };
            watches[itemId] = { ...watch, quiet: true };
            changed = true;
          } else {
            watches[itemId] = watch;
          }
        }
        return changed ? { watches, notices } : current;
      });
    }, RETRY_POLL_MS);
    return () => window.clearInterval(id);
  }, [watching, queryClient]);

  useEffect(() => {
    if (!data) return;
    setRetryState((current) => {
      const watches = { ...current.watches };
      const notices = { ...current.notices };
      let changed = false;
      for (const [itemId, watch] of Object.entries(current.watches)) {
        const row = data.items.find((item) => item.item_id === itemId);
        if (!row || retrySignature(row) !== watch.signature) {
          delete watches[itemId];
          changed = true;
        }
      }
      // A note describes the row as it was when its retry gave up; a row that
      // moved afterwards makes it stale, and so does a row that left the page.
      for (const [itemId, notice] of Object.entries(current.notices)) {
        const row = data.items.find((item) => item.item_id === itemId);
        if (!row || retrySignature(row) !== notice.signature) {
          delete notices[itemId];
          changed = true;
        }
      }
      return changed ? { watches, notices } : current;
    });
  }, [data]);

  const onRetryAccepted = useCallback(
    (item: PosterItem) => {
      setRetryState((current) => {
        const notices = { ...current.notices };
        delete notices[item.item_id];
        return {
          notices,
          watches: {
            ...current.watches,
            [item.item_id]: retryWatch(item),
          },
        };
      });
      void queryClient.invalidateQueries({ queryKey: ["items"] });
    },
    [queryClient],
  );

  // A retry that shrinks the filtered set can strand the view on an empty page
  // that no longer exists; fall back to the new last page instead.
  useEffect(() => {
    if (!data || data.items.length > 0 || data.total === 0) return;
    if (offset <= 0) return;
    const lastPage = Math.floor((data.total - 1) / PAGE_SIZE) * PAGE_SIZE;
    if (lastPage < offset) setOffset(lastPage);
  }, [data, offset]);

  const hasFilters = query !== "" || type !== "" || state !== "all";

  const repeatedImdb = repeatedImdbIds(data?.items ?? []);

  function resetPaging() {
    setOffset(0);
    setExpandedId(null);
  }

  function clearFilters() {
    setSearch("");
    setQuery("");
    setType("");
    setState("all");
    resetPaging();
  }

  const columns: Column<PosterItem>[] = [
    {
      id: "cover",
      header: "Cover",
      className: "w-14",
      cell: (item) => <Cover item={item} />,
    },
    {
      id: "name",
      header: "Name",
      cell: (item) => (
        <div className="max-w-[38ch]">
          <p className="truncate" title={item.name ?? undefined}>
            {item.name ?? MISSING}
          </p>
          <p
            className="truncate font-mono text-[11px] text-muted"
            title={item.item_id}
          >
            {item.item_id}
          </p>
        </div>
      ),
    },
    {
      id: "type",
      header: "Type",
      className: "whitespace-nowrap",
      cell: (item) => item.type ?? MISSING,
    },
    {
      id: "imdb",
      header: "IMDb",
      className: "whitespace-nowrap",
      cell: (item) => (
        <span className="flex items-center gap-1.5">
          <span className="font-mono text-[12px]">
            {item.imdb_id ?? MISSING}
          </span>
          {item.imdb_id && repeatedImdb.has(item.imdb_id)
            ? (
              <span
                className="rounded-panel border border-line-subtle px-1.5 py-0.5 text-[11px] text-muted"
                title="Another item on this page has the same IMDb id"
              >
                same IMDb
              </span>
            )
            : null}
        </span>
      ),
    },
    {
      id: "updated",
      header: "Updated",
      className: "whitespace-nowrap",
      cell: (item) => {
        const updated = relativeTime(item.updated_at);
        return <span title={updated.full}>{updated.short}</span>;
      },
    },
    {
      id: "state",
      header: "State",
      className: "whitespace-nowrap",
      cell: (item) => {
        const expanded = expandedId === item.item_id;
        const error = itemError(item);
        return (
          <StatusPill
            state={itemState(item)}
            error={error}
            expanded={expanded}
            controls={detailsId(item)}
            onToggle={error
              ? () => setExpandedId(expanded ? null : item.item_id)
              : undefined}
          />
        );
      },
    },
    {
      id: "actions",
      header: "Actions",
      className: "text-right",
      cell: (item) => {
        // A quiet watch still polls for a late change but no longer spins; the
        // note it left is the parent's and is dropped as soon as the row moves.
        const watch = retryState.watches[item.item_id];
        return (
          <RetryButton
            itemId={item.item_id}
            label={itemLabel(item)}
            retrying={watch !== undefined && !watch.quiet}
            blockedReason={item.imdb_id ? undefined : NO_IMDB_RETRY_REASON}
            settledNotice={retryState.notices[item.item_id]?.text}
            onAccepted={() => onRetryAccepted(item)}
          />
        );
      },
    },
  ];

  const total = data?.total ?? 0;
  const page = Math.floor(offset / PAGE_SIZE) + 1;
  const pageCount = Math.max(1, Math.ceil(total / PAGE_SIZE));

  return (
    <div className="mt-4">
      <div className="flex flex-wrap items-end gap-3">
        <label
          htmlFor="library-search"
          className="flex flex-col gap-1 text-[11px] text-muted"
        >
          Search
          <input
            id="library-search"
            type="search"
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            placeholder="Name"
            className={`${CONTROL} w-full px-2.5 placeholder:text-muted sm:w-64`}
          />
        </label>

        <label
          htmlFor="library-type"
          className="flex flex-col gap-1 text-[11px] text-muted"
        >
          Type
          <select
            id="library-type"
            value={type}
            onChange={(event) => {
              setType(event.target.value);
              resetPaging();
            }}
            className={`${CONTROL} px-2`}
          >
            {["", ...FILTER_TYPES].map((value) => (
              <option key={value || "any"} value={value}>
                {TYPE_LABELS[value] ?? value}
              </option>
            ))}
          </select>
        </label>

        <label
          htmlFor="library-state"
          className="flex flex-col gap-1 text-[11px] text-muted"
        >
          State
          <select
            id="library-state"
            value={state}
            onChange={(event) => {
              setState(event.target.value as StateFilter);
              resetPaging();
            }}
            className={`${CONTROL} px-2`}
          >
            {FILTER_STATES.map((value) => (
              <option key={value} value={value}>
                {STATE_LABELS[value]}
              </option>
            ))}
          </select>
        </label>

        {hasFilters
          ? (
            <button type="button" onClick={clearFilters} className={SECONDARY}>
              Clear filters
            </button>
          )
          : null}
      </div>

      {itemsQuery.isError
        ? (
          <p
            role="alert"
            className="mt-4 rounded-panel border border-danger/40 bg-surface p-3 text-[12px] text-danger"
          >
            Could not load the library. {itemsQuery.error.message}
          </p>
        )
        : null}

      <div className="mt-3">
        {itemsQuery.isLoading
          ? (
            <p role="status" className="text-[13px] text-muted">
              Loading items…
            </p>
          )
          : data && data.items.length === 0
          ? (
            <div
              role="status"
              className="rounded-panel border border-line-subtle bg-surface p-6 text-center"
            >
              <p className="text-[13px]">
                {hasFilters
                  ? "No posters match these filters."
                  : "No posters yet."}
              </p>
              <p className="mt-1 text-[12px] text-muted">
                {hasFilters
                  ? "Clear the search or the filters to see the whole library."
                  : "Run a refresh first; items whose fetch failed stay listed here so they can be retried."}
              </p>
            </div>
          )
          : data
          ? (
            <DataTable
              label="Poster items"
              columns={columns}
              rows={data.items}
              rowId={(item) => item.item_id}
              detailsId={detailsId}
              details={(item) => {
                const error = itemError(item);
                return error && expandedId === item.item_id
                  ? (
                    <div className="flex flex-col gap-0.5">
                      <p className="text-danger">{error}</p>
                      <p>
                        Last attempt: {formatAbsolute(item.error_at)}
                      </p>
                    </div>
                  )
                  : null;
              }}
            />
          )
          : null}
      </div>

      {data && total > 0
        ? (
          <div className="mt-3 flex flex-wrap items-center justify-between gap-2 text-[12px] text-muted">
            <p>
              {total} {total === 1 ? "item" : "items"} · Page {page} of{" "}
              {pageCount}
            </p>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
                disabled={offset === 0 || itemsQuery.isFetching}
                className={SECONDARY}
              >
                Previous
              </button>
              <button
                type="button"
                onClick={() => setOffset(offset + PAGE_SIZE)}
                disabled={offset + PAGE_SIZE >= total || itemsQuery.isFetching}
                className={SECONDARY}
              >
                Next
              </button>
            </div>
          </div>
        )
        : null}
    </div>
  );
}

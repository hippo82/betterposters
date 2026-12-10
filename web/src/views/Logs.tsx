import { useCallback, useEffect, useId, useRef, useState } from "react";
import { getLogs, type LogEntry } from "../api";
import { usePolling } from "../hooks/usePolling";

const POLL_MS = 2_000;
/** Client-side cap so a long session cannot grow the pane without bound. */
const MAX_LINES = 2_000;
const BOTTOM_SLACK_PX = 24;

const LEVELS = [
  "ALL",
  "DEBUG",
  "INFO",
  "WARNING",
  "ERROR",
  "CRITICAL",
] as const;
type LevelFilter = (typeof LEVELS)[number];

/**
 * The server reads `level` as a minimum severity, so a filter is a threshold:
 * "warning" also returns errors and criticals.
 */
const LEVEL_LABEL: Record<LevelFilter, string> = {
  ALL: "All levels",
  DEBUG: "Debug and above",
  INFO: "Info and above",
  WARNING: "Warning and above",
  ERROR: "Error and above",
  CRITICAL: "Critical only",
};

/**
 * logbuf's page size. The client never sends `limit`, so a `limited` response
 * always holds the newest 500 matching lines.
 */
const PAGE_LIMIT = 500;

// Colour never carries the level on its own: the level text is always there.
const LEVEL_COLOUR: Record<string, string> = {
  DEBUG: "text-muted",
  INFO: "text-accent",
  WARNING: "text-warn",
  ERROR: "text-danger",
  CRITICAL: "text-danger",
};

const CONTROL =
  "min-h-11 rounded-panel border border-line bg-surface text-[12px] text-ink md:min-h-8";
const SECONDARY =
  "inline-flex min-h-11 items-center justify-center rounded-panel border border-line bg-surface px-2.5 text-[12px] text-ink transition-colors duration-150 ease-out hover:border-accent active:scale-[0.98] md:min-h-8";

function pad(value: number): string {
  return String(value).padStart(2, "0");
}

/** `HH:MM:SS` in the operator's own timezone; the server sends UTC ISO-8601. */
function formatTime(ts: string): string {
  const date = new Date(ts);
  if (Number.isNaN(date.getTime())) return "--:--:--";
  const hours = pad(date.getHours());
  const minutes = pad(date.getMinutes());
  const seconds = pad(date.getSeconds());
  return `${hours}:${minutes}:${seconds}`;
}

function formatFullTime(ts: string): string {
  const date = new Date(ts);
  if (Number.isNaN(date.getTime())) return "Unknown timestamp";
  return date.toLocaleString(undefined, {
    dateStyle: "medium",
    timeStyle: "medium",
  });
}

interface MergeResult {
  lines: LogEntry[];
  added: number;
}

/**
 * Append entries newer than the newest line already shown.
 *
 * Ids are contiguous per process, so "newer than the last id" both appends and
 * dedupes: a response that repeats its boundary entry cannot duplicate a line.
 */
function appendEntries(lines: LogEntry[], entries: LogEntry[]): MergeResult {
  const last = lines.at(-1);
  const lastId = last ? last.id : Number.NEGATIVE_INFINITY;
  const fresh = entries.filter((entry) => entry.id > lastId);
  if (fresh.length === 0) return { lines, added: 0 };
  const merged = lines.concat(fresh);
  return {
    lines: merged.length > MAX_LINES ? merged.slice(-MAX_LINES) : merged,
    added: fresh.length,
  };
}

interface TailState {
  lines: LogEntry[];
  /** Lines arrived while autoscroll was off and have not been seen yet. */
  pending: number;
  /** The server's ring evicted lines older than the cursor. */
  dropped: boolean;
  /** More matches were queued than one page holds. */
  limited: boolean;
}

const EMPTY_TAIL: TailState = {
  lines: [],
  pending: 0,
  dropped: false,
  limited: false,
};

/**
 * Where to resume reading the server's ring.
 *
 * Entry ids restart at 1 with every process, so a position is only meaningful
 * inside the epoch that issued it: the epoch travels with the cursor and a
 * mismatch invalidates it.
 */
interface Cursor {
  epoch: string | null;
  after: number | null;
}

function LogLine({ entry }: { entry: LogEntry }) {
  const colour = LEVEL_COLOUR[entry.level.toUpperCase()] ?? "text-ink";
  return (
    <div
      data-testid="log-line"
      className="flex gap-2 px-2 py-0.5 hover:bg-canvas"
    >
      <time
        dateTime={entry.ts}
        title={formatFullTime(entry.ts)}
        className="shrink-0 text-muted"
      >
        {formatTime(entry.ts)}
      </time>
      {/* Wide enough for the longest level name (CRITICAL) at this size. */}
      <span className={`w-[5rem] shrink-0 font-semibold ${colour}`}>
        {entry.level}
      </span>
      <p className="min-w-0 flex-1 break-words">
        <span className="text-muted">{entry.name}</span>{" "}
        <span className="whitespace-pre-wrap">{entry.message}</span>
      </p>
    </div>
  );
}

interface LogTailProps {
  level: LevelFilter;
  autoscroll: boolean;
  onAutoscrollChange: (on: boolean) => void;
}

function LogTail({ level, autoscroll, onAutoscrollChange }: LogTailProps) {
  // A fresh cache entry per mount: switching back to a level must start from
  // the retained tail, not replay the last poll's one-line page.
  const tailId = useId();
  const scrollRef = useRef<HTMLDivElement>(null);
  const cursorRef = useRef<Cursor>({ epoch: null, after: null });
  const [tail, setTail] = useState<TailState>(EMPTY_TAIL);
  const autoscrollRef = useRef(autoscroll);
  const [generation, setGeneration] = useState(0);
  const lostServerRef = useRef(false);
  // The first page of a mount (or a level switch, which remounts this) is a
  // baseline, not a backlog: it must not tell a paused reader that every line
  // on screen is new.
  const firstReportRef = useRef(true);

  useEffect(() => {
    autoscrollRef.current = autoscroll;
  }, [autoscroll]);

  const fetchTail = useCallback(
    (signal?: AbortSignal) =>
      getLogs(
        {
          after: cursorRef.current.after ?? undefined,
          level: level === "ALL" ? undefined : level,
        },
        signal,
      ),
    [level],
  );

  const poll = usePolling(fetchTail, POLL_MS, true, [
    "logs",
    level,
    tailId,
    generation,
  ]);
  const report = poll.data;

  // `/api/logs` reads only the in-process ring, so a failure means the server
  // went away and may have restarted with fresh ids. The cursor cannot be
  // trusted after that; the next successful read starts the tail over.
  useEffect(() => {
    if (poll.isError) lostServerRef.current = true;
  }, [poll.isError]);

  useEffect(() => {
    if (!report) return;

    const firstReport = firstReportRef.current;

    // A restart the polls never observed: the epoch changed, ids start at 1
    // again and the cursor addresses a ring that no longer exists. A page
    // fetched with that cursor is unusable too - `id > dead cursor` either
    // hides the new process's first lines or filters them all out, and its
    // `dropped` flag was computed against a foreign id space. Drop the tail
    // and the page, and re-read the ring from the beginning.
    if (
      lostServerRef.current === false &&
      cursorRef.current.epoch !== null &&
      report.epoch !== cursorRef.current.epoch
    ) {
      // No `after`: the server answers with the whole retained window and its
      // own, honest `dropped`. Never `oldest_id` here - the server selects
      // `id > after`, so it would skip the oldest retained line.
      cursorRef.current = { epoch: report.epoch, after: null };
      // The re-read page is a baseline, not a backlog: a restart is not "N new
      // lines arrived while you were reading".
      firstReportRef.current = true;
      setTail(EMPTY_TAIL);
      setGeneration((value) => value + 1);
      return;
    }

    if (lostServerRef.current) {
      lostServerRef.current = false;
      cursorRef.current = { epoch: report.epoch, after: null };
      setTail(EMPTY_TAIL);
      setGeneration((value) => value + 1);
      return;
    }

    cursorRef.current = {
      epoch: report.epoch,
      after: report.truncated
        // `oldest_id`, never 0: the ring drops its oldest entries and the
        // client must resume at the oldest one it can actually still get. With
        // rows in hand `next_after` is already newer, so the floor is a no-op.
        ? Math.max(report.oldest_id ?? 0, report.next_after)
        : report.next_after,
    };

    setTail((prev) => {
      if (report.truncated) {
        const lines = report.entries.slice(-MAX_LINES);
        return {
          lines,
          pending: firstReport || autoscrollRef.current ? 0 : lines.length,
          dropped: report.dropped,
          limited: report.limited,
        };
      }
      const { lines, added } = appendEntries(prev.lines, report.entries);
      if (added === 0) return prev;
      return {
        lines,
        pending: firstReport || autoscrollRef.current
          ? 0
          : Math.min(prev.pending + added, MAX_LINES),
        dropped: prev.dropped,
        // The cap applied to one response; once its cursor is consumed the
        // tail is incremental again and the notice would be stale.
        limited: false,
      };
    });
    firstReportRef.current = false;
  }, [report]);

  // Keep the newest line in view while autoscroll is on. Assignment, not
  // scrollTo({ behavior: "smooth" }): a 2 s tail must not animate.
  useEffect(() => {
    if (!autoscroll) return;
    const element = scrollRef.current;
    if (element) element.scrollTop = element.scrollHeight;
  }, [autoscroll, tail.lines]);

  function clearPending() {
    setTail((prev) => (prev.pending === 0 ? prev : { ...prev, pending: 0 }));
  }

  function handleScroll() {
    const element = scrollRef.current;
    if (!element) return;
    const distance = element.scrollHeight - element.scrollTop -
      element.clientHeight;
    if (distance <= BOTTOM_SLACK_PX) {
      if (!autoscroll) onAutoscrollChange(true);
      clearPending();
    } else if (autoscroll) {
      onAutoscrollChange(false);
    }
  }

  function jumpToLatest() {
    clearPending();
    onAutoscrollChange(true);
    const element = scrollRef.current;
    if (!element) return;
    element.scrollTop = element.scrollHeight;
    // The pane is what the operator just moved; leaving focus on a button (or
    // falling back to <body> once it unmounts) would lose their place.
    element.focus();
  }

  const error = poll.isError ? poll.error.message : null;
  const jumpLabel = `${tail.pending} new ${
    tail.pending === 1 ? "line" : "lines"
  } — jump to latest`;

  return (
    <div className="mt-3">
      <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-muted">
        <button
          type="button"
          aria-pressed={autoscroll}
          onClick={() =>
            autoscroll ? onAutoscrollChange(false) : jumpToLatest()}
          className={SECONDARY}
        >
          Autoscroll
        </button>
        <div className="flex items-center gap-2">
          {!autoscroll && tail.pending === 0
            ? <span>Autoscroll paused</span>
            : null}
          {/* Announce the arriving-lines control only, not the counter. */}
          <span aria-live="polite">
            {!autoscroll && tail.pending > 0
              ? (
                <button
                  type="button"
                  onClick={jumpToLatest}
                  className={`${SECONDARY} border-accent/60`}
                >
                  {jumpLabel}
                </button>
              )
              : null}
          </span>
          {tail.lines.length > 0
            ? (
              <span>
                {tail.lines.length} {tail.lines.length === 1 ? "line" : "lines"}
              </span>
            )
            : null}
        </div>
      </div>

      {tail.dropped || tail.limited
        ? (
          <div
            role="status"
            className={`mt-2 rounded-panel border bg-surface px-2.5 py-1.5 text-[11px] text-muted ${
              tail.dropped ? "border-warn/40" : "border-line"
            }`}
          >
            {tail.dropped
              ? (
                <p className="text-warn">
                  Older lines were dropped from the server's log buffer.
                </p>
              )
              : null}
            {tail.limited
              ? <p>Showing the newest {PAGE_LIMIT} lines.</p>
              : null}
          </div>
        )
        : null}

      {error
        ? (
          <p
            role="alert"
            className="mt-2 rounded-panel border border-danger/40 bg-surface p-3 text-[12px] text-danger"
          >
            Could not read the log. {error}
          </p>
        )
        : null}

      {
        /* Quiet pane: a live line per poll would queue for a screen reader.
          tabIndex 0 (not -1) keeps the scrollable region in the tab order so a
          keyboard user can scroll it at all (WCAG 2.1.1); focus() works either
          way. */
      }
      <div
        ref={scrollRef}
        role="log"
        aria-label="Process log"
        aria-live="off"
        tabIndex={0}
        onScroll={handleScroll}
        className="mt-2 h-[60vh] min-h-40 overflow-y-auto rounded-panel border border-line-subtle bg-surface py-1 font-mono text-[12px] leading-[1.55]"
      >
        {tail.lines.map((entry) => <LogLine key={entry.id} entry={entry} />)}
        {tail.lines.length === 0 && !error
          ? (
            <p role="status" className="px-2 py-1 text-muted">
              {poll.isPending ? "Loading log…" : "No log lines yet."}
            </p>
          )
          : null}
      </div>
    </div>
  );
}

export function Logs() {
  const [level, setLevel] = useState<LevelFilter>("ALL");
  const [autoscroll, setAutoscroll] = useState(true);

  return (
    <div className="mt-4">
      <label
        htmlFor="logs-level"
        className="flex w-fit flex-col gap-1 text-[11px] text-muted"
      >
        Level
        <select
          id="logs-level"
          value={level}
          onChange={(event) => setLevel(event.target.value as LevelFilter)}
          title={LEVEL_LABEL[level]}
          className={`${CONTROL} px-2`}
        >
          {LEVELS.map((value) => (
            <option key={value} value={value} title={LEVEL_LABEL[value]}>
              {LEVEL_LABEL[value]}
            </option>
          ))}
        </select>
      </label>

      <LogTail
        key={level}
        level={level}
        autoscroll={autoscroll}
        onAutoscrollChange={setAutoscroll}
      />
    </div>
  );
}

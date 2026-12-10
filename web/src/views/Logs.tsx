import { useCallback, useEffect, useId, useRef, useState } from "react";
import { getLogs, type LogEntry } from "../api";
import { usePolling } from "../hooks/usePolling";

const POLL_MS = 2_000;
/** Client-side cap so a long session cannot grow the pane without bound. */
const MAX_LINES = 2_000;
const BOTTOM_SLACK_PX = 24;

const LEVELS = ["ALL", "DEBUG", "INFO", "WARNING", "ERROR"] as const;
type LevelFilter = (typeof LEVELS)[number];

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
  /** The server dropped lines older than what it still retains. */
  dropped: boolean;
}

const EMPTY_TAIL: TailState = { lines: [], pending: 0, dropped: false };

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
  const cursorRef = useRef<number | null>(null);
  const [tail, setTail] = useState<TailState>(EMPTY_TAIL);
  const autoscrollRef = useRef(autoscroll);
  const [generation, setGeneration] = useState(0);
  const lostServerRef = useRef(false);

  useEffect(() => {
    autoscrollRef.current = autoscroll;
  }, [autoscroll]);

  const fetchTail = useCallback(
    (signal?: AbortSignal) =>
      getLogs(
        {
          after: cursorRef.current ?? undefined,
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

    if (lostServerRef.current) {
      lostServerRef.current = false;
      cursorRef.current = null;
      setTail(EMPTY_TAIL);
      setGeneration((value) => value + 1);
      return;
    }

    cursorRef.current = report.truncated
      // `oldest_id`, never 0: the ring drops its oldest entries and the client
      // must resume at the oldest one it can actually still get. With rows in
      // hand `next_after` is already newer, so the floor is a no-op.
      ? Math.max(report.oldest_id ?? 0, report.next_after)
      : report.next_after;

    setTail((prev) => {
      if (report.truncated) {
        const lines = report.entries.slice(-MAX_LINES);
        return {
          lines,
          pending: autoscrollRef.current ? 0 : lines.length,
          dropped: true,
        };
      }
      const { lines, added } = appendEntries(prev.lines, report.entries);
      if (added === 0) return prev;
      return {
        lines,
        pending: autoscrollRef.current
          ? 0
          : Math.min(prev.pending + added, MAX_LINES),
        dropped: prev.dropped,
      };
    });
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
    if (element) element.scrollTop = element.scrollHeight;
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

      {tail.dropped
        ? (
          <p
            role="status"
            className="mt-2 rounded-panel border border-warn/40 bg-surface px-2.5 py-1.5 text-[11px] text-warn"
          >
            Older lines were dropped from the server's log buffer.
          </p>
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

      {/* Quiet pane: a live line per poll would queue for a screen reader. */}
      <div
        ref={scrollRef}
        role="log"
        aria-label="Process log"
        aria-live="off"
        tabIndex={0}
        onScroll={handleScroll}
        className="mt-2 h-[60vh] min-h-40 overflow-y-auto rounded-panel border border-line bg-surface py-1 font-mono text-[12px] leading-[1.55]"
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
          className={`${CONTROL} px-2`}
        >
          {LEVELS.map((value) => (
            <option key={value} value={value}>{value}</option>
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

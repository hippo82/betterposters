import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { getSettings, getStatus, run, type StatusResponse } from "../api";
import { ProgressBar } from "../components/ProgressBar";
import { SettingsPanel } from "../components/SettingsPanel";
import { StatCard } from "../components/StatCard";
import { usePolling } from "../hooks/usePolling";

const RUNNING_POLL_MS = 2_000;
const IDLE_POLL_MS = 5_000;
const RUN_TIMEOUT_MS = 10_000;

const MISSING = "—";

// The server's `last_result.error_reason` value for a run with no Jellyfin URL
// or key stored; that case gets the one sentence that says what to do.
const UNCONFIGURED_REASON = "Jellyfin is not configured";

type Notice = { tone: "success" | "info" | "error"; text: string };

const NOTICE_COLOUR: Record<Notice["tone"], string> = {
  success: "text-ok",
  info: "text-warn",
  error: "text-danger",
};

// The server's `progress.reason` values; anything else is humanised below
// rather than shown as the raw token.
const RUN_REASONS: Record<string, string> = {
  scheduled: "Scheduled run",
  force: "Manual run with force",
  gui: "Started from the console",
  api: "Started from the API",
  "gui-retry": "Retrying one item",
};

const BUTTON =
  "inline-flex min-h-8 items-center rounded-panel border px-2.5 text-[12px] transition-colors duration-150 ease-out active:scale-[0.98] disabled:cursor-not-allowed disabled:opacity-50";
const PRIMARY =
  `${BUTTON} border-accent-strong bg-accent-strong font-medium text-white hover:bg-accent-strong-hover`;
const SECONDARY =
  `${BUTTON} border-line bg-surface text-ink hover:border-accent`;

function formatTimestamp(value: string | null | undefined): string {
  if (!value) return MISSING;
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? MISSING
    : date.toLocaleString(undefined, {
      dateStyle: "medium",
      timeStyle: "short",
    });
}

function formatDuration(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0) {
    return MISSING;
  }
  const seconds = Math.round(value);
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  const restSeconds = seconds % 60;
  if (minutes < 60) {
    return restSeconds ? `${minutes}m ${restSeconds}s` : `${minutes}m`;
  }
  const hours = Math.floor(minutes / 60);
  const restMinutes = minutes % 60;
  return restMinutes ? `${hours}h ${restMinutes}m` : `${hours}h`;
}

function describeReason(reason: string | null | undefined): string | null {
  if (!reason) return null;
  const known = RUN_REASONS[reason];
  if (known) return known;
  const words = reason.replace(/[-_]+/g, " ").trim();
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : reason;
}

function describeRunError(error: Error): string {
  if (error.name === "TimeoutError" || error.name === "AbortError") {
    return `The console got no answer from the server in ${
      RUN_TIMEOUT_MS / 1000
    } seconds. Check the GUI log and try again.`;
  }
  return error.message || "Could not start the run.";
}

function plural(count: number, noun: string): string {
  return `${count} ${noun}${count === 1 ? "" : "s"}`;
}

/**
 * One sentence for what the last run actually did. The counts are read only
 * after `error_reason` is ruled out, because a run stopped before the item loop
 * reports 0 / 0 / 0: nothing failed, and the reason says why it never started.
 */
function describeLastRun(
  last: Partial<StatusResponse["last_result"]>,
): string {
  const hasRun = last.updated != null || last.skipped != null ||
    last.errors != null || Boolean(last.last_run);
  if (!hasRun) return "No run yet.";

  const updated = last.updated ?? 0;
  const errors = last.errors ?? 0;
  const skipped = last.skipped ?? 0;

  if (updated > 0) {
    return `${plural(updated, "poster")} updated in the last run.`;
  }
  if (errors > 0) {
    return `The last run failed for ${plural(errors, "item")}; see the log.`;
  }
  if (skipped > 0) {
    return `The last run changed nothing — all ${
      plural(skipped, "item")
    } already matched the source.`;
  }
  return "The last run finished with nothing to do.";
}

/**
 * The line a run that never started gets instead of the count-derived
 * sentence. "Open Settings" is the phrase in the sentence, so the line reads as
 * one instruction; for the unconfigured case the copy is exactly what the run
 * needs the operator to do.
 */
function LastRunProblem({
  reason,
  onOpenSettings,
}: {
  reason: string;
  onOpenSettings: () => void;
}) {
  return (
    <p
      data-testid="last-run-error"
      className="mt-2 text-[12px] text-warn"
    >
      The last run could not start — {reason}.{" "}
      <button
        type="button"
        onClick={onOpenSettings}
        className="rounded-panel font-medium underline decoration-dotted underline-offset-2 transition-colors duration-150 ease-out hover:text-ink"
      >
        Open Settings
      </button>{" "}
      {reason === UNCONFIGURED_REASON
        ? "to connect it."
        : "to check the connection."}
    </p>
  );
}

function Fact({
  label,
  value,
  testId,
}: {
  label: string;
  value: string;
  testId: string;
}) {
  return (
    <div>
      <dt className="text-muted">{label}</dt>
      <dd data-testid={testId} className="mt-0.5">
        {value}
      </dd>
    </div>
  );
}

export function Dashboard({
  onOpenSettings,
}: {
  onOpenSettings: () => void;
}) {
  const queryClient = useQueryClient();
  const [pollMs, setPollMs] = useState(IDLE_POLL_MS);
  const [force, setForce] = useState(false);
  const [notice, setNotice] = useState<Notice | null>(null);

  // Same cache entry as the shell's connection poll, so the indicator and this
  // view can never disagree about the server.
  const status = usePolling(getStatus, pollMs, true, ["status"]);
  const settings = useQuery({
    queryKey: ["settings"],
    queryFn: ({ signal }) => getSettings(signal),
    staleTime: Infinity,
  });

  const isRunning = status.data?.progress?.running === true;

  useEffect(() => {
    setPollMs(isRunning ? RUNNING_POLL_MS : IDLE_POLL_MS);
  }, [isRunning]);

  const mutation = useMutation<{ status: string }, Error, boolean>({
    mutationFn: (forceRun) =>
      run(forceRun, AbortSignal.timeout(RUN_TIMEOUT_MS)),
    onSuccess: (result) => {
      if (result.status === "already running") {
        setNotice({
          tone: "info",
          text:
            "A run is already in progress. The buttons re-enable when it finishes.",
        });
      } else {
        setNotice({ tone: "success", text: "Refresh started." });
        setForce(false);
      }
      void queryClient.invalidateQueries({ queryKey: ["status"] });
    },
    onError: (error) => {
      setNotice({ tone: "error", text: describeRunError(error) });
    },
  });

  const last: Partial<StatusResponse["last_result"]> =
    status.data?.last_result ?? {};
  const progress = status.data?.progress ?? {};
  const reason = describeReason(progress.reason);
  const busy = isRunning || mutation.isPending;

  return (
    <div className="mt-4">
      <section aria-labelledby="dashboard-run-heading">
        <h2 id="dashboard-run-heading" className="text-[13px] font-semibold">
          Start a run
        </h2>
        <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-2">
          <button
            type="button"
            onClick={() => mutation.mutate(false)}
            disabled={busy}
            className={PRIMARY}
          >
            Refresh
          </button>
          <label className="flex items-center gap-2 text-[12px] text-muted">
            <input
              type="checkbox"
              checked={force}
              onChange={(event) => setForce(event.target.checked)}
              className="size-4 accent-accent"
            />
            Force the next run to re-upload every poster
          </label>
          <button
            type="button"
            onClick={() => mutation.mutate(true)}
            disabled={busy || !force}
            className={SECONDARY}
          >
            Force
          </button>
        </div>
        {/* Live region kept mounted so an inserted message is announced. */}
        <div aria-live="polite" className="min-h-5">
          {notice
            ? (
              <p
                className={`mt-1 text-[12px] ${NOTICE_COLOUR[notice.tone]}`}
              >
                {notice.text}
              </p>
            )
            : null}
        </div>
      </section>

      {isRunning
        ? (
          <section
            aria-labelledby="dashboard-progress-heading"
            className="mt-4"
          >
            <h2
              id="dashboard-progress-heading"
              className="text-[13px] font-semibold"
            >
              Run in progress
            </h2>
            <div className="mt-2">
              <ProgressBar progress={progress} />
              {reason
                ? (
                  <p className="mt-1.5 text-[12px] text-muted">
                    Reason: {reason}
                  </p>
                )
                : null}
            </div>
          </section>
        )
        : null}

      {status.isError
        ? (
          <p className="mt-4 rounded-panel border border-danger/40 bg-surface p-3 text-[12px] text-danger">
            Could not read the run status. {status.error.message}
          </p>
        )
        : null}

      <section aria-labelledby="dashboard-last-heading" className="mt-6">
        <h2 id="dashboard-last-heading" className="text-[13px] font-semibold">
          Last run
        </h2>
        {status.isLoading && !status.data
          ? <p className="mt-2 text-[13px] text-muted">Loading status…</p>
          : (
            <>
              <div className="mt-2 grid gap-3 sm:grid-cols-3">
                <StatCard
                  label="Updated"
                  total={last.updated}
                  movies={last.updated_movies}
                  series={last.updated_series}
                />
                <StatCard
                  label="Skipped"
                  total={last.skipped}
                  movies={last.skipped_movies}
                  series={last.skipped_series}
                />
                <StatCard
                  label="Errors"
                  total={last.errors}
                  movies={last.errors_movies}
                  series={last.errors_series}
                />
              </div>
              {last.error_reason
                ? (
                  <LastRunProblem
                    reason={last.error_reason}
                    onOpenSettings={onOpenSettings}
                  />
                )
                : (
                  <p
                    data-testid="last-run-summary"
                    className="mt-2 text-[12px] text-muted"
                  >
                    {describeLastRun(last)}
                  </p>
                )}
              <dl className="mt-4 grid gap-x-8 gap-y-2 text-[12px] sm:grid-cols-2 lg:grid-cols-4">
                <Fact
                  label="Last run"
                  value={formatTimestamp(last.last_run)}
                  testId="last-run"
                />
                <Fact
                  label="Next run"
                  value={formatTimestamp(last.next_run_at)}
                  testId="next-run"
                />
                <Fact
                  label="Duration"
                  value={formatDuration(last.duration_seconds)}
                  testId="duration"
                />
                <Fact
                  label="Uptime"
                  value={formatDuration(status.data?.uptime_seconds)}
                  testId="uptime"
                />
              </dl>
            </>
          )}
      </section>

      {settings.data ? <SettingsPanel settings={settings.data} /> : null}
    </div>
  );
}

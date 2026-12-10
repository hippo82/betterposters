import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { getSettings, getStatus, run, type StatusResponse } from "../api";
import { ProgressBar } from "../components/ProgressBar";
import { SettingsPanel } from "../components/SettingsPanel";
import { StatCard } from "../components/StatCard";
import { usePolling } from "../hooks/usePolling";

const RUNNING_POLL_MS = 2_000;
const IDLE_POLL_MS = 5_000;

const MISSING = "—";

type Notice = { tone: "info" | "error"; text: string };

const BUTTON =
  "inline-flex min-h-8 items-center rounded-panel border px-2.5 text-[12px] transition-colors duration-150 ease-out active:scale-[0.98] disabled:cursor-not-allowed disabled:opacity-50";
const PRIMARY =
  `${BUTTON} border-accent/70 bg-accent/10 text-ink hover:bg-accent/20`;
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

export function Dashboard() {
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
    mutationFn: (forceRun) => run(forceRun),
    onSuccess: (result) => {
      if (result.status === "already running") {
        setNotice({
          tone: "info",
          text:
            "A run is already in progress. The buttons re-enable when it finishes.",
        });
      } else {
        setNotice({ tone: "info", text: "Refresh started." });
        setForce(false);
      }
      void queryClient.invalidateQueries({ queryKey: ["status"] });
    },
    onError: (error) => {
      setNotice({
        tone: "error",
        text: error.message || "Could not start the run.",
      });
    },
  });

  const last: Partial<StatusResponse["last_result"]> =
    status.data?.last_result ?? {};
  const progress = status.data?.progress ?? {};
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
                className={`mt-1 text-[12px] ${
                  notice.tone === "error" ? "text-danger" : "text-warn"
                }`}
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
              {progress.reason
                ? (
                  <p className="mt-1.5 text-[12px] text-muted">
                    Reason: {progress.reason}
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

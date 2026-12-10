import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Progress, Settings, StatusResponse } from "../api";
import { getSettings, getStatus, run } from "../api";
import { Dashboard } from "./Dashboard";

vi.mock("../api", () => ({
  getSettings: vi.fn(),
  getStatus: vi.fn(),
  run: vi.fn(),
}));

const IDLE_PROGRESS = {
  running: false,
  phase: null,
  total: 0,
  processed: 0,
  started_at: null,
  reason: null,
} as const;

const FULL_STATUS: StatusResponse = {
  last_result: {
    updated: 12,
    skipped: 5,
    errors: 1,
    updated_movies: 9,
    skipped_movies: 4,
    errors_movies: 1,
    updated_series: 3,
    skipped_series: 1,
    errors_series: 0,
    last_run: "2026-12-10T09:30:00+00:00",
    next_run_at: "2026-12-10T10:00:00+00:00",
    duration_seconds: 125,
    uptime_seconds: 3725,
  },
  progress: IDLE_PROGRESS,
  gui_version: "2026-12-10",
  uptime_seconds: 3725,
};

const SETTINGS: Settings = {
  server_url: "http://jellyfin.local:8096",
  run_interval_minutes: 15,
  poster_lang: "en",
  update_seasons: true,
  check_workers: 8,
  api_port: 8080,
  gui_port: 8081,
  gui_bind: "0.0.0.0",
  // Deliberately not the masked value the server sends: a panel that
  // rendered whatever arrived would still show "***" in that case.
  api_key: "secret-key",
  api_token: "secret-token",
};

function runningStatus(): StatusResponse {
  return {
    ...FULL_STATUS,
    progress: {
      running: true,
      phase: "checking",
      total: 40,
      processed: 12,
      started_at: "2026-12-10T09:59:00+00:00",
      reason: "scheduled",
    },
  };
}

function renderDashboard() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  return render(
    <QueryClientProvider client={client}>
      <Dashboard />
    </QueryClientProvider>,
  );
}

function useStatus(payload: StatusResponse) {
  vi.mocked(getStatus).mockResolvedValue(payload);
}

beforeEach(() => {
  useStatus(FULL_STATUS);
  vi.mocked(getSettings).mockResolvedValue(SETTINGS);
  vi.mocked(run).mockResolvedValue({ status: "refresh started" });
});

describe("Dashboard", () => {
  it("renders the counts and the movie/series split from the last run", async () => {
    renderDashboard();

    const updated = await screen.findByRole("group", { name: "Updated" });
    expect(within(updated).getByTestId("stat-total")).toHaveTextContent("12");
    expect(updated).toHaveTextContent("Movies 9");
    expect(updated).toHaveTextContent("Series 3");

    const skipped = screen.getByRole("group", { name: "Skipped" });
    expect(within(skipped).getByTestId("stat-total")).toHaveTextContent("5");
    expect(skipped).toHaveTextContent("Movies 4");
    expect(skipped).toHaveTextContent("Series 1");

    const errors = screen.getByRole("group", { name: "Errors" });
    expect(within(errors).getByTestId("stat-total")).toHaveTextContent("1");
    expect(errors).toHaveTextContent("Movies 1");
    expect(errors).toHaveTextContent("Series 0");

    expect(screen.getByTestId("duration")).toHaveTextContent("2m 5s");
    expect(screen.getByTestId("uptime")).toHaveTextContent("1h 2m");
  });

  it("renders an em dash instead of NaN or an invalid date for missing values", async () => {
    useStatus({
      last_result: {},
      progress: {},
      gui_version: "dev",
      uptime_seconds: 1,
    });
    renderDashboard();

    const updated = await screen.findByRole("group", { name: "Updated" });
    expect(within(updated).getAllByText("—")).toHaveLength(3);
    expect(
      within(screen.getByRole("group", { name: "Skipped" })).getAllByText("—"),
    ).toHaveLength(3);
    expect(
      within(screen.getByRole("group", { name: "Errors" })).getAllByText("—"),
    ).toHaveLength(3);

    for (const field of ["last-run", "next-run", "duration"]) {
      expect(screen.getByTestId(field)).toHaveTextContent("—");
    }
    expect(screen.getByTestId("uptime")).toHaveTextContent("1s");
    expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
  });

  it("renders a labelled progress bar while a run is in progress", async () => {
    useStatus(runningStatus());
    renderDashboard();

    const bar = await screen.findByRole("progressbar", {
      name: "Checking posters",
    });
    expect(bar).toHaveAttribute("aria-valuenow", "12");
    expect(bar).toHaveAttribute("aria-valuemax", "40");
    expect(screen.getByText("12 / 40 (30%)")).toBeVisible();
    expect(screen.getByText("Reason: Scheduled run")).toBeVisible();
  });

  it("hides the progress bar when no run is in progress", async () => {
    renderDashboard();

    await screen.findByRole("group", { name: "Updated" });
    expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
  });

  it("posts a plain refresh with force: false", async () => {
    const user = userEvent.setup();
    renderDashboard();

    await user.click(await screen.findByRole("button", { name: "Refresh" }));

    await waitFor(() =>
      expect(run).toHaveBeenCalledWith(false, expect.anything())
    );
    const signal = vi.mocked(run).mock.calls[0]?.[1];
    expect(signal).toBeDefined();
    expect((signal as AbortSignal).aborted).toBe(false);
    const success = await screen.findByText("Refresh started.");
    expect(success).toBeVisible();
    expect(success).toHaveClass("text-ok");
  });

  it("keeps Force disabled until the confirmation checkbox is ticked", async () => {
    const user = userEvent.setup();
    renderDashboard();

    const forceButton = await screen.findByRole("button", { name: "Force" });
    expect(forceButton).toBeDisabled();

    await user.click(screen.getByRole("checkbox", { name: /force/i }));
    expect(forceButton).toBeEnabled();

    await user.click(forceButton);
    await waitFor(() =>
      expect(run).toHaveBeenCalledWith(true, expect.anything())
    );
  });

  it("disables both run buttons while a run is in progress", async () => {
    const user = userEvent.setup();
    useStatus(runningStatus());
    renderDashboard();

    await screen.findByRole("progressbar");
    expect(screen.getByRole("button", { name: "Refresh" })).toBeDisabled();

    await user.click(screen.getByRole("checkbox", { name: /force/i }));
    expect(screen.getByRole("button", { name: "Force" })).toBeDisabled();
  });

  it("surfaces a 202 already-running answer as an inline notice", async () => {
    const user = userEvent.setup();
    vi.mocked(run).mockResolvedValue({ status: "already running" });
    renderDashboard();

    await user.click(await screen.findByRole("button", { name: "Refresh" }));

    expect(
      await screen.findByText(/a run is already in progress/i),
    ).toBeVisible();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("renders the read-only settings, masks the secrets and names the restart", async () => {
    renderDashboard();

    expect(
      await screen.findByText("http://jellyfin.local:8096"),
    ).toBeVisible();
    expect(screen.getByText("Yes")).toBeVisible();
    expect(screen.getAllByText("***")).toHaveLength(2);
    // A regex, not the exact text: a row rendering "key secret-key" would still
    // contain the secret even though no text node equals it.
    expect(screen.queryByText(/secret-key/)).not.toBeInTheDocument();
    expect(screen.queryByText(/secret-token/)).not.toBeInTheDocument();
    expect(screen.getByText(/container restart/i)).toBeVisible();
  });

  it("names a run started through the API instead of title-casing the token", async () => {
    useStatus({
      ...FULL_STATUS,
      progress: {
        running: true,
        phase: "checking",
        total: 10,
        processed: 1,
        started_at: "2026-12-10T09:59:00+00:00",
        reason: "api",
      },
    });
    renderDashboard();

    expect(await screen.findByText("Reason: Started from the API"))
      .toBeVisible();
    expect(screen.queryByText("Reason: Api")).not.toBeInTheDocument();
  });

  it("falls back to a generic phase label for a phase this build does not know", async () => {
    useStatus({
      ...runningStatus(),
      progress: {
        ...runningStatus().progress,
        phase: "indexing" as Progress["phase"],
      },
    });
    renderDashboard();

    expect(
      await screen.findByRole("progressbar", { name: "Working" }),
    ).toBeVisible();
  });

  it("renders 0 / 0 while a run has not counted its work yet", async () => {
    useStatus({
      ...FULL_STATUS,
      progress: {
        running: true,
        phase: "checking",
        total: 0,
        processed: 0,
        started_at: null,
        reason: null,
      },
    });
    renderDashboard();

    const bar = await screen.findByRole("progressbar", {
      name: "Checking posters",
    });
    expect(bar).toHaveAttribute("aria-valuenow", "0");
    expect(bar).toHaveAttribute("aria-valuemax", "1");
    expect(screen.getByText("0 / 0 (0%)")).toBeVisible();
    expect(screen.queryByText(/NaN/)).not.toBeInTheDocument();
  });

  it("surfaces a failed POST as an inline error notice", async () => {
    const user = userEvent.setup();
    vi.mocked(run).mockRejectedValue(new Error("run in progress"));
    renderDashboard();

    await user.click(await screen.findByRole("button", { name: "Refresh" }));

    const notice = await screen.findByText("run in progress");
    expect(notice).toBeVisible();
    expect(notice).toHaveClass("text-danger");
    expect(screen.getByRole("button", { name: "Refresh" })).toBeEnabled();
  });

  it("reports a timed-out POST instead of staying pending forever", async () => {
    const user = userEvent.setup();
    vi.mocked(run).mockRejectedValue(
      new DOMException("The operation timed out.", "TimeoutError"),
    );
    renderDashboard();

    await user.click(await screen.findByRole("button", { name: "Refresh" }));

    const notice = await screen.findByText(/got no answer from the server/i);
    expect(notice).toBeVisible();
    expect(notice).toHaveClass("text-danger");
    expect(screen.getByRole("button", { name: "Refresh" })).toBeEnabled();
  });

  it("shows a banner when the status poll fails", async () => {
    vi.mocked(getStatus).mockRejectedValue(new Error("database unavailable"));
    renderDashboard();

    expect(
      await screen.findByText(/could not read the run status/i),
    ).toBeVisible();
    expect(screen.getByText(/database unavailable/)).toBeVisible();
  });

  it("says how many posters the last run updated", async () => {
    renderDashboard();

    expect(await screen.findByTestId("last-run-summary")).toHaveTextContent(
      "12 posters updated in the last run.",
    );
  });

  it("reads a no-op run as nothing to change, not as a broken run", async () => {
    useStatus({
      last_result: {
        updated: 0,
        skipped: 193,
        errors: 0,
        last_run: "2026-12-10T09:30:00+00:00",
      },
      progress: {},
      gui_version: "dev",
      uptime_seconds: 1,
    });
    renderDashboard();

    expect(await screen.findByTestId("last-run-summary")).toHaveTextContent(
      "The last run changed nothing — all 193 items already matched the source.",
    );
  });

  it("points at the log when every item in the last run failed", async () => {
    useStatus({
      last_result: {
        updated: 0,
        skipped: 0,
        errors: 3,
        last_run: "2026-12-10T09:30:00+00:00",
      },
      progress: {},
      gui_version: "dev",
      uptime_seconds: 1,
    });
    renderDashboard();

    expect(await screen.findByTestId("last-run-summary")).toHaveTextContent(
      "The last run failed for 3 items; see the log.",
    );
  });

  it("says no run has happened yet before the first one", async () => {
    useStatus({
      last_result: {},
      progress: {},
      gui_version: "dev",
      uptime_seconds: 1,
    });
    renderDashboard();

    expect(await screen.findByTestId("last-run-summary")).toHaveTextContent(
      "No run yet.",
    );
  });
});

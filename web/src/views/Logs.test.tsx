import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getLogs, type LogEntry, type LogsResponse } from "../api";
import { Logs } from "./Logs";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return { ...actual, getLogs: vi.fn() };
});

const BASE = Date.UTC(2026, 11, 10, 12, 0, 0);

function entry(id: number, overrides: Partial<LogEntry> = {}): LogEntry {
  return {
    id,
    ts: new Date(BASE + id * 1_000).toISOString(),
    level: "INFO",
    name: "app.main",
    message: `line ${id}`,
    ...overrides,
  };
}

function report(overrides: Partial<LogsResponse> = {}): LogsResponse {
  const entries = overrides.entries ?? [];
  return {
    entries,
    truncated: false,
    next_after: entries.at(-1)?.id ?? 0,
    oldest_id: entries.at(0)?.id ?? null,
    ...overrides,
  };
}

function lineAt(lines: HTMLElement[], index: number): HTMLElement {
  const line = lines[index];
  if (!line) throw new Error(`no log line at index ${index}`);
  return line;
}

function renderLogs() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  return render(
    <QueryClientProvider client={client}>
      <Logs />
    </QueryClientProvider>,
  );
}

/**
 * Advance the fake clock past a poll and let TanStack Query's notification
 * task run: the store update is committed on the next timer tick, not inside
 * the one that started the refetch.
 */
async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(10);
  });
}

function lastQuery(): { after?: number; level?: string } | undefined {
  return vi.mocked(getLogs).mock.calls.at(-1)?.[0];
}

/** jsdom has no layout, so the scroll metrics are supplied by the test. */
function mockScroll(
  element: HTMLElement,
  metrics: { scrollHeight: number; clientHeight: number },
): { to: (value: number) => void; top: () => number } {
  let top = 0;
  Object.defineProperty(element, "scrollHeight", {
    configurable: true,
    get: () => metrics.scrollHeight,
  });
  Object.defineProperty(element, "clientHeight", {
    configurable: true,
    get: () => metrics.clientHeight,
  });
  Object.defineProperty(element, "scrollTop", {
    configurable: true,
    get: () => top,
    set: (value: number) => {
      top = value;
    },
  });
  return {
    to: (value) => {
      top = value;
    },
    top: () => top,
  };
}

/** Same formatting rule as the view: the operator's local HH:MM:SS. */
function localTime(iso: string): string {
  const date = new Date(iso);
  const pad = (value: number) => String(value).padStart(2, "0");
  const hours = pad(date.getHours());
  const minutes = pad(date.getMinutes());
  const seconds = pad(date.getSeconds());
  return `${hours}:${minutes}:${seconds}`;
}

beforeEach(() => {
  vi.mocked(getLogs).mockResolvedValue(report());
});

afterEach(() => {
  vi.useRealTimers();
});

describe("Logs", () => {
  it("renders the local time, level and message of every entry", async () => {
    const first = entry(1, {
      level: "INFO",
      name: "app.main",
      message: "Update started",
    });
    const second = entry(2, {
      level: "ERROR",
      name: "app.fetch",
      message: "poster upload failed",
    });
    vi.mocked(getLogs).mockResolvedValue(report({ entries: [first, second] }));

    renderLogs();

    const lines = await screen.findAllByTestId("log-line");
    expect(lines).toHaveLength(2);

    const firstLine = lineAt(lines, 0);
    expect(within(firstLine).getByText(localTime(first.ts))).toBeVisible();
    expect(within(firstLine).getByText("app.main")).toBeVisible();
    expect(within(firstLine).getByText("Update started")).toBeVisible();
    expect(within(firstLine).getByText("INFO")).toBeVisible();

    const secondLine = lineAt(lines, 1);
    expect(within(secondLine).getByText(localTime(second.ts))).toBeVisible();
    expect(within(secondLine).getByText("ERROR")).toBeVisible();
    expect(within(secondLine).getByText("poster upload failed")).toBeVisible();

    expect(screen.getByText("2 lines")).toBeVisible();
  });

  it("sends the selected level to the server and shows only its lines", async () => {
    vi.mocked(getLogs).mockImplementation(async (query = {}) =>
      query.level === "WARNING"
        ? report({
          entries: [entry(3, { level: "WARNING", message: "slow fetch" })],
        })
        : report({ entries: [entry(1, { message: "Update started" })] })
    );
    const user = userEvent.setup();

    renderLogs();
    expect(await screen.findByText("Update started")).toBeVisible();

    await user.selectOptions(screen.getByLabelText("Level"), "WARNING");

    expect(await screen.findByText("slow fetch")).toBeVisible();
    await waitFor(() => expect(lastQuery()?.level).toBe("WARNING"));
    expect(lastQuery()?.after).toBeUndefined();
    expect(screen.queryByText("Update started")).not.toBeInTheDocument();
    expect(within(screen.getByRole("log")).getByText("WARNING")).toBeVisible();
  });

  it("appends the next poll after next_after without duplicating the boundary", async () => {
    vi.useFakeTimers();
    vi.mocked(getLogs)
      .mockResolvedValueOnce(
        report({ entries: [entry(1), entry(2), entry(3)] }),
      )
      .mockResolvedValue(report({ entries: [entry(3), entry(4)] }));

    renderLogs();
    await advance(0);
    expect(screen.getAllByTestId("log-line")).toHaveLength(3);

    await advance(2_000);

    expect(lastQuery()?.after).toBe(3);
    const lines = screen.getAllByTestId("log-line");
    expect(lines).toHaveLength(4);
    expect(screen.getAllByText("line 3")).toHaveLength(1);
    expect(within(lineAt(lines, 3)).getByText("line 4")).toBeVisible();
  });

  it("replaces the tail when truncated, resets the cursor to oldest_id and says so", async () => {
    vi.useFakeTimers();
    vi.mocked(getLogs)
      .mockResolvedValueOnce(report({ entries: [entry(1), entry(2)] }))
      .mockResolvedValue(report({
        entries: [entry(500, { message: "after the gap" })],
        truncated: true,
        next_after: 500,
        oldest_id: 500,
      }));

    renderLogs();
    await advance(0);
    expect(screen.getByText("line 1")).toBeVisible();

    await advance(2_000);

    expect(lastQuery()?.after).toBe(2);
    expect(screen.queryByText("line 1")).not.toBeInTheDocument();
    expect(screen.getByText("after the gap")).toBeVisible();
    expect(screen.getByText(/older lines were dropped/i)).toBeVisible();

    await advance(2_000);
    expect(lastQuery()?.after).toBe(500);
  });

  it("stops autoscrolling on scroll up, counts new lines and jumps to the latest", async () => {
    vi.useFakeTimers();
    let calls = 0;
    vi.mocked(getLogs).mockImplementation(async () => {
      calls += 1;
      return calls === 1
        ? report({ entries: [entry(1)] })
        : report({ entries: [entry(2), entry(3)] });
    });

    renderLogs();
    await advance(0);

    const pane = screen.getByRole("log");
    const scroll = mockScroll(pane, { scrollHeight: 1_000, clientHeight: 400 });
    const toggle = screen.getByRole("button", { name: "Autoscroll" });
    expect(toggle).toHaveAttribute("aria-pressed", "true");

    scroll.to(0);
    fireEvent.scroll(pane);
    expect(toggle).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByText("Autoscroll paused")).toBeVisible();

    await advance(2_000);

    const jump = screen.getByRole("button", {
      name: /2 new lines — jump to latest/,
    });
    fireEvent.click(jump);

    expect(toggle).toHaveAttribute("aria-pressed", "true");
    expect(screen.queryByRole("button", { name: /jump to latest/ }))
      .not.toBeInTheDocument();
    expect(scroll.top()).toBe(1_000);
  });

  it("caps the client buffer at 2000 lines and drops the oldest", async () => {
    const many = Array.from(
      { length: 2_100 },
      (_, index) => entry(index + 1, { message: `msg ${index + 1}` }),
    );
    vi.mocked(getLogs).mockResolvedValue(report({ entries: many }));

    renderLogs();
    await screen.findByText("msg 2100");

    const lines = screen.getAllByTestId("log-line");
    expect(lines).toHaveLength(2_000);
    expect(within(lineAt(lines, 0)).getByText("msg 101")).toBeVisible();
    expect(within(lineAt(lines, 1_999)).getByText("msg 2100")).toBeVisible();
    expect(screen.queryByText("msg 100")).not.toBeInTheDocument();
  });

  it("shows the empty state instead of a blank pane", async () => {
    renderLogs();

    expect(await screen.findByText("No log lines yet.")).toBeVisible();
    expect(screen.queryByTestId("log-line")).not.toBeInTheDocument();
  });

  it("starts the tail over after the server went away, so a restart cannot freeze it", async () => {
    vi.useFakeTimers();
    let calls = 0;
    vi.mocked(getLogs).mockImplementation(async () => {
      calls += 1;
      if (calls === 1) return report({ entries: [entry(7), entry(8)] });
      if (calls === 2) throw new Error("connection refused");
      return report({ entries: [entry(1, { message: "post-restart" })] });
    });

    renderLogs();
    await advance(0);
    expect(screen.getByText("line 7")).toBeVisible();

    await advance(2_000);
    expect(screen.getByRole("alert")).toHaveTextContent(/connection refused/);

    await advance(2_000);
    expect(lastQuery()?.after).toBeUndefined();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByText("line 7")).not.toBeInTheDocument();
    expect(screen.getByText("post-restart")).toBeVisible();
  });
});

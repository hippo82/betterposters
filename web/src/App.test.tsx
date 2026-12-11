import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";

const STATUS_PAYLOAD = {
  last_result: {},
  progress: { running: false },
  gui_version: "dev",
  uptime_seconds: 1,
};

function renderApp() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <App />
    </QueryClientProvider>,
  );
}

const ITEMS_PAYLOAD = { items: [], total: 0, offset: 0, limit: 50 };

const INFO_PAYLOAD = {
  api_enabled: true,
  public_api_url: "http://127.0.0.1:9123",
  gui_url: "http://127.0.0.1:8081",
  gui_version: "dev",
  uptime_seconds: 1,
  curl_examples: {
    status: 'curl -s -H "X-API-Token: <token>" http://127.0.0.1:9123/status',
    metrics: 'curl -s -H "X-API-Token: <token>" http://127.0.0.1:9123/metrics',
    refresh:
      'curl -s -X POST -H "X-API-Token: <token>" http://127.0.0.1:9123/refresh',
  },
  endpoints: [
    {
      method: "GET",
      path: "/health",
      summary: "Docker healthcheck; loopback only",
      auth: "none (loopback only)",
      rate_limited: false,
      example: "curl -s http://127.0.0.1:<API_PORT>/health",
    },
    {
      method: "GET",
      path: "/status",
      summary: "Last run summary; 30 requests/min per client",
      auth: "token",
      rate_limited: true,
      example: 'curl -s -H "X-API-Token: <token>" http://127.0.0.1:9123/status',
    },
    {
      method: "GET",
      path: "/metrics",
      summary: "Prometheus text exposition; 30 requests/min per client",
      auth: "token",
      rate_limited: true,
      example:
        'curl -s -H "X-API-Token: <token>" http://127.0.0.1:9123/metrics',
    },
    {
      method: "POST",
      path: "/refresh",
      summary: "Trigger an ETag-based update; 5 requests/min per client",
      auth: "token",
      rate_limited: true,
      example:
        'curl -s -X POST -H "X-API-Token: <token>" http://127.0.0.1:9123/refresh',
    },
  ],
};

const SETTINGS_PAYLOAD = {
  jellyfin_url: "",
  jellyfin_api_key_set: false,
  poster_lang: "en",
  poster_trend_tags: true,
  poster_quality_tags: false,
  poster_show_genre: true,
  poster_show_rating: true,
  poster_age_rating: false,
  poster_rating_source: "avg",
  update_seasons: true,
  check_workers: 10,
  run_interval_minutes: 60,
  api_rate_limit: 5,
  api_global_refresh_limit: 20,
  api_status_rate_limit: 30,
  auth_fail_limit: 5,
  auth_lockout_minutes: 10,
  revision: 0,
};

function stubFetch(statusPayload: unknown = STATUS_PAYLOAD) {
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async (input: RequestInfo | URL) =>
        new Response(
          JSON.stringify(
            String(input).startsWith("/api/items")
              ? ITEMS_PAYLOAD
              : String(input).startsWith("/api/settings")
              ? SETTINGS_PAYLOAD
              : String(input).startsWith("/api/tokens")
              ? []
              : String(input).startsWith("/api/backups")
              ? []
              : String(input).startsWith("/api/info")
              ? INFO_PAYLOAD
              : statusPayload,
          ),
          {
            status: 200,
            headers: { "Content-Type": "application/json" },
          },
        ),
    ),
  );
}

beforeEach(() => {
  stubFetch();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("App", () => {
  it("renders the seven view tabs with Dashboard selected", () => {
    renderApp();

    const tabs = screen.getAllByRole("tab");
    expect(tabs.map((tab) => tab.textContent)).toEqual([
      "Dashboard",
      "Library",
      "Logs",
      "Backups",
      "API keys",
      "API",
      "Settings",
    ]);
    expect(screen.getByRole("tab", { name: "Dashboard" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByRole("heading", { name: "Dashboard" })).toBeVisible();
  });

  it("opens the settings form as the last tab", async () => {
    const user = userEvent.setup();
    renderApp();

    await user.click(screen.getByRole("tab", { name: "Settings" }));

    expect(screen.getByRole("heading", { name: "Settings" })).toBeVisible();
    expect(screen.getByRole("tabpanel")).toHaveAccessibleName("Settings");
  });

  it("switches to the Library view on click", async () => {
    const user = userEvent.setup();
    renderApp();

    await user.click(screen.getByRole("tab", { name: "Library" }));

    expect(screen.getByRole("heading", { name: "Library" })).toBeVisible();
    expect(screen.getByRole("tab", { name: "Library" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByRole("tab", { name: "Dashboard" })).toHaveAttribute(
      "aria-selected",
      "false",
    );
    expect(screen.getByRole("tabpanel")).toHaveAccessibleName("Library");
  });

  it("wires the system tabs to their views", async () => {
    const user = userEvent.setup();
    renderApp();

    await user.click(screen.getByRole("tab", { name: "API keys" }));
    expect(screen.getByRole("heading", { name: "API keys" })).toBeVisible();

    await user.click(screen.getByRole("tab", { name: "Backups" }));
    expect(screen.getByRole("heading", { name: "Backups" })).toBeVisible();

    await user.click(screen.getByRole("tab", { name: "API" }));
    expect(screen.getByRole("heading", { name: "API" })).toBeVisible();
  });

  it("moves the selection with the arrow keys", async () => {
    const user = userEvent.setup();
    renderApp();

    screen.getByRole("tab", { name: "Dashboard" }).focus();
    await user.keyboard("{ArrowDown}");

    expect(screen.getByRole("tab", { name: "Library" })).toHaveFocus();
    expect(screen.getByRole("heading", { name: "Library" })).toBeVisible();
  });

  it("reports the connection state from /api/status", async () => {
    renderApp();

    expect(await screen.findByText("Connected")).toBeVisible();
    expect(screen.getByRole("status")).toHaveTextContent("Connected");
  });

  it("opens Settings from the run that could not start", async () => {
    const user = userEvent.setup();
    stubFetch({
      ...STATUS_PAYLOAD,
      last_result: {
        updated: 0,
        skipped: 0,
        errors: 0,
        error_reason: "Jellyfin is not configured",
        last_run: "2026-12-10T09:30:00+00:00",
      },
    });
    renderApp();

    await user.click(
      await screen.findByRole("button", { name: "Open Settings" }),
    );

    expect(screen.getByRole("tab", { name: "Settings" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByRole("heading", { name: "Settings" })).toBeVisible();
    expect(screen.getByRole("tabpanel")).toHaveAccessibleName("Settings");
  });
});

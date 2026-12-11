import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  type ApiEndpoint,
  ApiError,
  type ApiInfo as Info,
  getInfo,
} from "../api";
import { ApiInfo } from "./ApiInfo";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return { ...actual, getInfo: vi.fn() };
});

const ENDPOINTS: ApiEndpoint[] = [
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
    summary:
      "Last run summary, per type, with progress; 30 requests/min per client",
    auth: "token",
    rate_limited: true,
    example:
      'curl -s -H "X-API-Token: <token>" https://posters.example/api/status',
  },
  {
    method: "GET",
    path: "/metrics",
    summary: "Prometheus text exposition; 30 requests/min per client",
    auth: "token",
    rate_limited: true,
    example:
      'curl -s -H "X-API-Token: <token>" https://posters.example/api/metrics',
  },
  {
    method: "POST",
    path: "/refresh",
    summary:
      "Trigger an ETag-based update; 5 requests/min per client, 20 requests/min in total",
    auth: "token",
    rate_limited: true,
    example:
      'curl -s -X POST -H "X-API-Token: <token>" https://posters.example/api/refresh',
  },
];

const INFO: Info = {
  api_enabled: true,
  public_api_url: "https://posters.example/api",
  gui_url: "https://posters.example",
  gui_version: "2026-12-10",
  uptime_seconds: 3_725,
  curl_examples: {
    status:
      'curl -s -H "X-API-Token: <token>" https://posters.example/api/status',
    metrics:
      'curl -s -H "X-API-Token: <token>" https://posters.example/api/metrics',
    refresh:
      'curl -s -X POST -H "X-API-Token: <token>" https://posters.example/api/refresh',
  },
  endpoints: ENDPOINTS,
};

function renderInfo() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ApiInfo />
    </QueryClientProvider>,
  );
}

async function findTable(): Promise<HTMLElement> {
  return screen.findByRole("table", { name: "Public API endpoints" });
}

beforeEach(() => {
  vi.mocked(getInfo).mockResolvedValue(INFO);
});

describe("ApiInfo", () => {
  it("shows the addresses, the version and every endpoint in order", async () => {
    renderInfo();

    expect(await screen.findByText("https://posters.example/api"))
      .toBeVisible();
    expect(screen.getByText("https://posters.example")).toBeVisible();
    expect(screen.getByText("2026-12-10")).toBeVisible();
    expect(screen.getByText("1h 2m")).toBeVisible();

    const table = await findTable();
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows).toHaveLength(4);
    ENDPOINTS.forEach((endpoint, index) => {
      const row = rows[index];
      expect(row).toBeDefined();
      const cells = within(row as HTMLElement);
      expect(cells.getByText(endpoint.method)).toBeVisible();
      expect(cells.getByText(endpoint.path)).toBeVisible();
      expect(cells.getByText(endpoint.summary)).toBeVisible();
    });

    expect(screen.getByText(/create one in the/i)).toBeVisible();
    expect(screen.getByText("<token>")).toBeVisible();
    expect(screen.queryByText(/API is disabled/i)).not.toBeInTheDocument();
    // The table's Copy button replaces the old standalone curl blocks.
    expect(screen.queryByText(/^curl -s/)).not.toBeInTheDocument();
  });

  it("shows the short auth chip for each route", async () => {
    renderInfo();
    const table = await findTable();
    const rows = within(table).getAllByRole("row").slice(1);

    expect(within(rows[0] as HTMLElement).getByText("loopback only"))
      .toBeVisible();
    expect(within(rows[1] as HTMLElement).getByText("token")).toBeVisible();
  });

  it("copies the example that belongs to the /refresh row", async () => {
    const user = userEvent.setup();
    renderInfo();
    const table = await findTable();
    const pathCell = within(table).getByText("/refresh");
    const row = pathCell.closest("tr");
    expect(row).not.toBeNull();

    await user.click(
      within(row as HTMLElement).getByRole("button", {
        name: "Copy POST /refresh example",
      }),
    );

    await expect(navigator.clipboard.readText()).resolves.toBe(
      ENDPOINTS.at(3)?.example,
    );
    expect(await screen.findByText("Copied to clipboard")).toBeVisible();
  });

  it("reports a failed copy instead of pretending it worked", async () => {
    const user = userEvent.setup();
    renderInfo();
    const table = await findTable();
    vi.spyOn(navigator.clipboard, "writeText").mockRejectedValue(
      new Error("denied"),
    );

    await user.click(
      within(within(table).getByText("/status").closest("tr") as HTMLElement)
        .getByRole("button", { name: "Copy GET /status example" }),
    );

    expect(await screen.findByText("Could not copy")).toBeVisible();
    expect(await screen.findByText("Copy failed")).toBeVisible();
  });

  it("says the API is off instead of printing addresses it does not serve", async () => {
    vi.mocked(getInfo).mockResolvedValue({
      ...INFO,
      api_enabled: false,
      public_api_url: "https://posters.example",
    });
    renderInfo();

    expect(
      await screen.findByText(
        "The API is disabled — set API_PORT and restart.",
      ),
    ).toBeVisible();
    // No address, no endpoints, no copy buttons: nothing here would work.
    expect(screen.queryByRole("heading", { name: "Addresses" }))
      .not.toBeInTheDocument();
    expect(screen.queryByText("https://posters.example/api"))
      .not.toBeInTheDocument();
    expect(screen.queryByText("2026-12-10")).not.toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Copy / }))
      .not.toBeInTheDocument();
  });

  it("keeps one copy of every path, so the narrow card layout loses nothing", async () => {
    renderInfo();
    await findTable();

    // Both layouts are the same DOM: on a phone the rows turn into cards via
    // CSS, so every path stays reachable without a second rendering.
    for (const endpoint of ENDPOINTS) {
      expect(screen.getAllByText(endpoint.path)).toHaveLength(1);
    }
  });

  it("explains a failed read instead of showing blank fields", async () => {
    vi.mocked(getInfo).mockRejectedValue(new ApiError(503, "unavailable"));
    renderInfo();

    const banner = await screen.findByRole("alert");
    expect(banner).toHaveTextContent("Could not load the API details.");
  });
});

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

function stubFetch() {
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async (input: RequestInfo | URL) =>
        new Response(
          JSON.stringify(
            String(input).startsWith("/api/items")
              ? ITEMS_PAYLOAD
              : STATUS_PAYLOAD,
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
  it("renders the three view tabs with Dashboard selected", () => {
    renderApp();

    const tabs = screen.getAllByRole("tab");
    expect(tabs.map((tab) => tab.textContent)).toEqual([
      "Dashboard",
      "Library",
      "Logs",
    ]);
    expect(screen.getByRole("tab", { name: "Dashboard" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByRole("heading", { name: "Dashboard" })).toBeVisible();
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
});

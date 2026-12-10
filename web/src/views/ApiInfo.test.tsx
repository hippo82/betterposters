import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, type ApiInfo as Info, getInfo } from "../api";
import { ApiInfo } from "./ApiInfo";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return { ...actual, getInfo: vi.fn() };
});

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

beforeEach(() => {
  vi.mocked(getInfo).mockResolvedValue(INFO);
});

describe("ApiInfo", () => {
  it("shows the two URLs, the version, the uptime and the three examples", async () => {
    renderInfo();

    expect(await screen.findByText("https://posters.example/api"))
      .toBeVisible();
    expect(screen.getByText("https://posters.example")).toBeVisible();
    expect(screen.getByText("2026-12-10")).toBeVisible();
    expect(screen.getByText("1h 2m")).toBeVisible();

    for (const command of Object.values(INFO.curl_examples)) {
      expect(screen.getByText(command)).toBeVisible();
    }
    expect(screen.getByText(/create one in the/i)).toBeVisible();
    expect(screen.getByText("<token>")).toBeVisible();
    expect(screen.queryByText(/API is disabled/i)).not.toBeInTheDocument();
  });

  it("copies the exact command that belongs to the clicked button", async () => {
    const user = userEvent.setup();
    renderInfo();

    await user.click(
      await screen.findByRole("button", { name: "Copy refresh example" }),
    );

    // userEvent installs its own clipboard stub on `navigator`; reading it
    // back proves the component wrote the command the button belongs to.
    await expect(navigator.clipboard.readText()).resolves.toBe(
      INFO.curl_examples.refresh,
    );
    expect(await screen.findByText("Copied to clipboard")).toBeVisible();
  });

  it("reports a failed copy instead of pretending it worked", async () => {
    const user = userEvent.setup();
    renderInfo();
    vi.spyOn(navigator.clipboard, "writeText").mockRejectedValue(
      new Error("denied"),
    );

    await user.click(
      await screen.findByRole("button", { name: "Copy status example" }),
    );

    expect(await screen.findByText("Could not copy")).toBeVisible();
    expect(await screen.findByText("Copy failed")).toBeVisible();
  });

  it("says the API is off instead of printing an address it does not serve", async () => {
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
    // No address, no examples, no copy buttons: nothing here would work.
    expect(screen.queryByText("https://posters.example/api"))
      .not.toBeInTheDocument();
    expect(screen.queryByText(/curl -s/)).not.toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "curl examples" }))
      .not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /copy .* example/i }))
      .not.toBeInTheDocument();
    // The console's own address is still true and still shown.
    expect(screen.getByText("https://posters.example")).toBeVisible();
    expect(screen.getByText("2026-12-10")).toBeVisible();
  });

  it("explains a failed read instead of showing blank fields", async () => {
    vi.mocked(getInfo).mockRejectedValue(new ApiError(503, "unavailable"));
    renderInfo();

    const banner = await screen.findByRole("alert");
    expect(banner).toHaveTextContent("Could not load the API details.");
  });
});

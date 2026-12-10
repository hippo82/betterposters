import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, type BackupEntry, createBackup, getBackups } from "../api";
import { Backups } from "./Backups";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return { ...actual, getBackups: vi.fn(), createBackup: vi.fn() };
});

const OLD: BackupEntry = {
  name: "betterposters-20261201-000000.db",
  size: 2_621_440,
  created_at: "2026-12-01T00:00:00+00:00",
};

const OLDER: BackupEntry = {
  name: "betterposters-20261101-000000.db",
  size: 4_096,
  created_at: "2026-11-01T00:00:00+00:00",
};

const FRESH: BackupEntry = {
  name: "betterposters-20261210-120000.db",
  size: 4_096,
  created_at: "2026-12-10T12:00:00+00:00",
};

function renderBackups() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  return render(
    <QueryClientProvider client={client}>
      <Backups />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.mocked(getBackups).mockResolvedValue([OLD, OLDER]);
});

describe("Backups", () => {
  it("lists sizes in human units, dates and a download link per snapshot", async () => {
    renderBackups();

    const first = await screen.findByRole("row", { name: /20261201-000000/ });
    expect(within(first).getByText("2.5 MiB")).toBeVisible();
    expect(within(first).getByTitle(OLD.created_at)).toHaveTextContent(/2026/);

    const second = screen.getByRole("row", { name: /20261101-000000/ });
    expect(within(second).getByText("4.0 KiB")).toBeVisible();

    const link = within(first).getByRole("link", {
      name: "Download betterposters-20261201-000000.db",
    });
    expect(link).toHaveAttribute(
      "href",
      "/api/backups/betterposters-20261201-000000.db",
    );
    expect(link).toHaveAttribute("download");
  });

  it("prepends a new snapshot without refetching the whole list", async () => {
    vi.mocked(createBackup).mockResolvedValue(FRESH);
    const user = userEvent.setup();
    renderBackups();

    await screen.findByRole("row", { name: /20261201-000000/ });
    await user.click(screen.getByRole("button", { name: "Create backup" }));

    await waitFor(() => expect(createBackup).toHaveBeenCalledTimes(1));
    const rows = screen.getAllByRole("row");
    expect(within(rows[1]!).getByText(FRESH.name)).toBeVisible();
    expect(within(rows[2]!).getByText(OLD.name)).toBeVisible();
    expect(getBackups).toHaveBeenCalledTimes(1);
  });

  it.each([
    [507, /not enough disk space/i],
    [409, /already exists/i],
    [503, /database is unavailable/i],
  ])("explains a %i inline and stays usable", async (status, message) => {
    vi.mocked(createBackup).mockRejectedValue(
      new ApiError(status, "backup failed"),
    );
    const user = userEvent.setup();
    renderBackups();

    const row = await screen.findByRole("row", { name: /20261201-000000/ });
    await user.click(screen.getByRole("button", { name: "Create backup" }));

    expect(await screen.findByText(message)).toBeVisible();
    expect(screen.getByRole("button", { name: "Create backup" })).toBeEnabled();
    expect(row).toBeVisible();
  });

  it("renders an empty state instead of a bare table", async () => {
    vi.mocked(getBackups).mockResolvedValue([]);
    renderBackups();

    expect(await screen.findByText("No backups yet.")).toBeVisible();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });

  it("explains a failed list instead of showing an empty one", async () => {
    vi.mocked(getBackups).mockRejectedValue(
      new ApiError(503, "backup directory unavailable"),
    );
    renderBackups();

    const banner = await screen.findByRole("alert");
    expect(banner).toHaveTextContent("Could not load the backups.");
  });
});

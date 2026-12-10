import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  type BackupEntry,
  createBackup,
  getBackupFile,
  getBackups,
} from "../api";
import { Backups } from "./Backups";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getBackups: vi.fn(),
    createBackup: vi.fn(),
    getBackupFile: vi.fn(),
  };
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
  it("lists sizes in human units, dates and a download button per snapshot", async () => {
    renderBackups();

    const first = await screen.findByRole("row", { name: /20261201-000000/ });
    expect(within(first).getByText("2.5 MiB")).toBeVisible();
    expect(within(first).getByTitle(OLD.created_at)).toHaveTextContent(/2026/);
    expect(
      within(first).getByRole("button", { name: `Download ${OLD.name}` }),
    ).toBeVisible();
    expect(within(first).queryByRole("link")).not.toBeInTheDocument();

    const second = screen.getByRole("row", { name: /20261101-000000/ });
    expect(within(second).getByText("4.0 KiB")).toBeVisible();
    expect(
      screen.getByText(/newest five are kept; older snapshots are deleted/i),
    ).toBeVisible();
  });

  it("refetches after a 201 so a pruned row cannot linger", async () => {
    vi.mocked(createBackup).mockResolvedValue(FRESH);
    let calls = 0;
    vi.mocked(getBackups).mockImplementation(async () => {
      calls += 1;
      // At the retention limit the create also deletes the oldest snapshot.
      return calls === 1 ? [OLD, OLDER] : [FRESH, OLD];
    });
    const user = userEvent.setup();
    renderBackups();

    await screen.findByRole("row", { name: /20261201-000000/ });
    await user.click(screen.getByRole("button", { name: "Create backup" }));

    await screen.findByRole("row", { name: new RegExp(FRESH.name) });
    expect(getBackups).toHaveBeenCalledTimes(2);
    const rows = screen.getAllByRole("row");
    expect(within(rows[1]!).getByText(FRESH.name)).toBeVisible();
    expect(screen.getByRole("row", { name: /20261201-000000/ })).toBeVisible();
    expect(screen.queryByRole("row", { name: /20261101-000000/ }))
      .not.toBeInTheDocument();
  });

  it("fetches the snapshot as a blob instead of following a bare link", async () => {
    const blob = new Blob(["db"], { type: "application/octet-stream" });
    vi.mocked(getBackupFile).mockResolvedValue(blob);
    const createObjectURL = vi.fn(() => "blob:test");
    const revokeObjectURL = vi.fn();
    Object.defineProperty(URL, "createObjectURL", {
      configurable: true,
      value: createObjectURL,
    });
    Object.defineProperty(URL, "revokeObjectURL", {
      configurable: true,
      value: revokeObjectURL,
    });
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});
    const user = userEvent.setup();
    renderBackups();

    const row = await screen.findByRole("row", { name: /20261201-000000/ });
    await user.click(
      within(row).getByRole("button", { name: `Download ${OLD.name}` }),
    );

    expect(getBackupFile).toHaveBeenCalledWith(OLD.name);
    await waitFor(() => expect(createObjectURL).toHaveBeenCalledWith(blob));
    expect(click).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("drops a snapshot the server already pruned and says so", async () => {
    let calls = 0;
    vi.mocked(getBackups).mockImplementation(async () => {
      calls += 1;
      return calls === 1 ? [OLD, OLDER] : [OLD];
    });
    vi.mocked(getBackupFile).mockRejectedValue(
      new ApiError(404, "backup not found"),
    );
    const user = userEvent.setup();
    renderBackups();

    const row = await screen.findByRole("row", { name: /20261101-000000/ });
    await user.click(
      within(row).getByRole("button", { name: `Download ${OLDER.name}` }),
    );

    expect(
      await screen.findByText(/no longer on the server/i),
    ).toBeVisible();
    await waitFor(() =>
      expect(
        screen.queryByRole("row", { name: /20261101-000000/ }),
      ).not.toBeInTheDocument()
    );
    expect(getBackups).toHaveBeenCalledTimes(2);
  });

  it("names the snapshot when the download fails for another reason", async () => {
    vi.mocked(getBackupFile).mockRejectedValue(
      new ApiError(503, "database unavailable"),
    );
    const user = userEvent.setup();
    renderBackups();

    const row = await screen.findByRole("row", { name: /20261201-000000/ });
    await user.click(
      within(row).getByRole("button", { name: `Download ${OLD.name}` }),
    );

    const banner = await screen.findByRole("alert");
    expect(banner).toHaveTextContent(`Could not download ${OLD.name}.`);
    expect(banner).toHaveTextContent(/database is unavailable/i);
    expect(screen.getByRole("row", { name: /20261201-000000/ })).toBeVisible();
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
    // Retention holds for an empty directory too: it is what the next create
    // will do, not a description of the current list.
    expect(
      within(await screen.findByRole("status"))
        .getByText(/newest five are kept/i),
    ).toBeVisible();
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

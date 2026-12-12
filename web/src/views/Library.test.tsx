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
import {
  ApiError,
  getItems,
  type ItemsResponse,
  MISSING_SOURCE_ERROR,
  type PosterItem,
  retryItem,
} from "../api";
import { Library } from "./Library";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return { ...actual, getItems: vi.fn(), retryItem: vi.fn() };
});

const NOW = Date.now();

const ITEMS: PosterItem[] = [
  {
    item_id: "abc123",
    imdb_id: "tt0068646",
    image_tag: "tag-a",
    source_etag: '"e1"',
    updated_at: new Date(NOW - 3.5 * 3_600_000).toISOString(),
    name: "Alien",
    type: "Movie",
    last_error: null,
    error_at: null,
  },
  {
    item_id: "def456",
    imdb_id: "tt0096697",
    image_tag: null,
    source_etag: null,
    updated_at: null,
    name: "The Simpsons",
    type: "Series",
    last_error: "btttr.cc source returned 500",
    error_at: "2026-12-10T08:00:00+00:00",
  },
  {
    item_id: "ghi789",
    imdb_id: null,
    image_tag: null,
    source_etag: null,
    updated_at: null,
    name: "Severance",
    type: "Series",
    last_error: null,
    error_at: null,
  },
];

function page(overrides: Partial<ItemsResponse> = {}): ItemsResponse {
  return {
    items: ITEMS,
    total: ITEMS.length,
    offset: 0,
    limit: 50,
    ...overrides,
  };
}

/** A row the server marks as having no poster at its source. */
const DUNE: PosterItem = {
  item_id: "dune",
  imdb_id: "tt1160419",
  image_tag: null,
  source_etag: null,
  updated_at: null,
  name: "Dune",
  type: "Movie",
  last_error: MISSING_SOURCE_ERROR,
  error_at: "2026-12-10T08:00:00+00:00",
};

/** The full retry window (Library.tsx RETRY_MAX_MS), kept local so the test
 * fails loudly if that deadline moves. */
const RETRY_WINDOW_MS = 30_000;

function renderLibrary() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  return render(
    <QueryClientProvider client={client}>
      <Library />
    </QueryClientProvider>,
  );
}

function lastQuery(): unknown {
  return vi.mocked(getItems).mock.calls.at(-1)?.[0];
}

beforeEach(() => {
  vi.mocked(getItems).mockResolvedValue(page());
  vi.mocked(retryItem).mockResolvedValue({ status: "retry started" });
});

afterEach(() => {
  vi.useRealTimers();
});

describe("Library", () => {
  it("renders a row per item with its type, IMDb id and state pill", async () => {
    renderLibrary();

    const alien = await screen.findByRole("row", { name: /Alien/ });
    expect(within(alien).getByText("abc123")).toBeVisible();
    expect(within(alien).getByText("Movie")).toBeVisible();
    expect(within(alien).getByText("tt0068646")).toBeVisible();
    expect(within(alien).getByText("OK")).toBeVisible();

    const simpsons = screen.getByRole("row", { name: /The Simpsons/ });
    expect(within(simpsons).getByText("Series")).toBeVisible();
    expect(within(simpsons).getByText("Error")).toBeVisible();

    const severance = screen.getByRole("row", { name: /Severance/ });
    expect(within(severance).getByText("no IMDb id")).toBeVisible();
    expect(within(severance).getAllByText("—").length).toBeGreaterThan(0);
  });

  it("shows a missing source poster as a neutral label, not an error", async () => {
    // Pinned to the server's value (app/main.py MISSING_SOURCE); the mock below
    // uses the constant, so this is the only check on the wire string.
    expect(MISSING_SOURCE_ERROR).toBe("no poster at source");
    vi.mocked(getItems).mockResolvedValue(
      page({
        items: [
          {
            item_id: "missing-src",
            imdb_id: "tt1160419",
            image_tag: null,
            source_etag: null,
            updated_at: null,
            name: "Dune",
            type: "Movie",
            last_error: MISSING_SOURCE_ERROR,
            error_at: "2026-12-10T08:00:00+00:00",
          },
          {
            item_id: "upload-failed",
            imdb_id: "tt0068646",
            image_tag: null,
            source_etag: null,
            updated_at: null,
            name: "Alien",
            type: "Movie",
            last_error: "upload failed",
            error_at: "2026-12-10T08:00:00+00:00",
          },
        ],
        total: 2,
      }),
    );
    renderLibrary();

    const missing = await screen.findByRole("row", { name: /Dune/ });
    const neutral = within(missing).getByText("No poster at source");
    expect(neutral).toBeVisible();
    expect(neutral.parentElement).toHaveClass("text-muted");
    expect(within(missing).queryByText("Error")).not.toBeInTheDocument();
    // No disclosure: the label is the whole message.
    expect(within(missing).queryByRole("button", { name: /poster at source/i }))
      .not.toBeInTheDocument();
    expect(within(missing).queryByRole("button", { name: /error/i }))
      .not.toBeInTheDocument();

    const failed = screen.getByRole("row", { name: /Alien/ });
    expect(within(failed).getByText("Error")).toBeVisible();
    expect(within(failed).getByRole("button", { name: /upload failed/i }))
      .toBeVisible();
  });

  it("gives a row without an IMDb id its own state and a disabled Retry", async () => {
    const user = userEvent.setup();
    renderLibrary();

    const severance = await screen.findByRole("row", { name: /Severance/ });
    const pill = within(severance).getByText("no IMDb id");
    expect(pill).toBeVisible();
    // Muted, and no error disclosure: there is no message to reveal.
    expect(pill.parentElement).toHaveClass("text-muted");
    expect(within(severance).queryByRole("button", { name: /no imdb/i }))
      .not.toBeInTheDocument();

    const retry = within(severance).getByRole("button", {
      name: /retry severance/i,
    });
    expect(retry).toBeDisabled();
    expect(retry).toHaveAttribute(
      "title",
      "No IMDb id: there is no source to fetch a poster from, so a retry cannot succeed.",
    );

    await user.click(retry);
    expect(retryItem).not.toHaveBeenCalled();
  });

  it("shows the proxied Jellyfin cover and blanks it when it fails", async () => {
    renderLibrary();

    const alien = await screen.findByRole("row", { name: /Alien/ });
    const cover = within(alien).getByTestId("cover-image");
    expect(cover).toHaveAttribute("src", "/api/preview/jellyfin/abc123");
    expect(cover).toHaveAttribute("loading", "lazy");

    fireEvent.error(cover);

    expect(within(alien).getByTestId("cover-fallback")).toBeInTheDocument();
    expect(within(alien).queryByTestId("cover-image")).not.toBeInTheDocument();
  });

  it("calls the API with q only after the search debounce", async () => {
    // userEvent's own timers deadlock with Vitest's fake clock in this stack
    // (verified on a bare input), so the keystroke is dispatched directly.
    vi.useFakeTimers();
    renderLibrary();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(getItems).toHaveBeenCalledTimes(1);
    expect(lastQuery()).toMatchObject({ q: undefined, offset: 0 });

    fireEvent.change(screen.getByLabelText("Search"), {
      target: { value: "alien" },
    });
    expect(getItems).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(299);
    });
    expect(getItems).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(lastQuery()).toMatchObject({ q: "alien", offset: 0, limit: 50 });
  });

  it("asks for the next page's offset when paging", async () => {
    vi.mocked(getItems).mockResolvedValue(page({ total: 120 }));
    const user = userEvent.setup();
    renderLibrary();

    await screen.findByRole("row", { name: /Alien/ });
    expect(screen.getByText(/Page 1 of 3/)).toBeVisible();

    await user.click(screen.getByRole("button", { name: "Next" }));

    await waitFor(() =>
      expect(lastQuery()).toMatchObject({ offset: 50, limit: 50 })
    );
    expect(await screen.findByText(/Page 2 of 3/)).toBeVisible();
  });

  it("sends the state filter, resetting to the first page", async () => {
    vi.mocked(getItems).mockResolvedValue(page({ total: 120 }));
    const user = userEvent.setup();
    renderLibrary();

    await screen.findByRole("row", { name: /Alien/ });
    expect(screen.getByRole("option", { name: "No error" }))
      .toBeInTheDocument();
    expect(screen.getByRole("option", { name: "Error or missing poster" }))
      .toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Next" }));
    await waitFor(() => expect(lastQuery()).toMatchObject({ offset: 50 }));

    await user.selectOptions(screen.getByLabelText("State"), "error");

    await waitFor(() =>
      expect(lastQuery()).toMatchObject({ state: "error", offset: 0 })
    );
  });

  it("sends the type filter, resetting to the first page", async () => {
    const user = userEvent.setup();
    renderLibrary();

    await screen.findByRole("row", { name: /Alien/ });
    await user.selectOptions(screen.getByLabelText("Type"), "Series");

    await waitFor(() =>
      expect(lastQuery()).toMatchObject({ type: "Series", offset: 0 })
    );
  });

  it("exposes a row's error message to the accessibility tree", async () => {
    const user = userEvent.setup();
    renderLibrary();

    const pill = await screen.findByRole("button", {
      name: /source returned 500/i,
    });
    expect(pill).toHaveAttribute("aria-expanded", "false");

    await user.click(pill);

    expect(pill).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("btttr.cc source returned 500")).toBeVisible();
    expect(screen.getByText(/Last attempt:/)).toBeVisible();
  });

  it("retries the right id and refetches once the retry is accepted", async () => {
    const user = userEvent.setup();
    renderLibrary();

    await screen.findByRole("row", { name: /Alien/ });
    expect(getItems).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole("button", { name: /retry alien/i }));

    expect(retryItem).toHaveBeenCalledWith("abc123", expect.anything());
    expect(await screen.findByText("Retrying…")).toBeVisible();
    await waitFor(() => expect(getItems).toHaveBeenCalledTimes(2));
    expect(screen.getByRole("button", { name: /retrying.*alien/i }))
      .toBeDisabled();
  });

  it("polls every 2 s after a 202 and stops once the row settles", async () => {
    vi.useFakeTimers();
    renderLibrary();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    const row = screen.getByRole("row", { name: /The Simpsons/ });
    await act(async () => {
      fireEvent.click(
        within(row).getByRole("button", { name: /retry the simpsons/i }),
      );
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(retryItem).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: /retrying.*simpsons/i }))
      .toBeDisabled();
    const accepted = vi.mocked(getItems).mock.calls.length;

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });
    expect(vi.mocked(getItems).mock.calls.length).toBeGreaterThan(accepted);

    vi.mocked(getItems).mockResolvedValue(
      page({
        items: ITEMS.map((item) =>
          item.item_id === "def456"
            ? { ...item, last_error: null, image_tag: "tag-b" }
            : item
        ),
      }),
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });
    expect(screen.getByRole("button", { name: /retry the simpsons/i }))
      .toBeEnabled();

    const settled = vi.mocked(getItems).mock.calls.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(6_000);
    });
    expect(vi.mocked(getItems).mock.calls.length).toBe(settled);
  });

  it("settles a missing-source retry with a neutral note instead of spinning", async () => {
    vi.useFakeTimers();
    vi.mocked(getItems).mockResolvedValue(
      page({
        items: [
          {
            item_id: "dune",
            imdb_id: "tt1160419",
            image_tag: null,
            source_etag: null,
            updated_at: null,
            name: "Dune",
            type: "Movie",
            last_error: MISSING_SOURCE_ERROR,
            error_at: "2026-12-10T08:00:00+00:00",
          },
        ],
        total: 1,
      }),
    );
    renderLibrary();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    const row = screen.getByRole("row", { name: /Dune/ });
    const button = within(row).getByRole("button", { name: /retry dune/i });
    await act(async () => {
      fireEvent.click(button);
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(button).toHaveTextContent(/^Retrying… Dune$/);

    // The source has no poster, so the retry cannot change anything: the button
    // settles after a few seconds rather than after the full 30 s window.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(4_000);
    });

    expect(button).toHaveTextContent(/^Retry Dune$/);
    expect(button).toBeEnabled();
    const note = within(row).getByRole("status");
    expect(note).toHaveTextContent("No poster at source — nothing to update");
    expect(note).toBeVisible();
    expect(note).toHaveClass("text-muted");
    expect(note).not.toHaveClass("text-danger");
    expect(within(row).queryByText("Error")).not.toBeInTheDocument();
  });

  it("drops the missing-source note when the row changes late in the window", async () => {
    vi.useFakeTimers();
    vi.mocked(getItems).mockResolvedValue(page({ items: [DUNE], total: 1 }));
    renderLibrary();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    const row = screen.getByRole("row", { name: /Dune/ });
    const button = within(row).getByRole("button", { name: /retry dune/i });
    await act(async () => {
      fireEvent.click(button);
      await vi.advanceTimersByTimeAsync(0);
    });

    // The note lands after four seconds, but the poster reappearing at the
    // source can still make the retry upload; the watch must live through it.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(4_000);
    });
    expect(within(row).getByRole("status")).toHaveTextContent(
      "No poster at source — nothing to update",
    );
    const polls = vi.mocked(getItems).mock.calls.length;

    vi.mocked(getItems).mockResolvedValue(
      page({
        items: [
          {
            ...DUNE,
            image_tag: "tag-dune",
            updated_at: new Date(NOW).toISOString(),
            last_error: null,
            error_at: null,
          },
        ],
        total: 1,
      }),
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });

    // Still polling at that point, and the change settles the row like any
    // other successful retry: no note, no spinner, an updated pill.
    expect(vi.mocked(getItems).mock.calls.length).toBeGreaterThan(polls);
    expect(button).toHaveTextContent(/^Retry Dune$/);
    expect(button).toBeEnabled();
    expect(within(row).queryByRole("status")).not.toBeInTheDocument();
    expect(within(row).getByText("OK")).toBeVisible();

    const settled = vi.mocked(getItems).mock.calls.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(vi.mocked(getItems).mock.calls.length).toBe(settled);
  });

  it("keeps the missing-source note until the window ends when nothing changes", async () => {
    vi.useFakeTimers();
    vi.mocked(getItems).mockResolvedValue(page({ items: [DUNE], total: 1 }));
    renderLibrary();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    const row = screen.getByRole("row", { name: /Dune/ });
    const button = within(row).getByRole("button", { name: /retry dune/i });
    await act(async () => {
      fireEvent.click(button);
      await vi.advanceTimersByTimeAsync(0);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(4_000);
    });
    expect(within(row).getByRole("status")).toHaveTextContent(
      "No poster at source — nothing to update",
    );
    const polls = vi.mocked(getItems).mock.calls.length;

    // The note is not the end of the watch: the row is still polled, and the
    // note stays put while the row itself stays put.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });
    expect(vi.mocked(getItems).mock.calls.length).toBeGreaterThan(polls);
    expect(button).toHaveTextContent(/^Retry Dune$/);
    expect(button).toBeEnabled();
    expect(within(row).getByRole("status")).toHaveTextContent(
      "No poster at source — nothing to update",
    );

    // At the end of the full window the watch settles for good, unchanged.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(RETRY_WINDOW_MS);
    });
    expect(within(row).getByRole("status")).toHaveTextContent(
      "No poster at source — nothing to update",
    );
    expect(within(row).getByRole("status")).toHaveClass("text-muted");
    expect(button).toHaveTextContent(/^Retry Dune$/);
    expect(within(row).queryByText("Error")).not.toBeInTheDocument();

    const settled = vi.mocked(getItems).mock.calls.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    expect(vi.mocked(getItems).mock.calls.length).toBe(settled);
  });

  it("settles an unchanged retry with a neutral 'No change' note", async () => {
    vi.useFakeTimers();
    renderLibrary();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    const row = screen.getByRole("row", { name: /Alien/ });
    const button = within(row).getByRole("button", { name: /retry alien/i });
    await act(async () => {
      fireEvent.click(button);
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(button).toHaveTextContent(/^Retrying… Alien$/);

    // Not a missing source, so this row gets the full window; an unchanged row
    // ends as a skip and must say so rather than revert silently.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });

    expect(button).toHaveTextContent(/^Retry Alien$/);
    expect(button).toBeEnabled();
    const note = within(row).getByRole("status");
    expect(note).toHaveTextContent("No change");
    expect(note).toHaveClass("text-muted");
  });

  it("settles a changed row without a neutral note", async () => {
    vi.useFakeTimers();
    renderLibrary();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    const row = screen.getByRole("row", { name: /Alien/ });
    const button = within(row).getByRole("button", { name: /retry alien/i });
    await act(async () => {
      fireEvent.click(button);
      await vi.advanceTimersByTimeAsync(0);
    });

    vi.mocked(getItems).mockResolvedValue(
      page({
        items: ITEMS.map((item) =>
          item.item_id === "abc123"
            ? { ...item, updated_at: new Date().toISOString() }
            : item
        ),
      }),
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });

    expect(button).toHaveTextContent(/^Retry Alien$/);
    expect(button).toBeEnabled();
    expect(within(row).queryByRole("status")).not.toBeInTheDocument();
  });

  it("keeps the row and explains a 409 inline", async () => {
    vi.mocked(retryItem).mockRejectedValue(
      new ApiError(409, "run in progress"),
    );
    const user = userEvent.setup();
    renderLibrary();

    await screen.findByRole("row", { name: /The Simpsons/ });
    await user.click(
      screen.getByRole("button", { name: /retry the simpsons/i }),
    );

    expect(
      await screen.findByText(/a run or a retry is in progress/i),
    ).toBeVisible();
    expect(screen.getByRole("row", { name: /The Simpsons/ })).toBeVisible();
    expect(screen.getByRole("button", { name: /retry the simpsons/i }))
      .toBeEnabled();
  });

  it("names a 404 as an item that no longer exists", async () => {
    vi.mocked(retryItem).mockRejectedValue(new ApiError(404, "item not found"));
    const user = userEvent.setup();
    renderLibrary();

    await screen.findByRole("row", { name: /Alien/ });
    await user.click(screen.getByRole("button", { name: /retry alien/i }));

    expect(await screen.findByText(/no longer exists/i)).toBeVisible();
  });

  it("names a 503 as an unavailable database", async () => {
    vi.mocked(retryItem).mockRejectedValue(
      new ApiError(503, "database unavailable"),
    );
    const user = userEvent.setup();
    renderLibrary();

    await screen.findByRole("row", { name: /Alien/ });
    await user.click(screen.getByRole("button", { name: /retry alien/i }));

    expect(await screen.findByText(/database is unavailable/i)).toBeVisible();
  });

  it("settles when only error_at moves on a failed retry", async () => {
    vi.useFakeTimers();
    renderLibrary();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    const row = screen.getByRole("row", { name: /The Simpsons/ });
    const button = within(row).getByRole("button", {
      name: /retry the simpsons/i,
    });
    await act(async () => {
      fireEvent.click(button);
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(button).toHaveTextContent(/^Retrying… The Simpsons$/);

    vi.mocked(getItems).mockResolvedValue(
      page({
        items: ITEMS.map((item) =>
          item.item_id === "def456"
            ? { ...item, error_at: "2026-12-10T09:00:00+00:00" }
            : item
        ),
      }),
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });

    expect(button).toHaveTextContent(/^Retry The Simpsons$/);
    expect(button).toBeEnabled();
  });

  it("settles when only updated_at moves on a successful retry", async () => {
    vi.useFakeTimers();
    renderLibrary();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    const row = screen.getByRole("row", { name: /Alien/ });
    const button = within(row).getByRole("button", { name: /retry alien/i });
    await act(async () => {
      fireEvent.click(button);
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(button).toHaveTextContent(/^Retrying… Alien$/);

    vi.mocked(getItems).mockResolvedValue(
      page({
        items: ITEMS.map((item) =>
          item.item_id === "abc123"
            ? { ...item, updated_at: new Date().toISOString() }
            : item
        ),
      }),
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });

    expect(button).toHaveTextContent(/^Retry Alien$/);
    expect(button).toBeEnabled();
  });

  it("reports a timed-out retry instead of staying busy", async () => {
    vi.mocked(retryItem).mockRejectedValue(
      new DOMException("The operation timed out.", "TimeoutError"),
    );
    const user = userEvent.setup();
    renderLibrary();

    await screen.findByRole("row", { name: /Alien/ });
    await user.click(screen.getByRole("button", { name: /retry alien/i }));

    expect(await screen.findByText(/got no answer in 10 seconds/i))
      .toBeVisible();
    expect(screen.getByRole("button", { name: /retry alien/i })).toBeEnabled();
  });

  it("shows a banner when the item list cannot be read", async () => {
    vi.mocked(getItems).mockRejectedValue(new Error("database unavailable"));
    renderLibrary();

    const banner = await screen.findByRole("alert");
    expect(banner).toHaveTextContent(
      "Could not load the library. database unavailable",
    );
  });

  it("falls back to the last page when the filtered set shrinks", async () => {
    let calls = 0;
    vi.mocked(getItems).mockImplementation(async (query = {}) => {
      calls += 1;
      const offset = query.offset ?? 0;
      if (calls === 1) return page({ total: 120, offset });
      return offset >= 50
        ? page({ items: [], total: 40, offset })
        : page({ total: 40, offset });
    });
    const user = userEvent.setup();
    renderLibrary();

    await screen.findByRole("row", { name: /Alien/ });
    expect(screen.getByText(/Page 1 of 3/)).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Next" }));

    expect(await screen.findByText(/Page 1 of 1/)).toBeVisible();
    expect(vi.mocked(getItems).mock.calls.at(-1)?.[0]).toMatchObject({
      offset: 0,
    });
    expect(screen.getByRole("row", { name: /Alien/ })).toBeVisible();
  });

  it("disables only the row whose retry is in flight", async () => {
    let resolve: (value: { status: string }) => void = () => {};
    vi.mocked(retryItem).mockImplementation(
      () =>
        new Promise((done) => {
          resolve = done;
        }),
    );
    const user = userEvent.setup();
    renderLibrary();

    await screen.findByRole("row", { name: /Alien/ });
    const alienRetry = screen.getByRole("button", { name: /retry alien/i });
    const simpsonsRetry = screen.getByRole("button", {
      name: /retry the simpsons/i,
    });

    await user.click(alienRetry);

    expect(alienRetry).toBeDisabled();
    expect(simpsonsRetry).toBeEnabled();

    await act(async () => {
      resolve({ status: "retry started" });
    });
    expect(alienRetry).toHaveTextContent("Retrying…");
  });

  it("marks rows that share an IMDb id on the page and leaves unique rows alone", async () => {
    vi.mocked(getItems).mockResolvedValue(
      page({
        items: [
          {
            item_id: "dup-a",
            imdb_id: "tt30030476",
            image_tag: "tag-a",
            source_etag: '"e1"',
            updated_at: new Date(NOW - 3.5 * 3_600_000).toISOString(),
            name: "Babygirl",
            type: "Movie",
            last_error: null,
            error_at: null,
          },
          {
            item_id: "dup-b",
            imdb_id: "tt30030476",
            image_tag: null,
            source_etag: null,
            updated_at: null,
            name: "Babygirl Remaster",
            type: "Movie",
            last_error: null,
            error_at: null,
          },
          {
            item_id: "solo",
            imdb_id: "tt11280740",
            image_tag: "tag-c",
            source_etag: '"e3"',
            updated_at: new Date(NOW - 3_600_000).toISOString(),
            name: "Severance",
            type: "Series",
            last_error: null,
            error_at: null,
          },
        ],
      }),
    );
    renderLibrary();

    const first = await screen.findByRole("row", { name: /dup-a/ });
    const second = screen.getByRole("row", { name: /dup-b/ });
    const unique = screen.getByRole("row", { name: /solo/ });

    expect(screen.getAllByText("same IMDb")).toHaveLength(2);
    expect(within(first).getByText("same IMDb")).toBeVisible();
    expect(within(second).getByText("same IMDb")).toBeVisible();
    expect(within(unique).queryByText("same IMDb")).not.toBeInTheDocument();
    expect(within(first).getByText("same IMDb")).toHaveAttribute(
      "title",
      "Another item on this page has the same IMDb id",
    );
  });

  it("renders an empty state instead of a bare table header", async () => {
    vi.mocked(getItems).mockResolvedValue(page({ items: [], total: 0 }));
    renderLibrary();

    expect(await screen.findByText("No posters yet.")).toBeVisible();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
    expect(screen.queryByRole("columnheader")).not.toBeInTheDocument();
  });
});

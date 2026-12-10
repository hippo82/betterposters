import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  getSettings,
  patchSettings,
  type Settings,
  testJellyfin,
} from "../api";
import { Settings as SettingsView } from "./Settings";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getSettings: vi.fn(),
    patchSettings: vi.fn(),
    testJellyfin: vi.fn(),
  };
});

const SAVED: Settings = {
  jellyfin_url: "http://jellyfin.local:8096",
  jellyfin_api_key_set: true,
  poster_lang: "en",
  poster_trend_tags: true,
  poster_quality_tags: false,
  poster_show_genre: true,
  poster_show_rating: true,
  poster_age_rating: false,
  poster_rating_source: "avg",
  update_seasons: true,
  check_workers: 8,
  run_interval_minutes: 15,
  api_rate_limit: 5,
  api_global_refresh_limit: 20,
  api_status_rate_limit: 30,
  auth_fail_limit: 5,
  auth_lockout_minutes: 10,
  revision: 3,
};

function renderSettings() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  return render(
    <QueryClientProvider client={client}>
      <SettingsView />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.mocked(getSettings).mockResolvedValue(SAVED);
  vi.mocked(patchSettings).mockResolvedValue(SAVED);
  vi.mocked(testJellyfin).mockResolvedValue({
    ok: true,
    name: "Jellyfin",
    version: "10.9.11",
  });
});

describe("Settings", () => {
  it("renders the stored values and an empty key field marked configured", async () => {
    renderSettings();

    const url = await screen.findByLabelText("Server URL");
    expect(url).toHaveValue("http://jellyfin.local:8096");

    expect(screen.getByLabelText("Language")).toHaveValue("en");
    expect(screen.getByLabelText("Rating source")).toHaveValue("avg");
    expect(screen.getByRole("checkbox", { name: "Trending tags" }))
      .toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Quality tags" }))
      .not.toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Update season posters" }))
      .toBeChecked();

    expect(screen.getByLabelText("Interval (minutes)")).toHaveValue(15);
    expect(screen.getByLabelText("Check workers")).toHaveValue(8);
    // The Run section states when a changed interval takes effect.
    expect(screen.getByText(/changed interval applies from the next cycle/i))
      .toBeVisible();
    expect(screen.getByText(/restarting the app runs one cycle right away/i))
      .toBeVisible();
    expect(screen.getByLabelText("Refresh requests per client"))
      .toHaveValue(5);
    expect(screen.getByLabelText("Lockout (minutes)")).toHaveValue(10);

    // The secret never arrives over the wire; the field says a key is stored
    // and stays empty until the user asks to replace it.
    const key = screen.getByLabelText("API key");
    expect(key).toHaveValue("");
    expect(key).toBeDisabled();
    expect(key.getAttribute("placeholder")).toMatch(/configured/i);

    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("marks the form dirty on one edit and saves only that field", async () => {
    const user = userEvent.setup();
    vi.mocked(patchSettings).mockResolvedValue({ ...SAVED, poster_lang: "pl" });
    renderSettings();

    const save = await screen.findByRole("button", { name: "Save" });
    expect(save).toBeDisabled();

    await user.selectOptions(screen.getByLabelText("Language"), "pl");

    expect(save).toBeEnabled();
    expect(screen.getByText("Unsaved changes")).toBeVisible();

    await user.click(save);

    expect(patchSettings).toHaveBeenCalledWith({ poster_lang: "pl" });
    expect(await screen.findByText("Saved")).toBeVisible();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("never sends a blank API key, even while the field is being replaced", async () => {
    const user = userEvent.setup();
    vi.mocked(patchSettings).mockResolvedValue({
      ...SAVED,
      poster_lang: "pl",
      revision: 4,
    });
    renderSettings();

    await screen.findByLabelText("Server URL");
    await user.click(screen.getByRole("button", { name: "Replace key" }));
    // The field is now editable and left empty: that means "keep the stored
    // key", so it must not appear in the patch at all.
    expect(screen.getByLabelText("API key")).toHaveValue("");

    await user.selectOptions(screen.getByLabelText("Language"), "pl");
    await user.click(screen.getByRole("button", { name: "Save" }));

    const body = vi.mocked(patchSettings).mock.calls[0]?.[0];
    expect(body).toEqual({ poster_lang: "pl" });
    expect(body).not.toHaveProperty("jellyfin_api_key");
    expect(await screen.findByText("Saved")).toBeVisible();
  });

  it("clears a key it just saved so the form goes clean", async () => {
    const user = userEvent.setup();
    const UNSET = { ...SAVED, jellyfin_api_key_set: false };
    vi.mocked(getSettings).mockResolvedValue(UNSET);
    vi.mocked(patchSettings).mockResolvedValue({
      ...UNSET,
      jellyfin_url: "http://elsewhere:8096",
      jellyfin_api_key_set: true,
      revision: 4,
    });
    renderSettings();

    const url = await screen.findByLabelText("Server URL");
    await user.clear(url);
    await user.type(url, "http://elsewhere:8096");
    const key = screen.getByLabelText("API key");
    expect(key).toBeEnabled();
    await user.type(key, "s3cret");

    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(patchSettings).toHaveBeenCalledWith({
      jellyfin_url: "http://elsewhere:8096",
      jellyfin_api_key: "s3cret",
    });
    // The key did its job: the plaintext goes, and with it the only reason the
    // form would stay dirty.
    expect(await screen.findByText("Saved")).toBeVisible();
    expect(screen.queryByText(/later edits are still unsaved/i))
      .not.toBeInTheDocument();
    expect(key).toHaveValue("");
    expect(key).toBeDisabled();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Reset" })).toBeDisabled();
  });

  it("closes the replace toggle and the form after a saved rotation", async () => {
    const user = userEvent.setup();
    vi.mocked(patchSettings).mockResolvedValue({
      ...SAVED,
      jellyfin_api_key_set: true,
      revision: 4,
    });
    renderSettings();

    await screen.findByLabelText("Server URL");
    await user.click(screen.getByRole("button", { name: "Replace key" }));
    const key = screen.getByLabelText("API key");
    expect(key).toBeEnabled();
    await user.type(key, "rotated-secret");

    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(patchSettings).toHaveBeenCalledWith({
      jellyfin_api_key: "rotated-secret",
    });
    expect(await screen.findByText("Saved")).toBeVisible();
    expect(key).toHaveValue("");
    expect(key).toBeDisabled();
    expect(screen.getByRole("button", { name: "Replace key" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("keeps edits typed while the save is in flight and says so", async () => {
    const user = userEvent.setup();
    let settle: (value: Settings) => void = () => {};
    vi.mocked(patchSettings).mockReturnValue(
      new Promise<Settings>((resolve) => {
        settle = resolve;
      }),
    );
    renderSettings();

    const url = await screen.findByLabelText("Server URL");
    await user.clear(url);
    await user.type(url, "http://first:8096");
    await user.click(screen.getByRole("button", { name: "Save" }));

    // Typed while the PATCH is still open; it was not part of the request.
    await user.type(url, "/later");

    await act(async () => {
      settle({ ...SAVED, jellyfin_url: "http://first:8096", revision: 4 });
    });

    expect(await screen.findByText(/later edits are still unsaved/i))
      .toBeVisible();
    expect(url).toHaveValue("http://first:8096/later");
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("renders a 422 next to the field and keeps the draft", async () => {
    const user = userEvent.setup();
    vi.mocked(patchSettings).mockRejectedValue(
      new ApiError(422, "must be at least 1", {
        check_workers: "must be at least 1",
      }),
    );
    renderSettings();

    const workers = await screen.findByLabelText("Check workers");
    await user.clear(workers);
    await user.type(workers, "0");
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByText("must be at least 1")).toBeVisible();
    expect(workers).toHaveAttribute("aria-invalid", "true");
    expect(workers).toHaveValue(0);
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
    // Nothing was stored, so no success line may appear — not even beside the
    // "Not saved" summary.
    expect(screen.queryByText("Saved")).not.toBeInTheDocument();
  });

  it("restores the fetched values on Reset", async () => {
    const user = userEvent.setup();
    renderSettings();

    const url = await screen.findByLabelText("Server URL");
    await user.clear(url);
    await user.type(url, "http://elsewhere:8096");
    await user.click(screen.getByRole("button", { name: "Replace key" }));

    const key = screen.getByLabelText("API key");
    expect(key).toBeEnabled();
    await user.type(key, "new-secret");

    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();

    await user.click(screen.getByRole("button", { name: "Reset" }));

    expect(url).toHaveValue("http://jellyfin.local:8096");
    expect(screen.getByLabelText("API key")).toHaveValue("");
    expect(screen.getByLabelText("API key")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("reports a successful connection with the server's name and version", async () => {
    const user = userEvent.setup();
    renderSettings();

    await user.click(
      await screen.findByRole("button", { name: "Test connection" }),
    );

    expect(await screen.findByText("Connected to Jellyfin 10.9.11"))
      .toBeVisible();
    // The stored key is never in the page, so only the URL is sent.
    expect(testJellyfin).toHaveBeenCalledWith({
      url: "http://jellyfin.local:8096",
    });
  });

  it("shows the probe's error line when the server cannot be reached", async () => {
    const user = userEvent.setup();
    vi.mocked(testJellyfin).mockResolvedValue({
      ok: false,
      error: "401 Unauthorized",
    });
    renderSettings();

    await user.click(
      await screen.findByRole("button", { name: "Test connection" }),
    );

    const line = await screen.findByText("401 Unauthorized");
    expect(line).toBeVisible();
    expect(line).toHaveClass("text-danger");
  });

  it("points the preview at the form's unsaved options", async () => {
    const user = userEvent.setup();
    renderSettings();

    const preview = await screen.findByRole("img", {
      name: "Poster preview for tt0111161",
    });
    expect(preview).toHaveAttribute(
      "src",
      "/api/preview/poster/tt0111161?trend=1&quality=0&genre=1&rating=1&age=0&rs=avg&lang=en",
    );

    await user.selectOptions(screen.getByLabelText("Language"), "pl");
    await user.click(screen.getByRole("checkbox", { name: "Quality tags" }));

    await waitFor(
      () =>
        expect(preview).toHaveAttribute(
          "src",
          "/api/preview/poster/tt0111161?trend=1&quality=1&genre=1&rating=1&age=0&rs=avg&lang=pl",
        ),
      { timeout: 2_000 },
    );
  });

  it("replaces a preview that fails to load with a muted placeholder", async () => {
    renderSettings();

    const preview = await screen.findByRole("img", {
      name: "Poster preview for tt0111161",
    });

    fireEvent.error(preview);

    expect(screen.getByText("Preview unavailable")).toBeVisible();
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
  });

  it("clears a failed preview the moment the sample id changes", async () => {
    renderSettings();

    const preview = await screen.findByRole("img", {
      name: "Poster preview for tt0111161",
    });
    fireEvent.error(preview);
    expect(screen.getByText("Preview unavailable")).toBeVisible();

    // No timers are advanced: the placeholder must go at once, while the
    // debounced fetch for the new id is still pending.
    fireEvent.change(screen.getByLabelText("Sample IMDb id"), {
      target: { value: "tt0068646" },
    });

    expect(screen.queryByText("Preview unavailable")).not.toBeInTheDocument();
    expect(
      screen.getByRole("img", { name: "Poster preview for tt0068646" }),
    ).toBeVisible();
  });
});

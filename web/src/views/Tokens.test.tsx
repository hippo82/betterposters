import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  type ApiToken,
  createToken,
  getTokens,
  revokeToken,
} from "../api";
import { Tokens } from "./Tokens";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getTokens: vi.fn(),
    createToken: vi.fn(),
    revokeToken: vi.fn(),
  };
});

const ACTIVE: ApiToken = {
  id: "tok-1",
  name: "home-assistant",
  prefix: "abcd1234",
  created_at: "2026-11-01T10:00:00+00:00",
  last_used_at: "2026-12-09T08:30:00+00:00",
  revoked_at: null,
};

const REVOKED: ApiToken = {
  id: "tok-2",
  name: "old-ci",
  prefix: "wxyz9876",
  created_at: "2026-10-01T10:00:00+00:00",
  last_used_at: null,
  revoked_at: "2026-12-01T12:00:00+00:00",
};

function renderTokens() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  return render(
    <QueryClientProvider client={client}>
      <Tokens />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.mocked(getTokens).mockResolvedValue([ACTIVE, REVOKED]);
  vi.mocked(revokeToken).mockResolvedValue(undefined);
});

describe("Tokens", () => {
  it("shows the one-time token after creation and drops it once closed", async () => {
    vi.mocked(createToken).mockResolvedValue({
      ...ACTIVE,
      id: "tok-3",
      name: "laptop",
      prefix: "plainsec",
      token: "bp_plain_secret_token",
    });
    const user = userEvent.setup();
    renderTokens();

    await screen.findByRole("row", { name: /home-assistant/ });
    await user.type(screen.getByLabelText("Name"), "laptop");
    await user.click(screen.getByRole("button", { name: "Create token" }));

    expect(createToken).toHaveBeenCalledWith("laptop");
    expect(await screen.findByText("bp_plain_secret_token")).toBeVisible();
    expect(screen.getByRole("button", { name: "Copy token" })).toBeVisible();
    expect(screen.getByText(/shown once/i)).toBeVisible();

    await user.click(screen.getByRole("button", { name: "Done" }));

    expect(screen.queryByText("bp_plain_secret_token")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Copy token" }))
      .not.toBeInTheDocument();
  });

  it("shows a rejected name from a 422 without creating anything", async () => {
    vi.mocked(createToken).mockRejectedValue(
      new ApiError(422, "invalid", { name: "must not be empty" }),
    );
    const user = userEvent.setup();
    renderTokens();

    await screen.findByRole("row", { name: /home-assistant/ });
    await user.type(screen.getByLabelText("Name"), "x");
    await user.click(screen.getByRole("button", { name: "Create token" }));

    expect(await screen.findByText("must not be empty")).toBeVisible();
    const input = screen.getByLabelText("Name");
    expect(input).toHaveAttribute("aria-invalid", "true");
    await waitFor(() => expect(input).toHaveFocus());
  });

  it("locks the form while the one-time key is open and unlocks it on Done", async () => {
    vi.mocked(createToken).mockResolvedValue({
      ...ACTIVE,
      id: "tok-3",
      name: "laptop",
      prefix: "plainsec",
      token: "bp_plain_secret_token",
    });
    const user = userEvent.setup();
    renderTokens();

    await screen.findByRole("row", { name: /home-assistant/ });
    await user.type(screen.getByLabelText("Name"), "laptop");
    await user.click(screen.getByRole("button", { name: "Create token" }));
    await screen.findByText("bp_plain_secret_token");

    const input = screen.getByLabelText("Name");
    const submit = screen.getByRole("button", { name: "Create token" });
    expect(input).toBeDisabled();
    expect(submit).toBeDisabled();
    expect(input).toHaveAttribute("aria-describedby", "token-name-hint");
    expect(screen.getByText(/finish or close the key above/i)).toBeVisible();
    expect(submit).toHaveAttribute(
      "title",
      "Finish or close the key above before creating another.",
    );

    // A second click cannot replace the only plaintext the server will send.
    await user.click(submit);
    expect(createToken).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(input).toBeEnabled();
    expect(submit).toBeEnabled();
    expect(screen.queryByText(/finish or close the key above/i))
      .not.toBeInTheDocument();
  });

  it("requires a confirmation before revoking", async () => {
    const user = userEvent.setup();
    renderTokens();

    const row = await screen.findByRole("row", { name: /home-assistant/ });
    await user.click(
      within(row).getByRole("button", { name: "Revoke home-assistant" }),
    );

    expect(revokeToken).not.toHaveBeenCalled();
    const confirm = within(row).getByRole("button", {
      name: "Confirm revoke home-assistant",
    });
    expect(confirm).toHaveTextContent("Confirm revoke");

    await user.click(confirm);

    await waitFor(() => expect(revokeToken).toHaveBeenCalledWith("tok-1"));
  });

  it("disarms the confirmation on Cancel without revoking", async () => {
    const user = userEvent.setup();
    renderTokens();

    const row = await screen.findByRole("row", { name: /home-assistant/ });
    await user.click(
      within(row).getByRole("button", { name: "Revoke home-assistant" }),
    );
    await user.click(within(row).getByRole("button", { name: "Cancel" }));

    expect(revokeToken).not.toHaveBeenCalled();
    expect(
      within(row).queryByRole("button", { name: /confirm revoke/i }),
    ).not.toBeInTheDocument();
    const armed = within(row).getByRole("button", {
      name: "Revoke home-assistant",
    });
    expect(armed).toHaveTextContent("Revoke");

    // Arming again still requires the second click.
    await user.click(armed);
    await user.click(
      within(row).getByRole("button", { name: "Cancel" }),
    );
    expect(revokeToken).not.toHaveBeenCalled();
  });

  it("keeps a revoked key listed, greyed, with no revoke action", async () => {
    renderTokens();

    const row = await screen.findByRole("row", { name: /old-ci/ });
    expect(within(row).getByText("Revoked")).toBeVisible();
    expect(within(row).queryByRole("button", { name: /revoke old-ci/i }))
      .not.toBeInTheDocument();
    expect(within(row).getByText("Never")).toBeVisible();
  });

  it("renders an empty state instead of a bare table", async () => {
    vi.mocked(getTokens).mockResolvedValue([]);
    renderTokens();

    expect(await screen.findByText("No API keys yet.")).toBeVisible();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });

  it("explains a failed list instead of showing an empty one", async () => {
    vi.mocked(getTokens).mockRejectedValue(
      new ApiError(503, "database unavailable"),
    );
    renderTokens();

    const banner = await screen.findByRole("alert");
    expect(banner).toHaveTextContent("Could not load the API keys.");
  });
});

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import { act } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { usePolling } from "./usePolling";

function Probe({
  fetcher,
  intervalMs,
  enabled = true,
}: {
  fetcher: (signal?: AbortSignal) => Promise<number>;
  intervalMs: number;
  enabled?: boolean;
}) {
  const query = usePolling(fetcher, intervalMs, enabled, ["probe"]);
  return <span>{query.data ?? "idle"}</span>;
}

function renderProbe(props: Parameters<typeof Probe>[0]) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  return render(
    <QueryClientProvider client={client}>
      <Probe {...props} />
    </QueryClientProvider>,
  );
}

async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

function setVisibility(state: "visible" | "hidden") {
  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    get: () => state,
  });
  act(() => {
    document.dispatchEvent(new Event("visibilitychange"));
  });
}

afterEach(() => {
  Reflect.deleteProperty(document, "visibilityState");
  vi.useRealTimers();
});

describe("usePolling", () => {
  it("refetches after every interval", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn(async () => 1);
    renderProbe({ fetcher, intervalMs: 1000 });

    await advance(0);
    expect(fetcher).toHaveBeenCalledTimes(1);

    await advance(1000);
    expect(fetcher).toHaveBeenCalledTimes(2);

    await advance(1000);
    expect(fetcher).toHaveBeenCalledTimes(3);
  });

  it("does not poll when disabled", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn(async () => 1);
    renderProbe({ fetcher, intervalMs: 1000, enabled: false });

    await advance(5000);

    expect(fetcher).not.toHaveBeenCalled();
  });

  it("pauses while the document is hidden and resumes when it is visible", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn(async () => 1);
    renderProbe({ fetcher, intervalMs: 1000 });

    await advance(0);
    expect(fetcher).toHaveBeenCalledTimes(1);

    setVisibility("hidden");
    await advance(3000);
    expect(fetcher).toHaveBeenCalledTimes(1);

    setVisibility("visible");
    await advance(0);
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it("hands the query's abort signal to the fetcher", async () => {
    vi.useFakeTimers();
    const seen: (AbortSignal | undefined)[] = [];
    const fetcher = vi.fn(async (signal?: AbortSignal) => {
      seen.push(signal);
      return 1;
    });
    renderProbe({ fetcher, intervalMs: 1000 });

    await advance(0);
    await advance(1000);

    expect(seen[0]).toBeInstanceOf(AbortSignal);
    expect(seen[1]).toBeInstanceOf(AbortSignal);
  });
});

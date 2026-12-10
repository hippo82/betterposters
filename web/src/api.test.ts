import { afterEach, describe, expect, it, type Mock, vi } from "vitest";
import {
  ApiError,
  getItems,
  getLogs,
  getStatus,
  MUTATION_HEADERS,
  retryItem,
  run,
} from "./api";

type FetchMock = Mock<(url: string, init?: RequestInit) => Promise<Response>>;

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function stubFetch(...responses: Response[]): FetchMock {
  const mock = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>();
  for (const response of responses) mock.mockResolvedValueOnce(response);
  vi.stubGlobal("fetch", mock);
  return mock;
}

function callAt(
  mock: FetchMock,
  index: number,
): [string, RequestInit | undefined] {
  const call = mock.mock.calls[index];
  if (!call) throw new Error(`fetch call ${index} is missing`);
  return [call[0], call[1]];
}

function firstCall(mock: FetchMock): [string, RequestInit | undefined] {
  return callAt(mock, 0);
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("run", () => {
  it("POSTs /api/run with the GUI header and the force flag", async () => {
    const mock = stubFetch(jsonResponse({ status: "refresh started" }, 202));

    await expect(run(false)).resolves.toEqual({ status: "refresh started" });

    const [url, init] = firstCall(mock);
    expect(url).toBe("/api/run");
    expect(init?.method).toBe("POST");
    const headers = init?.headers as Record<string, string>;
    expect(headers["X-Requested-With"]).toBe("betterposters-gui");
    expect(headers["Content-Type"]).toBe("application/json");
    expect(JSON.parse(init?.body as string)).toEqual({ force: false });
  });

  it("sends force: true when asked", async () => {
    const mock = stubFetch(jsonResponse({ status: "refresh started" }, 202));

    await run(true);

    const [, init] = firstCall(mock);
    expect(JSON.parse(init?.body as string)).toEqual({ force: true });
  });
});

describe("error handling", () => {
  it("throws an ApiError carrying the status and the server message", async () => {
    stubFetch(jsonResponse({ error: "run in progress" }, 409));

    const failure = await run(false).catch((error: unknown) => error);

    expect(failure).toBeInstanceOf(ApiError);
    expect(failure).toMatchObject({ status: 409, message: "run in progress" });
  });

  it("falls back to a generic message when the error body is not JSON", async () => {
    stubFetch(new Response("bad gateway", { status: 502 }));

    const failure = await run(false).catch((error: unknown) => error);

    expect(failure).toBeInstanceOf(ApiError);
    expect(failure).toMatchObject({
      status: 502,
      message: "request failed with status 502",
    });
  });
});

describe("retryItem", () => {
  it("POSTs the refresh route with the encoded id and the GUI header", async () => {
    const mock = stubFetch(jsonResponse({ status: "retry started" }, 202));

    await retryItem("abc/123");

    const [url, init] = firstCall(mock);
    expect(url).toBe("/api/items/abc%2F123/refresh");
    expect(init?.method).toBe("POST");
    expect(init?.headers).toMatchObject(MUTATION_HEADERS);
  });
});

describe("getItems", () => {
  it("serialises only the filters that are set", async () => {
    const mock = stubFetch(
      jsonResponse({ items: [], total: 0, offset: 0, limit: 50 }),
    );

    await getItems({ state: "error", limit: 25, q: "blade runner" });

    const [url] = firstCall(mock);
    const parsed = new URL(url, "http://localhost");
    expect(parsed.pathname).toBe("/api/items");
    expect(parsed.searchParams.get("state")).toBe("error");
    expect(parsed.searchParams.get("limit")).toBe("25");
    expect(parsed.searchParams.get("q")).toBe("blade runner");
    expect(parsed.searchParams.has("offset")).toBe(false);
  });
});

describe("reads", () => {
  it("does not send the mutation header and forwards an abort signal", async () => {
    const mock = stubFetch(
      jsonResponse({
        last_result: {},
        progress: {},
        gui_version: "dev",
        uptime_seconds: 1,
      }),
    );
    const controller = new AbortController();

    await getStatus(controller.signal);

    const [url, init] = firstCall(mock);
    expect(url).toBe("/api/status");
    expect(init?.method).toBe("GET");
    const headers = init?.headers as Record<string, string>;
    expect(headers["X-Requested-With"]).toBeUndefined();
    expect(init?.signal).toBe(controller.signal);
  });

  it("builds the log query string and omits unset filters", async () => {
    const payload = {
      entries: [],
      truncated: false,
      dropped: false,
      limited: false,
      epoch: "epoch-a",
      next_after: 5,
      oldest_id: null,
    };
    const mock = stubFetch(jsonResponse(payload), jsonResponse(payload));

    await getLogs({ after: 5, level: "ERROR" });
    await getLogs();

    const [filteredUrl] = callAt(mock, 0);
    expect(filteredUrl).toBe("/api/logs?after=5&level=ERROR");

    const [plainUrl] = callAt(mock, 1);
    expect(plainUrl).toBe("/api/logs");
  });
});

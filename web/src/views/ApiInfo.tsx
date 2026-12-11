import { useQuery } from "@tanstack/react-query";
import { type ApiEndpoint, getInfo } from "../api";
import { CopyButton } from "../components/CopyButton";

const MISSING = "—";

const BUTTON =
  "inline-flex min-h-11 items-center justify-center rounded-panel border border-line bg-surface px-2.5 text-[12px] text-ink transition-colors duration-150 ease-out hover:border-accent active:scale-[0.98] md:min-h-8";

function formatUptime(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return MISSING;
  const total = Math.round(seconds);
  if (total < 60) return `${total}s`;
  const minutes = Math.floor(total / 60);
  const restSeconds = total % 60;
  if (minutes < 60) {
    return restSeconds ? `${minutes}m ${restSeconds}s` : `${minutes}m`;
  }
  const hours = Math.floor(minutes / 60);
  const restMinutes = minutes % 60;
  return restMinutes ? `${hours}h ${restMinutes}m` : `${hours}h`;
}

function Fact({ label, value }: { label: string; value: string }) {
  return (
    <>
      <dt className="text-[11px] text-muted">{label}</dt>
      <dd className="font-mono text-[12px] break-all">{value || MISSING}</dd>
    </>
  );
}

/** The server spells the loopback rule out in full; the chip says the part a
 * reader scans for, and the summary still carries the whole sentence. */
function authLabel(auth: string): string {
  return /^none/i.test(auth) ? "loopback only" : auth;
}

/** GET stays neutral; POST is the one route that writes, so it takes the
 * accent. The method is always text - the colour is an accent, not the signal. */
function MethodBadge({ method }: { method: string }) {
  const tone = method === "POST"
    ? "border-accent/60 bg-accent/10 text-accent"
    : "border-line-subtle bg-surface text-muted";
  return (
    <span
      className={`inline-flex rounded-panel border px-1.5 py-0.5 font-mono text-[11px] font-medium ${tone}`}
    >
      {method}
    </span>
  );
}

/**
 * One row per endpoint. Above `sm` it is a table; below it the row turns into
 * a card - method, path and auth on one line, the summary under it, and Copy
 * pushed to the right - so nothing scrolls sideways at 390 px. The header
 * cells stay in the accessibility tree on the narrow layout, which is why they
 * are clipped rather than removed.
 */
function EndpointsTable({ endpoints }: { endpoints: ApiEndpoint[] }) {
  return (
    <div className="mt-3 rounded-panel border border-line-subtle">
      <table className="w-full border-collapse text-left text-[12px]">
        <caption className="sr-only">Public API endpoints</caption>
        <thead className="bg-surface text-[11px] text-muted max-sm:sr-only">
          <tr>
            <th scope="col" className="w-20 px-3 py-2 font-medium">
              Method
            </th>
            <th scope="col" className="whitespace-nowrap px-3 py-2 font-medium">
              Path
            </th>
            <th scope="col" className="whitespace-nowrap px-3 py-2 font-medium">
              Auth
            </th>
            <th scope="col" className="px-3 py-2 font-medium">
              Description
            </th>
            <th
              scope="col"
              className="w-16 px-3 py-2 text-right font-medium"
            >
              Example
            </th>
          </tr>
        </thead>
        <tbody>
          {endpoints.map((endpoint) => (
            <tr
              key={`${endpoint.method} ${endpoint.path}`}
              className="border-t border-line-subtle align-top max-sm:flex max-sm:flex-wrap max-sm:items-center max-sm:gap-x-2 max-sm:gap-y-1.5 max-sm:px-3 max-sm:py-2.5"
            >
              <td className="px-3 py-2 max-sm:p-0">
                <MethodBadge method={endpoint.method} />
              </td>
              <td className="whitespace-nowrap px-3 py-2 font-mono max-sm:p-0">
                {endpoint.path}
              </td>
              <td className="whitespace-nowrap px-3 py-2 max-sm:p-0">
                <span className="inline-flex rounded-panel border border-line-subtle px-1.5 py-0.5 text-[11px] text-muted">
                  {authLabel(endpoint.auth)}
                </span>
              </td>
              <td className="px-3 py-2 text-muted max-sm:order-last max-sm:w-full max-sm:p-0">
                {endpoint.summary}
              </td>
              <td className="px-3 py-2 text-right max-sm:ml-auto max-sm:p-0">
                <CopyButton
                  text={endpoint.example}
                  description={`Copy ${endpoint.method} ${endpoint.path} example`}
                />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** Addresses, versions and the public API catalog, with a copyable example
 * behind every endpoint. */
export function ApiInfo() {
  const info = useQuery({
    queryKey: ["info"],
    queryFn: ({ signal }) => getInfo(signal),
  });

  if (info.isError) {
    return (
      <div
        role="alert"
        className="mt-4 rounded-panel border border-danger/40 bg-surface p-3 text-[12px] text-danger"
      >
        <p>Could not load the API details. {info.error.message}</p>
        <button
          type="button"
          onClick={() => void info.refetch()}
          className={`${BUTTON} mt-2`}
        >
          Retry
        </button>
      </div>
    );
  }

  const data = info.data;
  if (!data) {
    return (
      <p role="status" className="mt-4 text-[13px] text-muted">
        Loading API details…
      </p>
    );
  }

  if (!data.api_enabled) {
    return (
      <p
        role="status"
        className="mt-4 rounded-panel border border-warn/40 bg-surface p-3 text-[12px] text-warn"
      >
        The API is disabled — set API_PORT and restart.
      </p>
    );
  }

  return (
    <div className="mt-4">
      <p className="text-[12px] text-muted">
        The public API is separate from this console. A key is sent in the{" "}
        <code className="font-mono text-ink">X-API-Token</code> header.
      </p>

      <section aria-labelledby="api-addresses" className="mt-5">
        <h2 id="api-addresses" className="text-[13px] font-semibold">
          Addresses
        </h2>
        <dl className="mt-2 grid gap-x-4 gap-y-2 text-[12px] sm:grid-cols-[8rem_minmax(0,1fr)]">
          <Fact label="API URL" value={data.public_api_url} />
          <Fact label="GUI URL" value={data.gui_url} />
          <Fact label="Version" value={data.gui_version} />
          <Fact label="Uptime" value={formatUptime(data.uptime_seconds)} />
        </dl>
      </section>

      <section aria-labelledby="api-endpoints" className="mt-6">
        <h2 id="api-endpoints" className="text-[13px] font-semibold">
          Endpoints
        </h2>
        <p className="mt-1 text-[12px] text-muted">
          The token is masked as <code className="font-mono">{"<token>"}</code>
          {" "}
          in every example. Create one in the <strong>API keys</strong>{" "}
          tab — it is shown once, at creation.
        </p>
        <EndpointsTable endpoints={data.endpoints} />
      </section>
    </div>
  );
}

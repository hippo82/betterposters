import { useQuery } from "@tanstack/react-query";
import { getInfo } from "../api";
import { CopyButton } from "../components/CopyButton";

const MISSING = "—";

const BUTTON =
  "inline-flex min-h-11 items-center justify-center rounded-panel border border-line bg-surface px-2.5 text-[12px] text-ink transition-colors duration-150 ease-out hover:border-accent active:scale-[0.98] md:min-h-8";

const EXAMPLES = [
  { key: "status", title: "Status", description: "Copy status example" },
  { key: "metrics", title: "Metrics", description: "Copy metrics example" },
  { key: "refresh", title: "Refresh", description: "Copy refresh example" },
] as const;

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

/** Addresses, versions and the copyable `curl` calls for the public API. */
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

  return (
    <div className="mt-4">
      {data.api_enabled
        ? (
          <p className="text-[12px] text-muted">
            The public API is separate from this console. A key is sent in the
            {" "}
            <code className="font-mono text-ink">X-API-Token</code> header.
          </p>
        )
        : (
          <p
            role="status"
            className="rounded-panel border border-warn/40 bg-surface p-3 text-[12px] text-warn"
          >
            The API is disabled — set API_PORT and restart.
          </p>
        )}

      <section aria-labelledby="api-addresses" className="mt-5">
        <h2 id="api-addresses" className="text-[13px] font-semibold">
          Addresses
        </h2>
        <dl className="mt-2 grid gap-x-4 gap-y-2 text-[12px] sm:grid-cols-[8rem_minmax(0,1fr)]">
          {data.api_enabled
            ? <Fact label="API URL" value={data.public_api_url} />
            : null}
          <Fact label="GUI URL" value={data.gui_url} />
          <Fact label="Version" value={data.gui_version} />
          <Fact label="Uptime" value={formatUptime(data.uptime_seconds)} />
        </dl>
      </section>

      {data.api_enabled
        ? (
          <section aria-labelledby="api-examples" className="mt-6">
            <h2 id="api-examples" className="text-[13px] font-semibold">
              curl examples
            </h2>
            <p className="mt-1 text-[12px] text-muted">
              The token is masked as{" "}
              <code className="font-mono">{"<token>"}</code>{" "}
              in every example. Create one in the <strong>API keys</strong>{" "}
              tab — it is shown once, at creation.
            </p>
            <ul className="mt-3 flex flex-col gap-3">
              {EXAMPLES.map((example) => {
                const command = data.curl_examples[example.key];
                return (
                  <li key={example.key}>
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <h3 className="text-[12px] font-medium">
                        {example.title}
                      </h3>
                      <CopyButton
                        text={command}
                        description={example.description}
                      />
                    </div>
                    <pre className="mt-1 overflow-x-auto rounded-panel border border-line-subtle bg-surface px-2.5 py-2 font-mono text-[12px]">
                      <code>{command}</code>
                    </pre>
                  </li>
                );
              })}
            </ul>
          </section>
        )
        : null}
    </div>
  );
}

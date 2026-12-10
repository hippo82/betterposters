import type { Settings } from "../api";

const MISSING = "—";
const MASKED = "***";

function text(value: string | null | undefined): string {
  return value && value.trim() ? value : MISSING;
}

function number(value: number | null | undefined): string {
  return typeof value === "number" && Number.isFinite(value)
    ? String(value)
    : MISSING;
}

function flag(value: boolean | null | undefined): string {
  if (value === true) return "Yes";
  return value === false ? "No" : MISSING;
}

function Row({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex flex-wrap items-baseline gap-x-4 gap-y-1 border-b border-line/60 py-1">
      <dt className="min-w-40 text-muted">{label}</dt>
      <dd className="text-ink">{value}</dd>
    </div>
  );
}

/** The `/api/settings` snapshot, read-only. Nothing here is editable. */
export function SettingsPanel({ settings }: { settings: Settings }) {
  return (
    <section aria-labelledby="dashboard-settings-heading" className="mt-6">
      <h2
        id="dashboard-settings-heading"
        className="text-[13px] font-semibold"
      >
        Settings
      </h2>
      <dl className="mt-2 grid gap-x-8 gap-y-0 text-[12px] sm:grid-cols-2">
        <Row label="Server URL" value={text(settings.server_url)} />
        <Row label="Bind address" value={text(settings.gui_bind)} />
        <Row label="API port" value={number(settings.api_port)} />
        <Row label="GUI port" value={number(settings.gui_port)} />
        <Row
          label="Run interval (minutes)"
          value={number(settings.run_interval_minutes)}
        />
        <Row label="Check workers" value={number(settings.check_workers)} />
        <Row label="Poster language" value={text(settings.poster_lang)} />
        <Row label="Update seasons" value={flag(settings.update_seasons)} />
        {
          /* Masked here as well as on the server: a regression that starts
            returning a secret must not be able to reach the page. */
        }
        <Row label="Jellyfin API key" value={MASKED} />
        <Row label="API token" value={MASKED} />
      </dl>
      <p className="mt-3 text-[12px] text-muted">
        Settings are read-only. Changing them requires a container restart.
      </p>
    </section>
  );
}

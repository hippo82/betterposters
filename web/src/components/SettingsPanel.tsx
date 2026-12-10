import type { Settings } from "../api";

const MISSING = "—";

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
    <div className="flex flex-wrap items-baseline gap-x-4 gap-y-1 border-b border-line-subtle py-1">
      <dt className="min-w-40 text-muted">{label}</dt>
      <dd className="text-ink">{value}</dd>
    </div>
  );
}

/** The `/api/settings` snapshot as a dashboard summary. Editing lives in the
 * Settings tab; nothing here is interactive. */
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
        <Row label="Jellyfin URL" value={text(settings.jellyfin_url)} />
        {
          /* The server never sends the key; the boolean is all this panel can
            know, and all it needs to show. */
        }
        <Row
          label="Jellyfin API key"
          value={settings.jellyfin_api_key_set ? "Configured" : "Not set"}
        />
        <Row label="Poster language" value={text(settings.poster_lang)} />
        <Row
          label="Run interval (minutes)"
          value={number(settings.run_interval_minutes)}
        />
        <Row label="Check workers" value={number(settings.check_workers)} />
        <Row label="Update seasons" value={flag(settings.update_seasons)} />
      </dl>
      <p className="mt-3 text-[12px] text-muted">
        Editable in the Settings tab; a save applies to the next run.
      </p>
    </section>
  );
}

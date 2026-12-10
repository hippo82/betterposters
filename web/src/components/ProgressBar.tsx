import type { Progress } from "../api";

// `string` keys, not the `Progress["phase"]` union: the server can publish a
// phase this build does not know yet, and that must not render as "undefined".
const PHASE_LABELS: Record<string, string> = {
  checking: "Checking posters",
  uploading: "Uploading posters",
  retrying: "Retrying an item",
};

function whole(value: number | undefined): number {
  return typeof value === "number" && Number.isFinite(value)
    ? Math.max(0, Math.trunc(value))
    : 0;
}

/** Phase, `processed / total` and the percentage of the run in flight. */
export function ProgressBar({ progress }: { progress: Partial<Progress> }) {
  const total = whole(progress.total);
  const processed = whole(progress.processed);
  const percent = total > 0
    ? Math.min(100, Math.round((processed / total) * 100))
    : 0;
  const phase = (progress.phase && PHASE_LABELS[progress.phase]) ?? "Working";
  // A run that has not counted its work yet still needs a valid max/now pair.
  const max = total > 0 ? total : Math.max(processed, 1);
  const now = Math.min(processed, max);

  return (
    <div className="rounded-panel border border-line-subtle bg-surface p-3">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        <p className="text-[12px] font-medium">{phase}</p>
        <p className="text-[12px] text-muted">
          {processed} / {total} ({percent}%)
        </p>
      </div>
      <div
        role="progressbar"
        aria-label={phase}
        aria-valuemin={0}
        aria-valuemax={max}
        aria-valuenow={now}
        aria-valuetext={`${phase}: ${processed} of ${total} (${percent}%)`}
        className="mt-2 h-1.5 overflow-hidden rounded-full bg-line"
      >
        <div
          className="h-full rounded-full bg-accent transition-[width] duration-300 ease-out"
          style={{ width: `${percent}%` }}
        />
      </div>
    </div>
  );
}

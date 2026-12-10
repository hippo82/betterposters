interface StatCardProps {
  label: string;
  total: number | null | undefined;
  movies: number | null | undefined;
  series: number | null | undefined;
}

const MISSING = "—";

function count(value: number | null | undefined): string {
  return typeof value === "number" && Number.isFinite(value)
    ? String(value)
    : MISSING;
}

/** One counter of the last run: the total plus its movie/series split. */
export function StatCard({ label, total, movies, series }: StatCardProps) {
  return (
    <div
      role="group"
      aria-label={label}
      className="rounded-panel border border-line-subtle bg-surface p-3"
    >
      <p className="text-[12px] text-muted">{label}</p>
      <p
        data-testid="stat-total"
        className="mt-1 text-[22px] leading-none font-semibold"
      >
        {count(total)}
      </p>
      <p className="mt-2 text-[12px] text-muted">
        Movies <span className="text-ink">{count(movies)}</span>
        {" · "}
        Series <span className="text-ink">{count(series)}</span>
      </p>
    </div>
  );
}

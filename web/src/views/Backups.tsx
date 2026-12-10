import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, type BackupEntry, createBackup, getBackups } from "../api";
import { type Column, DataTable } from "../components/DataTable";

const BUTTON =
  "inline-flex min-h-11 items-center justify-center rounded-panel border px-2.5 text-[12px] transition-colors duration-150 ease-out active:scale-[0.98] disabled:cursor-not-allowed disabled:opacity-50 md:min-h-8";
const PRIMARY =
  `${BUTTON} border-accent-strong bg-accent-strong font-medium text-white hover:bg-accent-strong-hover`;
const SECONDARY =
  `${BUTTON} border-line bg-surface text-ink hover:border-accent`;

const UNITS = ["KiB", "MiB", "GiB", "TiB"] as const;

/** Binary units; a snapshot is a database file, so 1024 is the right divisor. */
function formatBytes(size: number): string {
  if (!Number.isFinite(size) || size < 0) return "—";
  if (size < 1024) return `${size} B`;
  let value = size / 1024;
  let unit = 0;
  while (value >= 1024 && unit < UNITS.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(value >= 100 ? 0 : 1)} ${UNITS[unit] ?? "KiB"}`;
}

function formatMoment(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
  });
}

function describeCreateError(error: Error): string {
  if (error instanceof ApiError) {
    switch (error.status) {
      case 507:
        return "Not enough disk space for a backup.";
      case 409:
        return "A backup from this second already exists — try again in a moment.";
      case 503:
        return "The database is unavailable right now.";
    }
  }
  return error.message || "Could not create the backup.";
}

export function Backups() {
  const queryClient = useQueryClient();

  const listed = useQuery({
    queryKey: ["backups"],
    queryFn: ({ signal }) => getBackups(signal),
  });

  const create = useMutation<BackupEntry, Error, void>({
    mutationFn: () => createBackup(),
    onSuccess: (entry) => {
      // The server lists newest first, so the new row goes on top; a refetch
      // would only repeat what the 201 already told us.
      queryClient.setQueryData<BackupEntry[]>(
        ["backups"],
        (rows) => [entry, ...(rows ?? [])],
      );
    },
  });

  const backups = listed.data ?? [];

  const columns: Column<BackupEntry>[] = [
    {
      id: "name",
      header: "Name",
      cell: (entry) => (
        <span className="break-all font-mono text-[12px]">{entry.name}</span>
      ),
    },
    {
      id: "size",
      header: "Size",
      className: "whitespace-nowrap",
      cell: (entry) => (
        <span className="font-mono text-[12px]">{formatBytes(entry.size)}</span>
      ),
    },
    {
      id: "created",
      header: "Created",
      className: "whitespace-nowrap",
      cell: (entry) => (
        <span title={entry.created_at}>{formatMoment(entry.created_at)}</span>
      ),
    },
    {
      id: "download",
      header: "Download",
      className: "text-right",
      cell: (entry) => (
        <a
          href={`/api/backups/${encodeURIComponent(entry.name)}`}
          download={entry.name}
          aria-label={`Download ${entry.name}`}
          className={SECONDARY}
        >
          Download
        </a>
      ),
    },
  ];

  return (
    <div className="mt-4">
      <div className="flex flex-wrap items-center gap-3">
        <button
          type="button"
          onClick={() => create.mutate()}
          disabled={create.isPending}
          className={PRIMARY}
        >
          {create.isPending ? "Creating…" : "Create backup"}
        </button>
        <p className="text-[12px] text-muted">
          A snapshot of the database, kept next to it. Restoring one is a file
          copy; the console never deletes them.
        </p>
      </div>

      {create.isError
        ? (
          <p
            role="alert"
            className="mt-3 rounded-panel border border-danger/40 bg-surface p-3 text-[12px] text-danger"
          >
            {describeCreateError(create.error)}
          </p>
        )
        : null}

      <div className="mt-3">
        {listed.isLoading
          ? (
            <p role="status" className="text-[13px] text-muted">
              Loading backups…
            </p>
          )
          : listed.isError
          ? (
            <div
              role="alert"
              className="rounded-panel border border-danger/40 bg-surface p-3 text-[12px] text-danger"
            >
              <p>Could not load the backups. {listed.error.message}</p>
              <button
                type="button"
                onClick={() => void listed.refetch()}
                className={`${SECONDARY} mt-2`}
              >
                Retry
              </button>
            </div>
          )
          : backups.length === 0
          ? (
            <div
              role="status"
              className="rounded-panel border border-line bg-surface p-6 text-center"
            >
              <p className="text-[13px]">No backups yet.</p>
              <p className="mt-1 text-[12px] text-muted">
                Create one above before changing the database.
              </p>
            </div>
          )
          : (
            <DataTable
              label="Database backups"
              columns={columns}
              rows={backups}
              rowId={(entry) => entry.name}
            />
          )}
      </div>
    </div>
  );
}

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import {
  ApiError,
  type BackupEntry,
  createBackup,
  getBackupFile,
  getBackups,
} from "../api";
import { type Column, DataTable } from "../components/DataTable";

const BUTTON =
  "inline-flex min-h-11 items-center justify-center rounded-panel border px-2.5 text-[12px] transition-colors duration-150 ease-out active:scale-[0.98] disabled:cursor-not-allowed disabled:opacity-50 md:min-h-8";
const PRIMARY =
  `${BUTTON} border-accent-strong bg-accent-strong font-medium text-white hover:bg-accent-strong-hover`;
const SECONDARY =
  `${BUTTON} border-line bg-surface text-ink hover:border-accent`;

const UNITS = ["KiB", "MiB", "GiB", "TiB"] as const;

/** Mirrors `backup.RETENTION` in the server: a create prunes past this count. */
const RETENTION_HINT =
  "The newest five are kept; older snapshots are deleted when a new one is made.";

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

function describeDownloadError(name: string, error: Error): string {
  if (error instanceof ApiError) {
    switch (error.status) {
      case 404:
        return `${name} is no longer on the server; the list was refreshed.`;
      case 503:
        return `Could not download ${name}. The database is unavailable right now.`;
      case 400:
        return `Could not download ${name}. The server rejected this snapshot name.`;
    }
  }
  return `Could not download ${name}. ${
    error.message || "The request failed."
  }`;
}

/**
 * Hand a fetched snapshot to the browser as a file.
 *
 * The object URL is revoked on the next task, not inline: Safari aborts a
 * download whose blob URL is gone before the click handler returns.
 */
function saveBlob(blob: Blob, name: string): void {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = name;
  anchor.style.display = "none";
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 0);
}

interface DownloadButtonProps {
  entry: BackupEntry;
  onStart: () => void;
  onFailure: (name: string, error: Error) => void;
}

/**
 * A plain `<a download>` cannot report a failure, and a snapshot can be pruned
 * between the list and the click. Fetching the file first turns a `404` into a
 * message the user can act on instead of a silent broken download.
 */
function DownloadButton({ entry, onStart, onFailure }: DownloadButtonProps) {
  const download = useMutation<Blob, Error, void>({
    mutationFn: () => getBackupFile(entry.name),
    onSuccess: (blob) => saveBlob(blob, entry.name),
    onError: (error) => onFailure(entry.name, error),
  });

  return (
    <button
      type="button"
      aria-label={`Download ${entry.name}`}
      onClick={() => {
        onStart();
        download.mutate();
      }}
      disabled={download.isPending}
      className={SECONDARY}
    >
      {download.isPending ? "Downloading…" : "Download"}
    </button>
  );
}

export function Backups() {
  const queryClient = useQueryClient();
  const [downloadError, setDownloadError] = useState<string | null>(null);

  const listed = useQuery({
    queryKey: ["backups"],
    queryFn: ({ signal }) => getBackups(signal),
  });

  const create = useMutation<BackupEntry, Error, void>({
    mutationFn: () => createBackup(),
    onSuccess: () => {
      // A create also prunes the oldest snapshot at the retention limit, so the
      // server's list is the only honest answer: prepending the 201 would keep
      // a row whose file may already be gone.
      void queryClient.invalidateQueries({ queryKey: ["backups"] });
    },
  });

  function startDownload() {
    setDownloadError(null);
  }

  function downloadFailed(name: string, error: Error) {
    setDownloadError(describeDownloadError(name, error));
    if (error instanceof ApiError && error.status === 404) {
      void queryClient.invalidateQueries({ queryKey: ["backups"] });
    }
  }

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
        <DownloadButton
          entry={entry}
          onStart={startDownload}
          onFailure={downloadFailed}
        />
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
          A snapshot of the database, kept next to it; restoring one is a file
          copy. {RETENTION_HINT}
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

      {downloadError
        ? (
          <p
            role="alert"
            className="mt-3 rounded-panel border border-danger/40 bg-surface p-3 text-[12px] text-danger"
          >
            {downloadError}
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
              className="rounded-panel border border-line-subtle bg-surface p-6 text-center"
            >
              <p className="text-[13px]">No backups yet.</p>
              <p className="mt-1 text-[12px] text-muted">
                Create one above before changing the database.
              </p>
              <p className="mt-1 text-[12px] text-muted">{RETENTION_HINT}</p>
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

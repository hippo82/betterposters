import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import {
  ApiError,
  type ApiToken,
  type CreatedToken,
  createToken,
  getTokens,
  revokeToken,
} from "../api";
import { CopyButton } from "../components/CopyButton";
import { type Column, DataTable } from "../components/DataTable";

const CONTROL =
  "min-h-11 rounded-panel border border-line bg-surface px-2.5 text-[12px] text-ink md:min-h-8";
const BUTTON =
  "inline-flex min-h-11 items-center justify-center rounded-panel border px-2.5 text-[12px] transition-colors duration-150 ease-out active:scale-[0.98] disabled:cursor-not-allowed disabled:opacity-50 md:min-h-8";
const PRIMARY =
  `${BUTTON} border-accent-strong bg-accent-strong font-medium text-white hover:bg-accent-strong-hover`;
const SECONDARY =
  `${BUTTON} border-line bg-surface text-ink hover:border-accent`;

function formatMoment(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
  });
}

function describeCreateError(error: Error): string {
  if (error instanceof ApiError && error.status === 503) {
    return "The database is unavailable right now.";
  }
  return error.message || "Could not create the key.";
}

function describeRevokeError(error: Error): string {
  if (error instanceof ApiError) {
    if (error.status === 404) return "This key was already revoked.";
    if (error.status === 503) return "The database is unavailable right now.";
  }
  return error.message || "Could not revoke the key.";
}

/** The row action: the first click arms it, the second one revokes. */
function RevokeControl({ token }: { token: ApiToken }) {
  const queryClient = useQueryClient();
  const [confirming, setConfirming] = useState(false);
  const revoke = useMutation<void, Error, void>({
    mutationFn: () => revokeToken(token.id),
    onSuccess: () => {
      setConfirming(false);
      void queryClient.invalidateQueries({ queryKey: ["tokens"] });
    },
  });

  if (token.revoked_at) return <span className="text-muted">—</span>;

  return (
    <div className="flex flex-col items-end gap-1">
      <div className="flex items-center justify-end gap-1.5">
        {confirming
          ? (
            <button
              type="button"
              onClick={() => setConfirming(false)}
              disabled={revoke.isPending}
              className={SECONDARY}
            >
              Cancel
            </button>
          )
          : null}
        <button
          type="button"
          aria-label={confirming
            ? `Confirm revoke ${token.name}`
            : `Revoke ${token.name}`}
          onClick={() => {
            if (!confirming) {
              setConfirming(true);
              return;
            }
            revoke.mutate();
          }}
          disabled={revoke.isPending}
          className={`${SECONDARY} ${
            confirming ? "border-danger/60 text-danger" : ""
          }`}
        >
          {revoke.isPending
            ? "Revoking…"
            : confirming
            ? "Confirm revoke"
            : "Revoke"}
        </button>
      </div>
      {revoke.isError
        ? (
          <p
            role="status"
            className="max-w-[32ch] text-right text-[11px] text-danger"
          >
            {describeRevokeError(revoke.error)}
          </p>
        )
        : null}
    </div>
  );
}

export function Tokens() {
  const queryClient = useQueryClient();
  const [name, setName] = useState("");
  const [fieldError, setFieldError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [created, setCreated] = useState<CreatedToken | null>(null);

  const listed = useQuery({
    queryKey: ["tokens"],
    queryFn: ({ signal }) => getTokens(signal),
  });

  const create = useMutation<CreatedToken, Error, string>({
    mutationFn: (value) => createToken(value),
    onSuccess: (row) => {
      setCreated(row);
      setName("");
      setFieldError(null);
      setNotice(null);
      void queryClient.invalidateQueries({ queryKey: ["tokens"] });
    },
    onError: (error) => {
      if (error instanceof ApiError && error.status === 422) {
        setFieldError(error.errors.name ?? error.message);
        return;
      }
      setNotice(describeCreateError(error));
    },
  });

  function onSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (create.isPending) return;
    const trimmed = name.trim();
    if (!trimmed) {
      setFieldError("A name is required.");
      setNotice(null);
      return;
    }
    setFieldError(null);
    setNotice(null);
    create.mutate(trimmed);
  }

  const tokens = listed.data ?? [];
  const muted = (revoked: boolean) => revoked ? "text-muted" : "";

  const columns: Column<ApiToken>[] = [
    {
      id: "name",
      header: "Name",
      cell: (token) => (
        <span className={muted(Boolean(token.revoked_at))}>{token.name}</span>
      ),
    },
    {
      id: "prefix",
      header: "Prefix",
      className: "whitespace-nowrap",
      cell: (token) => (
        <span
          className={`font-mono text-[12px] ${
            muted(Boolean(token.revoked_at))
          }`}
          title="The first eight characters; the rest is never stored in a readable form."
        >
          {token.prefix}…
        </span>
      ),
    },
    {
      id: "created",
      header: "Created",
      className: "whitespace-nowrap",
      cell: (token) => (
        <span className={muted(Boolean(token.revoked_at))}>
          {formatMoment(token.created_at)}
        </span>
      ),
    },
    {
      id: "last-used",
      header: "Last used",
      className: "whitespace-nowrap",
      cell: (token) => (
        <span className={muted(Boolean(token.revoked_at))}>
          {token.last_used_at ? formatMoment(token.last_used_at) : "Never"}
        </span>
      ),
    },
    {
      id: "status",
      header: "Status",
      className: "whitespace-nowrap",
      cell: (token) =>
        token.revoked_at
          ? (
            <span
              className="rounded-panel border border-line px-1.5 py-0.5 text-[11px] text-muted"
              title={`Revoked ${formatMoment(token.revoked_at)}`}
            >
              Revoked
            </span>
          )
          : (
            <span className="rounded-panel border border-ok/40 px-1.5 py-0.5 text-[11px] text-ok">
              Active
            </span>
          ),
    },
    {
      id: "actions",
      header: "Actions",
      className: "text-right",
      cell: (token) => <RevokeControl token={token} />,
    },
  ];

  return (
    <div className="mt-4">
      <p className="text-[12px] text-muted">
        Keys for the public API. Only a hash is stored, so a key can be seen
        once — at the moment it is created.
      </p>

      <form
        noValidate
        onSubmit={onSubmit}
        className="mt-4 flex flex-wrap items-end gap-2"
      >
        <div className="flex flex-col gap-1">
          <label htmlFor="token-name" className="text-[11px] text-muted">
            Name
          </label>
          <input
            id="token-name"
            type="text"
            required
            maxLength={100}
            value={name}
            onChange={(event) => {
              setName(event.target.value);
              setFieldError(null);
              setNotice(null);
            }}
            placeholder="e.g. home-assistant"
            aria-invalid={fieldError ? true : undefined}
            aria-describedby={fieldError ? "token-name-error" : undefined}
            className={`${CONTROL} w-full px-2.5 placeholder:text-muted sm:w-64`}
          />
        </div>
        <button type="submit" disabled={create.isPending} className={PRIMARY}>
          {create.isPending ? "Creating…" : "Create token"}
        </button>
      </form>

      {fieldError
        ? (
          <p id="token-name-error" className="mt-2 text-[11px] text-danger">
            {fieldError}
          </p>
        )
        : null}
      {notice
        ? (
          <p role="alert" className="mt-2 text-[12px] text-danger">
            {notice}
          </p>
        )
        : null}

      {created
        ? (
          <div className="mt-4 rounded-panel border border-warn/40 bg-surface p-3">
            <p role="status" className="sr-only">
              API key created. Copy it now; it will not be shown again.
            </p>
            <h2 className="text-[13px] font-semibold">
              Copy this key now — it is shown once
            </h2>
            <p className="mt-1 text-[11px] text-muted">
              {created.name} · created {formatMoment(created.created_at)}
            </p>
            <pre className="mt-2 overflow-x-auto rounded-panel border border-line bg-canvas px-2.5 py-2 font-mono text-[12px]">
              <code>{created.token}</code>
            </pre>
            <div className="mt-2 flex flex-wrap items-center gap-2">
              <CopyButton
                text={created.token}
                description="Copy token"
                variant="primary"
              />
              <button
                type="button"
                onClick={() => {
                  setCreated(null);
                  // Drop the plaintext from the mutation cache too, not just
                  // from the DOM.
                  create.reset();
                }}
                className={SECONDARY}
              >
                Done
              </button>
            </div>
            <p className="mt-2 text-[11px] text-warn">
              The server keeps only a hash. If this key is lost, revoke it and
              create another.
            </p>
          </div>
        )
        : null}

      <div className="mt-4">
        {listed.isLoading
          ? (
            <p role="status" className="text-[13px] text-muted">
              Loading API keys…
            </p>
          )
          : listed.isError
          ? (
            <div
              role="alert"
              className="rounded-panel border border-danger/40 bg-surface p-3 text-[12px] text-danger"
            >
              <p>Could not load the API keys. {listed.error.message}</p>
              <button
                type="button"
                onClick={() => void listed.refetch()}
                className={`${SECONDARY} mt-2`}
              >
                Retry
              </button>
            </div>
          )
          : tokens.length === 0
          ? (
            <div
              role="status"
              className="rounded-panel border border-line bg-surface p-6 text-center"
            >
              <p className="text-[13px]">No API keys yet.</p>
              <p className="mt-1 text-[12px] text-muted">
                Create one above for any client that calls the public API.
              </p>
            </div>
          )
          : (
            <DataTable
              label="API keys"
              columns={columns}
              rows={tokens}
              rowId={(token) => token.id}
            />
          )}
      </div>
    </div>
  );
}

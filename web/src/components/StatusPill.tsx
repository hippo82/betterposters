import { ChevronDown } from "lucide-react";

/** The states a poster row can be in. `no-imdb` is the dead end: without an
 * IMDb id there is no source to fetch from, so nothing can ever move it.
 * `missing-source` is a skip the server records with a message, so it must not
 * wear the failure colour: the label, not the hue, says what happened. */
export type ItemState =
  | "ok"
  | "error"
  | "pending"
  | "no-imdb"
  | "missing-source";

const STYLES: Record<ItemState, { label: string; text: string; dot: string }> =
  {
    ok: { label: "OK", text: "text-ok", dot: "bg-ok" },
    error: { label: "Error", text: "text-danger", dot: "bg-danger" },
    pending: { label: "Pending", text: "text-muted", dot: "bg-muted" },
    "no-imdb": { label: "no IMDb id", text: "text-muted", dot: "bg-muted" },
    "missing-source": {
      label: "No poster at source",
      text: "text-muted",
      dot: "bg-muted",
    },
  };

interface StatusPillProps {
  state: ItemState;
  /** The stored error; the pill becomes the disclosure that reveals it. */
  error?: string | null;
  expanded?: boolean;
  onToggle?: () => void;
  /** Id of the detail row this pill controls. */
  controls?: string;
}

/**
 * One row's poster state. The label is always text, so the colour is an
 * accent rather than the signal. With an error the pill is a button that
 * expands the full message; its accessible name carries that message too, so
 * the reason is reachable without expanding or hovering. That button is a
 * control, so its boundary uses the 3:1 `--border` token; the decorative
 * `--border-subtle` stays on the states that are not interactive.
 */
export function StatusPill({
  state,
  error,
  expanded = false,
  onToggle,
  controls,
}: StatusPillProps) {
  const style = STYLES[state];
  const showsError = Boolean(error) && Boolean(onToggle);
  const content = (
    <>
      <span
        aria-hidden="true"
        className={`size-1.5 shrink-0 rounded-full ${style.dot}`}
      />
      <span>{style.label}</span>
      {showsError
        ? (
          <ChevronDown
            aria-hidden="true"
            className={`size-3 transition-transform duration-150 ${
              expanded ? "rotate-180" : ""
            }`}
          />
        )
        : null}
    </>
  );
  const shape =
    `inline-flex min-h-[24px] items-center gap-1.5 rounded-full border bg-surface px-2 text-[11px] ${style.text}`;

  if (!showsError) {
    return <span className={`${shape} border-line-subtle`}>{content}</span>;
  }
  return (
    <button
      type="button"
      onClick={onToggle}
      aria-expanded={expanded}
      aria-controls={expanded ? controls : undefined}
      aria-label={`${style.label}: ${error}. ${
        expanded ? "Hide" : "Show"
      } the error message`}
      className={`${shape} border-line hover:border-accent`}
    >
      {content}
    </button>
  );
}

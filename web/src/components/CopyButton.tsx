import { useEffect, useState } from "react";

type CopyState = "idle" | "copied" | "failed";

const BUTTON =
  "inline-flex min-h-11 items-center justify-center rounded-panel border px-2.5 text-[12px] transition-colors duration-150 ease-out active:scale-[0.98] disabled:cursor-not-allowed disabled:opacity-50 md:min-h-8";
const SECONDARY =
  `${BUTTON} border-line bg-surface text-ink hover:border-accent`;
const PRIMARY =
  `${BUTTON} border-accent-strong bg-accent-strong font-medium text-white hover:bg-accent-strong-hover`;

/**
 * Clipboard write with a fallback for browsers that gate `navigator.clipboard`
 * behind a permission or a secure context (the console may be served over
 * plain HTTP on a LAN address).
 */
async function copyText(text: string): Promise<boolean> {
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // fall through to the selection-based path
    }
  }
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.style.position = "fixed";
  area.style.top = "0";
  area.style.opacity = "0";
  document.body.appendChild(area);
  try {
    area.select();
    return document.execCommand("copy") === true;
  } catch {
    return false;
  } finally {
    area.remove();
  }
}

interface CopyButtonProps {
  text: string;
  /** Accessible name; several Copy buttons coexist, so each says what it copies. */
  description: string;
  /** `primary` when copying is the panel's main action, e.g. a fresh key. */
  variant?: "primary" | "secondary";
  className?: string;
}

/** Copies a string and says so, both visibly and to a screen reader. */
export function CopyButton({
  text,
  description,
  variant = "secondary",
  className,
}: CopyButtonProps) {
  const [state, setState] = useState<CopyState>("idle");

  useEffect(() => {
    if (state === "idle") return;
    const id = window.setTimeout(() => setState("idle"), 2_000);
    return () => window.clearTimeout(id);
  }, [state]);

  const label = state === "copied"
    ? "Copied"
    : state === "failed"
    ? "Copy failed"
    : "Copy";

  return (
    <span className="inline-flex items-center gap-1.5">
      <button
        type="button"
        aria-label={description}
        onClick={() => {
          void copyText(text).then((ok) => setState(ok ? "copied" : "failed"));
        }}
        className={`${variant === "primary" ? PRIMARY : SECONDARY} ${
          state === "failed" ? "border-danger/60" : ""
        } ${className ?? ""}`}
      >
        <span aria-hidden="true">{label}</span>
      </button>
      <span role="status" className="sr-only">
        {state === "copied"
          ? "Copied to clipboard"
          : state === "failed"
          ? "Could not copy"
          : ""}
      </span>
    </span>
  );
}

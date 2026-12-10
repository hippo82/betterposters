import { type KeyboardEvent, useRef, useState } from "react";
import { Activity, Clapperboard, Database, ScrollText } from "lucide-react";
import { getStatus } from "./api";
import { usePolling } from "./hooks/usePolling";
import { Dashboard } from "./views/Dashboard";
import { Library } from "./views/Library";

const STATUS_POLL_MS = 15_000;

const TABS = [
  {
    id: "dashboard",
    label: "Dashboard",
    icon: Activity,
    blurb: "Run status, progress and the controls to start a refresh.",
  },
  {
    id: "library",
    label: "Library",
    icon: Database,
    blurb: "Every poster the last runs have touched, one row per item.",
  },
  {
    id: "logs",
    label: "Logs",
    icon: ScrollText,
    blurb: "The live process log, newest line at the bottom.",
  },
] as const;

type TabId = (typeof TABS)[number]["id"];

const CONNECTION = {
  online: { label: "Connected", dot: "bg-ok" },
  offline: { label: "Offline", dot: "bg-danger" },
  connecting: { label: "Connecting", dot: "bg-warn" },
} as const;

type Connection = keyof typeof CONNECTION;

export function App() {
  const [active, setActive] = useState<TabId>("dashboard");
  const tabRefs = useRef<Partial<Record<TabId, HTMLButtonElement | null>>>({});
  const status = usePolling(getStatus, STATUS_POLL_MS, true, ["status"]);

  const connection: Connection = status.isError
    ? "offline"
    : status.data
    ? "online"
    : "connecting";
  const indicator = CONNECTION[connection];

  function selectTab(id: TabId) {
    setActive(id);
    tabRefs.current[id]?.focus();
  }

  function onTabKeyDown(event: KeyboardEvent<HTMLDivElement>) {
    const index = TABS.findIndex((entry) => entry.id === active);
    let next = index;
    switch (event.key) {
      case "ArrowDown":
      case "ArrowRight":
        next = (index + 1) % TABS.length;
        break;
      case "ArrowUp":
      case "ArrowLeft":
        next = (index - 1 + TABS.length) % TABS.length;
        break;
      case "Home":
        next = 0;
        break;
      case "End":
        next = TABS.length - 1;
        break;
      default:
        return;
    }
    event.preventDefault();
    const target = TABS[next];
    if (target) selectTab(target.id);
  }

  return (
    <div className="grid h-dvh grid-rows-[auto_1fr] bg-canvas text-ink">
      <header className="flex h-11 items-center justify-between gap-4 border-b border-line px-3">
        <div className="flex items-center gap-2">
          <Clapperboard aria-hidden="true" className="size-4 text-accent" />
          <span className="text-[13px] font-semibold tracking-[-0.01em]">
            BetterPosters
          </span>
        </div>
        <p className="flex items-center gap-1.5 text-[12px] text-muted">
          <span
            aria-hidden="true"
            className={`size-1.5 rounded-full ${indicator.dot}`}
          />
          <span role="status">{indicator.label}</span>
        </p>
      </header>

      <div className="grid min-h-0 grid-cols-1 grid-rows-[auto_1fr] md:grid-cols-[var(--rail-width)_1fr] md:grid-rows-1">
        <nav
          aria-label="Views"
          className="border-b border-line p-2 md:border-r md:border-b-0"
        >
          <div
            role="tablist"
            onKeyDown={onTabKeyDown}
            className="flex gap-1 md:flex-col"
          >
            {TABS.map((entry) => {
              const Icon = entry.icon;
              const selected = entry.id === active;
              return (
                <button
                  key={entry.id}
                  ref={(node) => {
                    tabRefs.current[entry.id] = node;
                  }}
                  type="button"
                  role="tab"
                  id={`tab-${entry.id}`}
                  aria-selected={selected}
                  aria-controls={`panel-${entry.id}`}
                  tabIndex={selected ? 0 : -1}
                  onClick={() => setActive(entry.id)}
                  className={`flex min-h-11 items-center gap-2 rounded-panel border px-2.5 py-1.5 text-left text-[13px] transition-colors duration-150 ease-out md:min-h-8 ${
                    selected
                      ? "border-line bg-surface text-ink"
                      : "border-transparent text-muted hover:bg-surface hover:text-ink"
                  }`}
                >
                  <Icon
                    aria-hidden="true"
                    className={`size-3.5 ${selected ? "text-accent" : ""}`}
                  />
                  {entry.label}
                </button>
              );
            })}
          </div>
        </nav>

        <main className="min-h-0 min-w-0 overflow-auto">
          {TABS.map((entry) => {
            const selected = entry.id === active;
            return (
              <section
                key={entry.id}
                id={`panel-${entry.id}`}
                role="tabpanel"
                aria-labelledby={`tab-${entry.id}`}
                tabIndex={0}
                hidden={!selected}
                className="p-4 md:p-6"
              >
                <h1 className="text-[15px] font-semibold">{entry.label}</h1>
                {selected && entry.id === "dashboard" && <Dashboard />}
                {selected && entry.id === "library" && <Library />}
                {selected && entry.id === "logs" && (
                  <>
                    <p className="mt-2 max-w-[65ch] text-[13px] text-muted">
                      {entry.blurb}
                    </p>
                    <p className="mt-4 max-w-[65ch] text-[13px] text-muted">
                      This view is not built yet. The next changes replace this
                      panel with the real interface.
                    </p>
                  </>
                )}
              </section>
            );
          })}
        </main>
      </div>
    </div>
  );
}

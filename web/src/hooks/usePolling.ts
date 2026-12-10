import {
  type QueryKey,
  useQuery,
  type UseQueryResult,
} from "@tanstack/react-query";
import { useEffect, useState } from "react";

/**
 * True while the document is visible. Polling is paused when the tab is in
 * the background so a forgotten console does not keep hitting the server.
 */
function useDocumentVisible(): boolean {
  const [visible, setVisible] = useState(
    () => document.visibilityState !== "hidden",
  );

  useEffect(() => {
    const onChange = () => setVisible(document.visibilityState !== "hidden");
    document.addEventListener("visibilitychange", onChange);
    return () => document.removeEventListener("visibilitychange", onChange);
  }, []);

  return visible;
}

/**
 * Poll `fetchFn` every `intervalMs` through TanStack Query.
 *
 * `enabled: false` (or a hidden tab) stops the interval and disables the
 * query; data already fetched is kept, and the next visible render refetches.
 *
 * The cache key defaults to the function's name, which is only unique for
 * module-level functions. A caller that closes over parameters must pass its
 * own `queryKey`, otherwise two different queries share one cache entry.
 */
export function usePolling<T>(
  fetchFn: (signal?: AbortSignal) => Promise<T>,
  intervalMs: number,
  enabled = true,
  queryKey: QueryKey = [fetchFn.name || "poll"],
): UseQueryResult<T, Error> {
  const visible = useDocumentVisible();
  const active = enabled && visible;

  return useQuery<T, Error>({
    queryKey,
    queryFn: ({ signal }) => fetchFn(signal),
    enabled: active,
    refetchInterval: active ? intervalMs : false,
    refetchIntervalInBackground: false,
  });
}

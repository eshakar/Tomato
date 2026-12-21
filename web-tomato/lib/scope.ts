"use client";

import { useSearchParams } from "next/navigation";
import { useCallback, useMemo } from "react";

export const RANGES = {
  "1h": { label: "Last hour", hours: 1 },
  "24h": { label: "Last 24 hours", hours: 24 },
  "7d": { label: "Last 7 days", hours: 24 * 7 },
  "30d": { label: "Last 30 days", hours: 24 * 30 },
} as const;
export type Range = keyof typeof RANGES;

export interface Scope {
  team: string | undefined;
  range: Range;
  trace: string | null;
  /** For report endpoints. Worked out on each call, so a live view moves along with time. */
  query: () => { from: string; team_id?: string };
  /** Changes some parameters in the address. null removes one. */
  set: (changes: Record<string, string | null>) => void;
  /** A link to another page that keeps the team and the range. */
  href: (path: string, more?: Record<string, string>) => string;
}

/** Team, time range and open trace live in the address, so a view can be shared as a link. */
export function useScope(): Scope {
  const params = useSearchParams();
  const team = params.get("team") ?? undefined;
  const wanted = params.get("range") ?? "24h";
  const range: Range = wanted in RANGES ? (wanted as Range) : "24h";
  const trace = params.get("trace");

  const set = useCallback((changes: Record<string, string | null>) => {
    const next = new URLSearchParams(window.location.search);
    for (const [name, value] of Object.entries(changes)) {
      if (value === null) next.delete(name);
      else next.set(name, value);
    }
    const text = next.toString();
    // Not router.replace: that asks the server for the page again and drops what was typed into it.
    window.history.replaceState(null, "", text ? `?${text}` : window.location.pathname);
  }, []);

  return useMemo(
    () => ({
      team,
      range,
      trace,
      query: () => ({
        from: new Date(Date.now() - RANGES[range].hours * 3_600_000).toISOString(),
        ...(team ? { team_id: team } : {}),
      }),
      set,
      href: (target, more = {}) => {
        const next = new URLSearchParams(more);
        if (team) next.set("team", team);
        if (range !== "24h") next.set("range", range);
        const text = next.toString();
        return text ? `${target}?${text}` : target;
      },
    }),
    [team, range, trace, set],
  );
}

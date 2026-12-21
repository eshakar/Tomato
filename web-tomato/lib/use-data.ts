"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import { messageOf } from "./api/client";

interface Kept<T> {
  key: string;
  data: T | null;
  error: string | null;
  at: number | null;
}

export interface Loaded<T> {
  data: T | null;
  error: string | null;
  /** When the data was read. With an error beside it, the data is out of date. */
  at: number | null;
  /** The data belongs to an earlier key, and the new one is on its way. */
  pending: boolean;
  refresh: () => void;
}

/**
 * Reads data again whenever `key` changes, and every `every` milliseconds. A null key reads nothing.
 * With `keep`, the previous key's data stays until the new data arrives.
 */
export function useData<T>(
  key: string | null,
  load: () => Promise<T>,
  { every, keep = false }: { every?: number; keep?: boolean } = {},
): Loaded<T> {
  const [kept, setKept] = useState<Kept<T> | null>(null);
  const [turn, setTurn] = useState(0);
  const loader = useRef(load);
  useEffect(() => {
    loader.current = load;
  });

  useEffect(() => {
    if (key === null) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;

    async function run(current: string) {
      try {
        const data = await loader.current();
        if (stopped) return;
        setKept({ key: current, data, error: null, at: Date.now() });
      } catch (cause) {
        if (stopped) return;
        const error = messageOf(cause);
        setKept((before) =>
          before?.key === current
            ? { ...before, error }
            : { key: current, data: null, error, at: null },
        );
      }
      if (every) timer = setTimeout(() => void again(current), every);
    }

    async function again(current: string) {
      // Nobody is looking at a hidden tab, so it stops asking until it is seen again.
      if (document.hidden) {
        await new Promise((seen) => {
          document.addEventListener("visibilitychange", seen, { once: true });
        });
      }
      if (!stopped) await run(current);
    }

    void run(key);
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [key, every, turn]);

  const refresh = useCallback(() => setTurn((value) => value + 1), []);
  const current = kept !== null && kept.key === key;
  const usable = current || keep;
  return {
    data: usable ? (kept?.data ?? null) : null,
    error: current ? kept.error : null,
    at: usable ? (kept?.at ?? null) : null,
    pending: key !== null && !current,
    refresh,
  };
}

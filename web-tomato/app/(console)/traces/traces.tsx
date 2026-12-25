"use client";

import { useSearchParams } from "next/navigation";
import { useState } from "react";

import styles from "@/components/filters.module.scss";
import { Glass } from "@/components/glass";
import { TraceTable } from "@/components/trace-table";
import { Button, Data, Empty, Field, Notice, PageHead, ui } from "@/components/ui";
import { control, read } from "@/lib/api/client";
import { useScope } from "@/lib/scope";
import { useData } from "@/lib/use-data";

const FILTERS = {
  outcome: { label: "Result", options: { ok: "Answered", refused: "Turned away", failed: "Failed", cancelled: "Caller left" } },
  provider: { label: "Provider", options: { groq: "Groq", gemini: "Gemini" } },
  cache: { label: "Cache", options: { hit: "Hit", miss: "Miss", bypass: "Bypassed" } },
  fallback: { label: "Fallback", options: { true: "Needed one", false: "First choice answered" } },
} as const;
const NAMES = [...Object.keys(FILTERS), "run"];

function pick<T extends string>(value: string | null, options: Record<T, string>): T | undefined {
  return value !== null && value in options ? (value as T) : undefined;
}

export function Traces() {
  const params = useSearchParams();
  const scope = useScope();
  const run = params.get("run");
  const wanted = {
    outcome: pick(params.get("outcome"), FILTERS.outcome.options),
    provider: pick(params.get("provider"), FILTERS.provider.options),
    cache_result: pick(params.get("cache"), FILTERS.cache.options),
    fallback: { true: true, false: false }[params.get("fallback") ?? ""],
    agent_run_id: run ?? undefined,
  };
  const filter = JSON.stringify([scope.team, scope.range, wanted]);
  const [page, setPage] = useState({ filter, cursor: null as string | null });
  const cursor = page.filter === filter ? page.cursor : null;
  const filtered = NAMES.some((name) => params.has(name));

  const traces = useData(
    `traces ${filter} ${cursor}`,
    () =>
      read(
        control.GET("/api/admin/traces", {
          params: { query: { ...scope.query(), ...wanted, limit: 50, cursor: cursor ?? undefined } },
        }),
      ),
    // An older page stands still. The newest one follows along.
    { every: cursor ? undefined : 10_000, keep: true },
  );
  const clear = () => scope.set(Object.fromEntries(NAMES.map((name) => [name, null])));

  return (
    <>
      <PageHead question="Why was this request slow, expensive or rerouted?">
        Open a request to see every attempt, what it cost and why the next model was tried.
      </PageHead>
      <div className={styles.filters}>
        {Object.entries(FILTERS).map(([name, { label, options }]) => (
          <Field key={name} label={label}>
            {(props) => (
              <select
                {...props}
                value={params.get(name) ?? ""}
                onChange={(event) => scope.set({ [name]: event.target.value || null })}
              >
                <option value="">Any</option>
                {Object.entries(options).map(([value, text]) => (
                  <option key={value} value={value}>{text}</option>
                ))}
              </select>
            )}
          </Field>
        ))}
        {filtered && <Button onClick={clear}>Clear filters</Button>}
      </div>
      {run && (
        <Notice>
          <p>Only requests made by agent run {run.slice(0, 8)}.</p>
        </Notice>
      )}
      <Glass>
        <section>
          <Data of={traces} label="Loading requests">
            {(data) => (
              <>
                {data.items.length > 0 ? (
                  <TraceTable traces={data.items} label="Requests" withDate={scope.range !== "1h"} />
                ) : (
                  <Empty>
                    <p>
                      {filtered
                        ? "No request in this period matches these filters."
                        : "No requests in this period. Choose a longer one above."}
                    </p>
                  </Empty>
                )}
                <div className={ui.actions} style={{ marginTop: 16 }}>
                  {cursor && <Button onClick={() => setPage({ filter, cursor: null })}>Newest</Button>}
                  {data.next_cursor && (
                    <Button onClick={() => setPage({ filter, cursor: data.next_cursor })}>Older</Button>
                  )}
                </div>
              </>
            )}
          </Data>
        </section>
      </Glass>
    </>
  );
}

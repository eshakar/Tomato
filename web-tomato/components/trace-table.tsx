"use client";

import type { Schemas } from "@/lib/api/client";
import { clock, inr, moment, ms, words } from "@/lib/format";
import { useScope } from "@/lib/scope";

import { usePlatform } from "./shell";
import styles from "./trace-table.module.scss";
import { Button, Scroller, State, ui } from "./ui";

type Trace = Schemas["TraceView"];

export function Outcome({ trace }: { trace: Pick<Trace, "outcome" | "fallback" | "error_code" | "cache_result"> }) {
  if (trace.outcome !== "ok") {
    return (
      <State is={trace.outcome === "failed" ? "bad" : "off"}>
        {trace.error_code ? words(trace.error_code) : trace.outcome}
      </State>
    );
  }
  if (trace.cache_result === "hit") return <State is="good">From cache</State>;
  return <State is="good">{trace.fallback ? "Answered by fallback" : "Answered"}</State>;
}

/** `brief` is for narrow places. The rest is one click away. */
export function TraceTable({
  traces,
  label,
  withDate = false,
  brief = false,
}: {
  traces: Trace[];
  label: string;
  withDate?: boolean;
  brief?: boolean;
}) {
  const { set, team } = useScope();
  const { teamName } = usePlatform();
  return (
    <Scroller label={label}>
      <table className={`${ui.table} ${styles.table}`}>
        <thead>
          <tr>
            <th scope="col">Started</th>
            <th scope="col">Result</th>
            {!team && !brief && <th scope="col" className={styles.wide}>Team</th>}
            <th scope="col" className={styles.wide}>Model</th>
            {!brief && <th scope="col" className={`${ui.number} ${styles.wide}`}>Cost</th>}
            {!brief && <th scope="col" className={ui.number}>Took</th>}
          </tr>
        </thead>
        <tbody>
          {traces.map((trace) => {
            const started = withDate ? moment(trace.started_at) : clock(trace.started_at);
            return (
              <tr key={trace.request_id} onClick={() => set({ trace: trace.request_id })}>
                <td>
                  {/* The row is a shortcut for the mouse. This button is what the keyboard uses. */}
                  <Button tone="quiet" aria-label={`Open the request from ${started}`}>
                    {started}
                  </Button>
                </td>
                <td className={styles.result}>
                  <Outcome trace={trace} />
                </td>
                {!team && !brief && (
                  <td className={`${styles.wide} ${styles.team}`}>{teamName(trace.team_id)}</td>
                )}
                <td className={`${styles.wide} ${styles.model}`}>{trace.model ?? "None"}</td>
                {!brief && <td className={`${ui.number} ${styles.wide}`}>{inr(trace.cost_inr)}</td>}
                {!brief && <td className={ui.number}>{ms(trace.total_ms)}</td>}
              </tr>
            );
          })}
        </tbody>
      </table>
    </Scroller>
  );
}

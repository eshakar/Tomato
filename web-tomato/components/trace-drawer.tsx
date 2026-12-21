"use client";

import Link from "next/link";
import type { ReactNode } from "react";

import { control, read, type Schemas } from "@/lib/api/client";
import { type Attempt, explainTrace } from "@/lib/explain";
import { count, inr, moment, ms, percent, words } from "@/lib/format";
import { useScope } from "@/lib/scope";
import { useData } from "@/lib/use-data";

import { Drawer } from "./drawer";
import { RouteTimeline } from "./route-timeline";
import { usePlatform } from "./shell";
import styles from "./trace-drawer.module.scss";
import { Outcome } from "./trace-table";
import { Data, Scroller, SectionHead, ui } from "./ui";

interface Decision {
  considered?: { model: string; rank?: number; skipped?: string }[];
  breaker_open?: string[];
  over_limit?: string[];
}

export function TraceDrawer({ requestId, onClose }: { requestId: string; onClose: () => void }) {
  // Traces are stored a moment after the reply, and a late charge can still arrive.
  const trace = useData(
    `trace ${requestId}`,
    () =>
      read(
        control.GET("/api/admin/traces/{request_id}", {
          params: { path: { request_id: requestId } },
        }),
      ),
    { every: 5_000 },
  );
  const spent = Number(trace.data?.ledger_inr ?? 0);
  return (
    <Drawer
      title={spent > 0 ? "Why did this request cost what it did?" : "What happened to this request?"}
      onClose={onClose}
    >
      <Data of={trace} label="Loading the request">
        {(data) => <Body trace={data} />}
      </Data>
    </Drawer>
  );
}

function Body({ trace }: { trace: Schemas["TraceDetail"] }) {
  const { teamName } = usePlatform();
  const { href } = useScope();
  const attempts = trace.attempts as unknown as Attempt[];
  const decision = trace.decision as Decision;
  const considered = decision.considered ?? [];
  const redacted = Object.entries(trace.redactions);

  const facts: [string, ReactNode][] = [
    ["Request ID", trace.request_id],
    ["Started", moment(trace.started_at)],
    ["Team", teamName(trace.team_id)],
    ["Key", trace.key_prefix ? `${trace.key_prefix}…` : "None"],
    ["Asked for", trace.requested_model ?? "A name Tomato does not know, so the team's route chose"],
    ["Route rule", trace.strategy ? words(trace.strategy) : "Not used"],
    [
      "Cache",
      trace.cache_result
        ? `${words(trace.cache_result)}${trace.cache_reason ? `: ${words(trace.cache_reason)}` : ""}${
            trace.cache_similarity === null ? "" : `, ${percent(trace.cache_similarity)} similar`
          }`
        : "Not checked",
    ],
    ["First token", trace.streamed ? ms(trace.first_token_ms) : "Not streamed"],
    [
      "Removed before sending",
      redacted.length > 0 ? redacted.map(([kind, times]) => `${count(times)} ${words(kind)}`).join(", ") : "Nothing",
    ],
  ];
  if (trace.prompt_version) facts.push(["Prompt", trace.prompt_version]);
  if (trace.chaos) facts.push(["Chaos test", `${trace.chaos} was made to fail`]);
  if (trace.agent_run_id) {
    facts.push([
      "Agent run",
      <Link key="run" href={href("/traces", { run: trace.agent_run_id })}>
        All requests in run {trace.agent_run_id.slice(0, 8)}
      </Link>,
    ]);
  }

  return (
    <div className={styles.body}>
      <ul className={styles.why}>
        {explainTrace(trace).map((line) => (
          <li key={line}>{line}</li>
        ))}
      </ul>
      <dl className={styles.figures}>
        <div>
          <dt>Result</dt>
          <dd><Outcome trace={trace} /></dd>
        </div>
        <div>
          <dt>Took</dt>
          <dd>{ms(trace.total_ms)}</dd>
        </div>
        <div>
          <dt>Charged</dt>
          <dd>{inr(trace.ledger_inr)}</dd>
        </div>
        <div>
          <dt>Tokens in, out</dt>
          <dd>{count(trace.input_tokens)}, {count(trace.output_tokens)}</dd>
        </div>
      </dl>

      <RouteTimeline attempts={attempts} total={trace.total_ms} />

      {trace.ledger.length > 0 && (
        <section>
          <SectionHead title="What the ledger holds" />
          <Scroller label="Ledger entries">
            <table className={ui.table}>
              <thead>
                <tr>
                  <th scope="col">Entry</th>
                  <th scope="col">Model</th>
                  <th scope="col" className={ui.number}>In</th>
                  <th scope="col" className={ui.number}>Out</th>
                  <th scope="col" className={ui.number}>Held</th>
                  <th scope="col" className={ui.number}>Charged</th>
                </tr>
              </thead>
              <tbody>
                {trace.ledger.map((line, index) => (
                  <tr key={index}>
                    <td>{words(line.entry)}{line.reason ? `, ${words(line.reason)}` : ""}</td>
                    <td>{line.model}</td>
                    <td className={ui.number}>{line.input_tokens === null ? "" : count(line.input_tokens)}</td>
                    <td className={ui.number}>{line.output_tokens === null ? "" : count(line.output_tokens)}</td>
                    <td className={ui.number}>{signed(line.hold_inr)}</td>
                    <td className={ui.number}>{signed(line.spend_inr)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </Scroller>
        </section>
      )}

      {considered.length > 0 && (
        <section>
          <SectionHead title="How the route was chosen" />
          <dl className={styles.facts}>
            {considered.map((option) => (
              <Option key={option.model} option={option} decision={decision} />
            ))}
          </dl>
        </section>
      )}

      <section>
        <SectionHead title="Details" />
        <dl className={styles.facts}>
          {facts.map(([name, value]) => (
            <div key={name} style={{ display: "contents" }}>
              <dt>{name}</dt>
              <dd>{value}</dd>
            </div>
          ))}
        </dl>
      </section>
    </div>
  );
}

function signed(value: string): string {
  const amount = Number(value);
  return amount < 0 ? `−${inr(-amount)}` : inr(amount);
}

function Option({ option, decision }: { option: { model: string; rank?: number; skipped?: string }; decision: Decision }) {
  let note = option.skipped ? `Left out: ${words(option.skipped)}` : `Choice ${option.rank ?? "unranked"}`;
  if (decision.breaker_open?.includes(option.model)) note += ", passed over because it kept failing";
  if (decision.over_limit?.includes(option.model)) note += ", passed over because of the budget";
  return (
    <>
      <dt>{option.model}</dt>
      <dd>{note}</dd>
    </>
  );
}

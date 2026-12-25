"use client";

import Link from "next/link";
import { useState } from "react";

import { CountUp } from "@/components/count-up";
import { Glass } from "@/components/glass";
import { LatencyChart } from "@/components/latency-chart";
import { usePlatform } from "@/components/shell";
import { TraceTable } from "@/components/trace-table";
import { Data, Empty, Meter, PageHead, SectionHead, State, ui } from "@/components/ui";
import { type Fruit, Vine } from "@/components/vine";
import { control, messageOf, read, type Schemas } from "@/lib/api/client";
import { PROVIDERS } from "@/lib/explain";
import { count, day, inr, ms, percent, percents, plural, short, words } from "@/lib/format";
import { type Range, RANGES, useScope } from "@/lib/scope";
import { useData } from "@/lib/use-data";

import styles from "./overview.module.scss";

const BUCKET: Record<Range, number> = { "1h": 60, "24h": 1_800, "7d": 14_400, "30d": 86_400 };

export function Overview() {
  const scope = useScope();
  const { team, range } = scope;
  const { teamName } = usePlatform();
  const key = `${team ?? ""} ${range}`;
  const often = { every: 15_000, keep: true };

  const summary = useData(`summary ${key}`, () =>
    read(control.GET("/api/admin/metrics/summary", { params: { query: scope.query() } })), often);
  const series = useData(`series ${key}`, () =>
    read(
      control.GET("/api/admin/metrics/series", {
        params: { query: { ...scope.query(), bucket_seconds: BUCKET[range] } },
      }),
    ), often);
  const providers = useData(`providers ${key}`, () =>
    read(control.GET("/api/admin/metrics/providers", { params: { query: scope.query() } })), often);
  const spend = useData(`spend ${key}`, () =>
    read(control.GET("/api/admin/metrics/spend", { params: { query: { ...scope.query(), limit: 8 } } })), often);
  const budgets = useData(`budgets ${team ?? ""}`, () =>
    read(
      control.GET("/api/admin/metrics/budgets", {
        params: { query: team ? { team_id: team } : { limit: 200 } },
      }),
    ), often);
  const live = useData(`live ${key}`, () =>
    read(control.GET("/api/admin/traces", { params: { query: { ...scope.query(), limit: 12 } } })),
    { every: 4_000, keep: true });

  return (
    <>
      <div className={styles.wire}>
        <PageHead question="Are answers fast, and is there budget left?">
          {summary.data && <Answer summary={summary.data} />}
        </PageHead>
        {/* After the figures, never before them. */}
        {summary.data && series.data && budgets.data && (
          <Vine kind="row" fruits={fruitsOf(budgets.data, team)} className={styles.vine} />
        )}
      </div>

      <Glass className={styles.sheet}>
        <section className={styles.chart}>
          <SectionHead title={`Response time, ${RANGES[range].label.toLowerCase()}`} />
          <Data of={series} label="Loading response times">
            {(data) =>
              data.buckets.some((bucket) => bucket.total_ms.count > 0) ? (
                <LatencyChart series={data} />
              ) : (
                <Empty>
                  <p>
                    No requests in this period. Choose a longer one above, or send a request with a
                    team key.
                  </p>
                  <Link className={ui.button} href={scope.href("/teams")}>
                    Get a team key
                  </Link>
                </Empty>
              )
            }
          </Data>
        </section>
        <div className={styles.side}>
          <section>
            <SectionHead title="Provider health">
              <Link className={ui.small} href={scope.href("/providers")}>
                Details
              </Link>
            </SectionHead>
            <Data of={providers} label="Loading providers">
              {(data) => <Health models={data.models} />}
            </Data>
          </section>
          <section aria-label="Budget left this month">
            <SectionHead title="Budget left this month" />
            <Data of={budgets} label="Loading budgets">
              {(data) => <Budgets budgets={data} team={team} changed={budgets.refresh} />}
            </Data>
          </section>
        </div>
        <section className={styles.spend}>
          <SectionHead title="Who spends the most">
            {spend.data && (
              <p className={styles.total}>
                <CountUp to={Number(spend.data.total_inr)} format={inr} />
              </p>
            )}
          </SectionHead>
          <Data of={spend} label="Loading spending">
            {(data) => <Spend spend={data} />}
          </Data>
        </section>
        <section className={styles.latest}>
          <SectionHead title="Latest requests">
            <Link className={ui.small} href={scope.href("/traces")}>
              Search all requests
            </Link>
          </SectionHead>
          <Data of={live} label="Loading requests">
            {(data) =>
              data.items.length > 0 ? (
                <TraceTable traces={data.items} label="Latest requests" />
              ) : (
                <Empty>
                  <p>
                    {team ? `${teamName(team)} has` : "There are"} no requests in this period. New
                    ones appear here by themselves.
                  </p>
                </Empty>
              )
            }
          </Data>
        </section>
      </Glass>
    </>
  );
}

/** The teams closest to their limit. Each fruit is as ripe as its budget is used, and grows with what was spent. */
function fruitsOf(budgets: Schemas["BudgetsView"], team: string | undefined): Fruit[] {
  const shown = budgetsOf(budgets, team, 5);
  const most = Math.max(...shown.map((item) => Number(item.spent_inr)), 1e-9);
  return shown.map((item) => ({
    name: item.team_name,
    used: item.used,
    size: Number(item.spent_inr) / most,
    note: `${inr(item.remaining_inr)} left`,
  }));
}

function budgetsOf(budgets: Schemas["BudgetsView"], team: string | undefined, most: number) {
  return team ? budgets.teams.filter((item) => item.team_id === team) : budgets.teams.slice(0, most);
}

function Answer({ summary }: { summary: Schemas["SummaryView"] }) {
  if (summary.requests === 0) return <>Nothing was asked in this period.</>;
  const parts = [
    `${plural(summary.requests, "request")}, half answered within ${ms(summary.total_ms.p50)}.`,
    summary.failed > 0
      ? `${count(summary.failed)} failed (${percent(summary.error_rate)}).`
      : "None failed.",
  ];
  if (summary.fallbacks > 0) parts.push(`${plural(summary.fallbacks, "request")} needed a fallback.`);
  if (summary.cache_hits > 0) parts.push(`The cache answered ${percent(summary.cache_hit_rate)}.`);
  return <>{parts.join(" ")}</>;
}

function Health({ models }: { models: Schemas["ProviderView"][] }) {
  const providers = [...new Set(models.map((model) => model.provider))];
  return (
    <ul className={styles.rows}>
      {providers.map((provider) => {
        const own = models.filter((model) => model.provider === provider);
        const open = own.filter((model) => model.breaker === "open").length;
        const unknown = own.every((model) => model.breaker === "unknown");
        const calls = own.reduce((sum, model) => sum + model.calls, 0);
        const failed = own.reduce((sum, model) => sum + model.failed, 0);
        return (
          <li key={provider}>
            <p className={styles.row}>
              <span>{PROVIDERS[provider] ?? provider}</span>
              {open > 0 ? (
                <State is="bad">{open === own.length ? "Paused" : `${open} of ${own.length} models paused`}</State>
              ) : unknown ? (
                <State is="off">Unknown</State>
              ) : (
                <State is="good">Taking calls</State>
              )}
            </p>
            <p className={`${ui.soft} ${ui.small}`}>
              {calls === 0 ? "No calls in this period" : `${plural(calls, "call")}, ${count(failed)} failed`}
            </p>
          </li>
        );
      })}
    </ul>
  );
}

function Budgets({
  budgets,
  team,
  changed,
}: {
  budgets: Schemas["BudgetsView"];
  team: string | undefined;
  changed: () => void;
}) {
  const { href } = useScope();
  const shown = budgetsOf(budgets, team, 4);
  if (shown.length === 0) {
    return (
      <Empty>
        <p>{team ? "This team has no monthly budget of its own here." : "There are no active teams yet."}</p>
        {!team && (
          <Link className={ui.button} href={href("/teams")}>
            Add a team
          </Link>
        )}
      </Empty>
    );
  }
  const hidden = budgets.teams.length - shown.length;
  return (
    <>
      <ul className={styles.rows}>
        {shown.map((item) => (
          <li key={item.team_id}>
            <p className={styles.row}>
              <span title={item.team_name}>{item.team_name}</span>
              <span>{inr(item.remaining_inr)} left</span>
            </p>
            <Meter used={item.used} label={`Budget used by ${item.team_name}`} />
            {item.alerts && <AlertLine item={item} alerts={item.alerts} changed={changed} />}
          </li>
        ))}
      </ul>
      <p className={`${ui.soft} ${ui.small}`}>
        {!team && hidden > 0 && `Closest to their limit. ${plural(hidden, "more team")} not shown. `}
        Resets on {day(budgets.resets_at)}.
      </p>
      {!team && <EvaluatorPool pool={budgets.evaluators} />}
    </>
  );
}

/** A team's spend alerts, and the administrator's switch for them. */
function AlertLine({
  item,
  alerts,
  changed,
}: {
  item: Schemas["TeamBudget"];
  alerts: Schemas["BudgetAlerts"];
  changed: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const latest = alerts.latest;
  const switchTo = async (enabled: boolean) => {
    setBusy(true);
    setProblem(null);
    try {
      await read(
        control.PATCH("/api/admin/teams/{team_id}/alerts", {
          params: { path: { team_id: item.team_id } },
          body: { enabled },
        }),
      );
      changed();
    } catch (cause) {
      setProblem(messageOf(cause));
    } finally {
      setBusy(false);
    }
  };
  return (
    <p className={`${styles.alertLine} ${ui.small}`}>
      <span>
        {!alerts.enabled
          ? "Alerts off"
          : alerts.thresholds.length
            ? `Alerts at ${percents(alerts.thresholds)}`
            : "No alerts set"}
        {latest &&
          `. Last: ${latest.test ? "a test" : `${latest.threshold}%`}, ${
            latest.state === "delivered" ? "delivered" : latest.state === "failed" ? "not delivered" : "being sent"
          }`}
      </span>
      <button
        type="button"
        className={ui.button}
        disabled={busy}
        aria-label={`Switch alerts ${alerts.enabled ? "off" : "on"} for ${item.team_name}`}
        onClick={() => void switchTo(!alerts.enabled)}
      >
        {alerts.enabled ? "Switch alerts off" : "Switch alerts on"}
      </button>
      {problem && <span role="alert">{problem}</span>}
    </p>
  );
}

function EvaluatorPool({ pool }: { pool: Schemas["EvaluatorPool"] }) {
  if (Number(pool.budget_inr) === 0 && pool.active_teams === 0) return null;
  return (
    <p className={`${ui.soft} ${ui.small}`}>
      Evaluator teams share {inr(pool.budget_inr)}: {inr(pool.remaining_inr)} left,{" "}
      {plural(pool.active_teams, "active team")}
      {pool.expired_teams > 0 && `, ${plural(pool.expired_teams, "expired team")} waiting for cleanup`}.
    </p>
  );
}

function Spend({ spend }: { spend: Schemas["SpendView"] }) {
  if (spend.teams.length === 0) {
    return (
      <Empty>
        <p>Nothing was spent in this period.</p>
      </Empty>
    );
  }
  const most = Math.max(...spend.teams.map((team) => Number(team.spend_inr)), 1e-9);
  return (
    <table className={`${ui.table} ${styles.spenders}`}>
      <thead>
        <tr>
          <th scope="col">Team</th>
          <th scope="col" className={ui.number}>Tokens</th>
          <th scope="col" className={ui.number}>Spent</th>
        </tr>
      </thead>
      <tbody>
        {spend.teams.map((team) => (
          <tr key={team.team_id}>
            <th scope="row">
              {team.team_name}
              {team.team_kind !== "standard" && (
                <span className={`${ui.soft} ${ui.small}`}> ({words(team.team_kind)})</span>
              )}
              <span
                aria-hidden="true"
                className={styles.share}
                style={{ width: `${(Number(team.spend_inr) / most) * 100}%` }}
              />
            </th>
            <td className={ui.number}>{short(team.spend_tokens)}</td>
            <td className={ui.number}>{inr(team.spend_inr)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

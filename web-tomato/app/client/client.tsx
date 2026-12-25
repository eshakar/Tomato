"use client";

import { motion, MotionConfig } from "framer-motion";
import { type FormEvent, type ReactNode, useCallback, useEffect, useState, useSyncExternalStore } from "react";

import { Glass } from "@/components/glass";
import { LatencyChart } from "@/components/latency-chart";
import { Button } from "@/components/ui";
import { Vine } from "@/components/vine";
import { ApiError, client, messageOf, read, type Schemas } from "@/lib/api/client";
import { count, day, inr, moment, ms, percent, plural, words } from "@/lib/format";
import { useData } from "@/lib/use-data";

import styles from "./client.module.scss";
import { SpendAlerts } from "./alerts";
import { Keys, type Load, TeamSettings } from "./manage";

type Signed = Schemas["ClientView"];
type Usage = Schemas["ClientUsage"];
type Spend = Schemas["ClientSpend"];
type Trace = Schemas["TraceView"];

const RANGES = [
  { name: "24 hours", hours: 24 },
  { name: "7 days", hours: 24 * 7 },
  { name: "30 days", hours: 24 * 30 },
] as const;
type Range = (typeof RANGES)[number]["name"];

/** What a team that calls the gateway sees: its own month, its requests and its keys. */
export function ClientDashboard() {
  const [team, setTeam] = useState<Signed | null | undefined>(undefined);
  const [problem, setProblem] = useState<string | null>(null);

  useEffect(() => {
    read(client.GET("/api/client/session"))
      .then((found) => setTeam(found ?? null))
      .catch((cause: unknown) => {
        setProblem(messageOf(cause));
        setTeam(null);
      });
  }, []);

  const forget = useCallback(() => setTeam(null), []);

  const signOut = async () => {
    await read(client.DELETE("/api/client/session")).catch(() => undefined);
    setTeam(null);
  };

  return (
    <div className={styles.page}>
      <header className={styles.top}>
        <p className={styles.mark}>Tomato API</p>
        {team && (
          <p className={styles.who}>
            <span>
              {team.team_name}, signed in with <code>{team.key_prefix}…</code>
            </span>
            <button type="button" className={styles.link} onClick={() => void signOut()}>
              Sign out
            </button>
          </p>
        )}
      </header>
      {problem && (
        <p className={styles.problem} role="alert">
          {problem}
        </p>
      )}
      {team === undefined ? (
        <p className={styles.quiet} aria-live="polite">
          Loading
        </p>
      ) : team ? (
        <Dashboard team={team} signedOut={forget} />
      ) : (
        <SignIn signedIn={setTeam} />
      )}
    </div>
  );
}

function SignIn({ signedIn }: { signedIn: (team: Signed) => void }) {
  const [key, setKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      signedIn(await read(client.POST("/api/client/session", { body: { api_key: key.trim() } })));
    } catch (cause) {
      setError(messageOf(cause));
    } finally {
      setKey("");
      setBusy(false);
    }
  };

  return (
    <main className={styles.signIn}>
      <h1 className={styles.title}>See your team&apos;s usage</h1>
      <p>Spending this month, your requests and how fast they were answered.</p>
      <form onSubmit={(event) => void submit(event)} className={styles.signInForm}>
        <label htmlFor="api-key">One of your team&apos;s API keys</label>
        <input
          id="api-key"
          type="password"
          autoComplete="off"
          spellCheck={false}
          value={key}
          maxLength={128}
          placeholder="tmt_…"
          onChange={(event) => setKey(event.target.value)}
          aria-describedby={error ? "key-error" : "key-help"}
        />
        <p id="key-help" className={styles.quiet}>
          The key is checked once and not kept. This browser stays signed in for 12 hours.
        </p>
        {error && (
          <p id="key-error" className={styles.problem} role="alert">
            {error}
          </p>
        )}
        <Button type="submit" tone="primary" busy={busy} disabled={!key.trim()}>
          Sign in
        </Button>
      </form>
    </main>
  );
}

/** The range ends on the current minute, so that its key, and what is read, stays put. */
function rangeOf(range: Range, minute: number) {
  const hours = RANGES.find((r) => r.name === range)?.hours ?? 24;
  const to = new Date(minute * 60_000);
  return { from: new Date(to.getTime() - hours * 3_600_000).toISOString(), to: to.toISOString() };
}

function useMinute(): number {
  const [minute, setMinute] = useState(() => Math.ceil(Date.now() / 60_000));
  useEffect(() => {
    const timer = setInterval(() => setMinute(Math.ceil(Date.now() / 60_000)), 15_000);
    return () => clearInterval(timer);
  }, []);
  return minute;
}

function Dashboard({ team, signedOut }: { team: Signed; signedOut: () => void }) {
  const [range, setRange] = useState<Range>("7 days");
  const minute = useMinute();
  const query = rangeOf(range, minute);
  const key = `${range}:${minute}`;

  // A 401 here means the session ended: the key was revoked, or the team was paused.
  const load = useCallback(
    async <T,>(call: Promise<{ data?: T; error?: unknown; response: Response }>) => {
      try {
        return await read(call);
      } catch (cause) {
        if (cause instanceof ApiError && cause.status === 401) signedOut();
        throw cause;
      }
    },
    [signedOut],
  );
  const params = { params: { query } };
  const usage = useData("usage", () => load(client.GET("/api/client/usage")), { every: 30_000 });
  const summary = useData(key, () => load(client.GET("/api/client/summary", params)), { keep: true });
  const series = useData(key, () => load(client.GET("/api/client/series", params)), { keep: true });
  const spend = useData(key, () => load(client.GET("/api/client/spend", params)), { keep: true });

  return (
    <main>
      <h1 className={styles.srOnly}>{team.team_name}: API usage and settings</h1>
      {usage.data ? <Month usage={usage.data} team={team.team_name} /> : <Pending of={usage} label="This month" />}

      <Glass className={styles.sheet}>
        <section aria-labelledby="requests" className={styles.full}>
          <div className={styles.rangeRow}>
            <h2 id="requests" className={styles.section}>
              Requests
            </h2>
            <MotionConfig reducedMotion="user">
              <div className={styles.ranges} role="group" aria-label="Show the last">
                {RANGES.map((r) => (
                  <button
                    key={r.name}
                    type="button"
                    aria-pressed={range === r.name}
                    onClick={() => setRange(r.name)}
                  >
                    {/* One marker that slides to the chosen range. */}
                    {range === r.name && (
                      <motion.span layoutId="range" className={styles.chosen} transition={{ duration: 0.2, ease: "easeOut" }} />
                    )}
                    <span>{r.name}</span>
                  </button>
                ))}
              </div>
            </MotionConfig>
          </div>

          {summary.data ? (
            <dl className={styles.figures} aria-busy={summary.pending}>
              <Figure name="Requests" value={count(summary.data.requests)}>
                {summary.data.failed > 0
                  ? `${plural(summary.data.failed, "failure")}, ${percent(summary.data.error_rate)}`
                  : "None failed"}
              </Figure>
              <Figure name="Typical answer" value={ms(summary.data.total_ms.p50)}>
                Slowest 1 in 20: {ms(summary.data.total_ms.p95)}
              </Figure>
              <Figure name="First words, streamed" value={ms(summary.data.first_token_ms.p50)}>
                {plural(summary.data.first_token_ms.count, "stream")}
              </Figure>
              <Figure name="Answered from cache" value={percent(summary.data.cache_hit_rate)}>
                {plural(summary.data.cache_hits, "answer")} at no cost
              </Figure>
              <Figure name="Moved to another model" value={count(summary.data.fallbacks)}>
                When the first choice was down or busy
              </Figure>
            </dl>
          ) : (
            <Pending of={summary} label="Request figures" />
          )}
          {summary.data && Object.keys(summary.data.error_codes).length > 0 && (
            <p className={styles.codes}>
              Why requests did not get an answer:{" "}
              {Object.entries(summary.data.error_codes)
                .map(([code, times]) => `${words(code)} (${count(times)})`)
                .join(", ")}
            </p>
          )}
        </section>

        <section aria-labelledby="speed" className={styles.wide}>
          <h2 id="speed" className={styles.section}>
            How long answers took
          </h2>
          {series.data ? (
            series.data.buckets.some((b) => b.requests > 0) ? (
              <LatencyChart series={series.data} />
            ) : (
              <p className={styles.quiet}>No requests in the last {range}.</p>
            )
          ) : (
            <Pending of={series} label="Answer times" />
          )}
        </section>

        <section aria-labelledby="spend" className={styles.narrow}>
          <h2 id="spend" className={styles.section}>
            Spending by day
          </h2>
          {spend.data ? <Days spend={spend.data} range={range} /> : <Pending of={spend} label="Spending" />}
        </section>

        <Requests query={query} rangeKey={key} load={load} />

        <Keys load={load} changed={usage.refresh} />
        <Start />

        <TeamSettings load={load} changed={usage.refresh} />

        <SpendAlerts load={load} />
      </Glass>
    </main>
  );
}

function Pending<T>({ of, label }: { of: { error: string | null; refresh: () => void } & { data: T | null }; label: string }) {
  if (of.error)
    return (
      <p className={styles.problem} role="alert">
        {label}: {of.error}{" "}
        <button type="button" className={styles.link} onClick={of.refresh}>
          Try again
        </button>
      </p>
    );
  return (
    <p className={styles.quiet} aria-live="polite">
      Loading {label.toLowerCase()}
    </p>
  );
}

function Figure({ name, value, children }: { name: string; value: string; children: ReactNode }) {
  return (
    <div className={styles.figure}>
      <dt>{name}</dt>
      <dd className={styles.value}>{value}</dd>
      <dd className={styles.note}>{children}</dd>
    </div>
  );
}

/** The month as one strip: spent, held for calls in progress, and what is left. */
function Month({ usage, team }: { usage: Usage; team: string }) {
  const budget = Number(usage.budget_inr);
  const spent = Number(usage.spent_inr);
  const held = Number(usage.reserved_inr);
  const share = (value: number) => (budget > 0 ? Math.min(1, value / budget) : value > 0 ? 1 : 0);
  const used = share(spent + held);
  const resets = new Date(usage.resets_at).toLocaleDateString("en-IN", { day: "numeric", month: "long" });
  const state = used >= 1 ? "full" : used >= 0.8 ? "high" : "fine";
  return (
    <section className={styles.month} aria-labelledby="month" data-level={state}>
      <Vine kind="one" fruits={[{ name: team, used, size: 1, note: "" }]} className={styles.fruit} />
      <div>
        <h2 id="month" className={styles.monthTitle}>
          <span className={styles.left}>{inr(usage.remaining_inr)}</span> left of {inr(budget)} this
          month
        </h2>
        <div
          className={styles.strip}
          role="meter"
          aria-label="Share of this month's budget used or held"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={Math.round(used * 100)}
        >
          <span className={styles.spent} style={{ width: `${share(spent) * 100}%` }} />
          <span className={styles.held} style={{ width: `${(share(spent + held) - share(spent)) * 100}%` }} />
        </div>
        <ul className={styles.legend}>
          <li>
            <i className={styles.keySpent} aria-hidden="true" />
            Spent {inr(spent)}
          </li>
          <li>
            <i className={styles.keyHeld} aria-hidden="true" />
            Held for calls in progress {inr(held)}
          </li>
          <li>Resets {resets}</li>
        </ul>
        <p className={styles.limits}>
          {count(usage.rpm)} requests a minute.{" "}
          {usage.token_cap
            ? `${count(usage.spent_tokens)} of ${count(usage.token_cap)} tokens this month.`
            : `${count(usage.spent_tokens)} tokens this month.`}
          {state === "full" && " New requests are refused until the budget resets or is raised."}
          {state === "high" && " Over 80% is used or held."}
        </p>
      </div>
    </section>
  );
}

function Days({ spend, range }: { spend: Spend; range: Range }) {
  const [active, setActive] = useState<number | null>(null);
  const top = Math.max(...spend.days.map((d) => Number(d.spend_inr)), 0);
  if (top === 0) return <p className={styles.quiet}>Nothing was charged in the last {range}.</p>;
  const shown = active === null ? null : spend.days[active];
  return (
    <div className={styles.days}>
      <p className={styles.total}>
        {inr(spend.total_inr)} in the last {range}
        {shown && (
          <span className={styles.readout} aria-live="polite">
            {day(shown.day)}: {inr(shown.spend_inr)}, {plural(shown.calls, "call")}
          </span>
        )}
      </p>
      <div className={styles.bars} aria-hidden="true" onMouseLeave={() => setActive(null)}>
        {spend.days.map((d, index) => (
          <span
            key={d.day}
            className={styles.bar}
            data-active={active === index}
            onMouseEnter={() => setActive(index)}
          >
            <span style={{ height: `${Math.max((Number(d.spend_inr) / top) * 100, Number(d.spend_inr) > 0 ? 2 : 0)}%` }} />
          </span>
        ))}
      </div>
      <div className={styles.axis} aria-hidden="true">
        <span>{day(spend.days[0]?.day ?? "")}</span>
        <span>{day(spend.days.at(-1)?.day ?? "")}</span>
      </div>
      <table className={styles.table}>
        <caption className={styles.srOnly}>Spending in the last {range}, by model</caption>
        <thead>
          <tr>
            <th scope="col">Model</th>
            <th scope="col" className={styles.number}>
              Calls
            </th>
            <th scope="col" className={styles.number}>
              Tokens
            </th>
            <th scope="col" className={styles.number}>
              Spent
            </th>
          </tr>
        </thead>
        <tbody>
          {spend.models.map((m) => (
            <tr key={m.model}>
              <th scope="row">
                <code>{m.model}</code>
              </th>
              <td className={styles.number}>{count(m.calls)}</td>
              <td className={styles.number}>{count(m.tokens)}</td>
              <td className={styles.number}>{inr(m.spend_inr)}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <table className={styles.srOnly}>
        <caption>Spending in the last {range}, by day</caption>
        <tbody>
          {spend.days.map((d) => (
            <tr key={d.day}>
              <th scope="row">{day(d.day)}</th>
              <td>{inr(d.spend_inr)}</td>
              <td>{plural(d.calls, "call")}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}


function Requests({
  query,
  rangeKey,
  load,
}: {
  query: { from: string; to: string };
  rangeKey: string;
  load: Load;
}) {
  const [more, setMore] = useState<{ key: string; items: Trace[]; next: string | null } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const first = useData(
    rangeKey,
    () => load(client.GET("/api/client/requests", { params: { query: { ...query, limit: 25 } } })),
    { keep: true },
  );
  const extra = more?.key === rangeKey ? more : null;
  const items = [...(first.data?.items ?? []), ...(extra?.items ?? [])];
  const next = extra ? extra.next : (first.data?.next_cursor ?? null);

  const loadMore = async () => {
    if (!next) return;
    setError(null);
    try {
      const page = await load(
        client.GET("/api/client/requests", { params: { query: { ...query, limit: 25, cursor: next } } }),
      );
      setMore({ key: rangeKey, items: [...(extra?.items ?? []), ...page.items], next: page.next_cursor ?? null });
    } catch (cause) {
      setError(messageOf(cause));
    }
  };

  return (
    <section aria-labelledby="recent" className={styles.full}>
      <h2 id="recent" className={styles.section}>
        Recent requests
      </h2>
      {first.data === null ? (
        <Pending of={first} label="Requests" />
      ) : items.length === 0 ? (
        <p className={styles.quiet}>No requests in this range. Send one with the example below.</p>
      ) : (
        <div className={styles.scroll} role="region" aria-label="Recent requests" tabIndex={0}>
          <table className={styles.table}>
            <thead>
              <tr>
                <th scope="col">When</th>
                <th scope="col">Model</th>
                <th scope="col">Result</th>
                <th scope="col" className={styles.number}>
                  Took
                </th>
                <th scope="col" className={styles.number}>
                  Tokens in / out
                </th>
                <th scope="col" className={styles.number}>
                  Cost
                </th>
              </tr>
            </thead>
            <tbody>
              {items.map((t) => (
                <tr key={t.request_id}>
                  <td>{moment(t.started_at)}</td>
                  <td>
                    <code>{t.model ?? t.requested_model ?? "none"}</code>
                    {t.fallback && <span className={styles.tag}>fallback</span>}
                  </td>
                  <td>
                    <Result trace={t} />
                  </td>
                  <td className={styles.number}>{ms(t.total_ms)}</td>
                  <td className={styles.number}>
                    {count(t.input_tokens)} / {count(t.output_tokens)}
                  </td>
                  <td className={styles.number}>{t.cache_result === "hit" ? "cached" : inr(t.cost_inr)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {error && (
        <p className={styles.problem} role="alert">
          {error}
        </p>
      )}
      {next && (
        <button type="button" className={styles.secondary} onClick={() => void loadMore()}>
          Show 25 more
        </button>
      )}
      <p className={styles.small}>Message text is never stored, so only times, models and amounts appear here.</p>
    </section>
  );
}

function Result({ trace }: { trace: Trace }) {
  if (trace.outcome === "ok") return <span className={styles.ok}>Answered</span>;
  const why = trace.error_code ? words(trace.error_code) : trace.outcome;
  return (
    <span className={styles.bad} data-outcome={trace.outcome}>
      {trace.outcome === "refused" ? "Refused" : trace.outcome === "cancelled" ? "Cancelled" : "Failed"}: {why}
    </span>
  );
}

const nothing = () => () => undefined;

function Start() {
  const origin = useSyncExternalStore(
    nothing,
    () => globalThis.location.origin,
    () => "https://your-tomato-host",
  );
  return (
    <section aria-labelledby="start" className={styles.wide}>
      <h2 id="start" className={styles.section}>
        Calling the API
      </h2>
      <p>
        The API speaks the OpenAI chat format at <code>{origin}/v1</code>. Use <code>auto</code> to let Tomato pick
        a model, or name one.
      </p>
      <pre className={styles.code} tabIndex={0} aria-label="Example request">
        {`curl ${origin}/v1/chat/completions \\
  -H "Authorization: Bearer $TOMATO_API_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"model": "auto", "messages": [{"role": "user", "content": "Hello"}]}'`}
      </pre>
      <p className={styles.small}>Keep the key in an environment variable on your server, never in a web page.</p>
    </section>
  );
}

"use client";

import { type FormEvent, useState } from "react";

import { client, messageOf, type Schemas } from "@/lib/api/client";
import { count, day, inr, moment } from "@/lib/format";
import { useData } from "@/lib/use-data";

import styles from "./client.module.scss";

type Key = Schemas["ClientKey"];
type Issued = Schemas["ClientIssuedKey"];
type Settings = Schemas["ClientSettings"];
type Config = Schemas["TeamConfig-Output"];

/** Reads a reply, and signs the page out when the session has ended. */
export type Load = <T>(call: Promise<{ data?: T; error?: unknown; response: Response }>) => Promise<T>;

const OVERLAPS = [
  [0, "Now"],
  [3_600, "In an hour"],
  [86_400, "In a day"],
] as const;

type Strategy = NonNullable<Config["route_strategy"]>;

const STRATEGIES: Record<Strategy, string> = {
  cheapest: "Cheapest model first",
  fastest: "Fastest model first",
  best_quality: "Best quality first",
};

function Problem({ text }: { text: string | null }) {
  if (!text) return null;
  return (
    <p className={styles.problem} role="alert">
      {text}
    </p>
  );
}

/** The team's keys: make one, replace one with an overlap, or stop one. */
export function Keys({ load, changed }: { load: Load; changed: () => void }) {
  const keys = useData("keys", () => load(client.GET("/api/client/keys")));
  const [issued, setIssued] = useState<Issued | null>(null);
  const [asking, setAsking] = useState<{ key: Key; to: "rotate" | "revoke" } | null>(null);
  const [overlap, setOverlap] = useState<number>(3_600);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [done, setDone] = useState<string | null>(null);

  const act = async (work: () => Promise<string | null>) => {
    setBusy(true);
    setProblem(null);
    setDone(null);
    try {
      setDone(await work());
      keys.refresh();
      changed();
    } catch (cause) {
      setProblem(messageOf(cause));
    } finally {
      setBusy(false);
    }
  };

  const create = () =>
    act(async () => {
      setIssued(await load(client.POST("/api/client/keys")));
      return null;
    });

  const confirm = (event: FormEvent) => {
    event.preventDefault();
    if (!asking) return;
    const path = { params: { path: { key_id: asking.key.id } } };
    void act(async () => {
      if (asking.to === "rotate") {
        setIssued(
          await load(
            client.POST("/api/client/keys/{key_id}/rotate", { ...path, body: { overlap_seconds: overlap } }),
          ),
        );
        setAsking(null);
        return null;
      }
      await load(client.DELETE("/api/client/keys/{key_id}", path));
      setAsking(null);
      return `${asking.key.prefix}… no longer works.`;
    });
  };

  return (
    <section aria-labelledby="keys" className={styles.narrow}>
      <div className={styles.sectionRow}>
        <h2 id="keys" className={styles.section}>
          Keys
        </h2>
        <button type="button" className={styles.secondary} disabled={busy} onClick={() => void create()}>
          Create a key
        </button>
      </div>
      <Problem text={problem} />
      {done && (
        <p className={styles.done} role="status">
          {done}
        </p>
      )}
      {issued && <NewKey issued={issued} close={() => setIssued(null)} />}
      {keys.data ? (
        <ul className={styles.keys}>
          {keys.data.map((k) => {
            const stopped = k.revoked_at !== null && k.revoked_at !== undefined;
            const ending = stopped && new Date(k.revoked_at as string) > new Date();
            return (
              <li key={k.id}>
                <code>{k.prefix}…</code>
                <span className={styles.quiet}>
                  {ending
                    ? `stops working ${moment(k.revoked_at as string)}`
                    : stopped
                      ? `revoked ${day(k.revoked_at as string)}`
                      : `made ${day(k.created_at)}`}
                </span>
                {k.this_session && <span className={styles.tag}>this session</span>}
                {!stopped && (
                  <span className={styles.keyActions}>
                    <button
                      type="button"
                      className={styles.link}
                      aria-label={`Replace ${k.prefix}`}
                      onClick={() => setAsking({ key: k, to: "rotate" })}
                    >
                      Replace
                    </button>
                    <button
                      type="button"
                      className={styles.link}
                      aria-label={`Revoke ${k.prefix}`}
                      onClick={() => setAsking({ key: k, to: "revoke" })}
                    >
                      Revoke
                    </button>
                  </span>
                )}
              </li>
            );
          })}
        </ul>
      ) : keys.error ? (
        <Problem text={keys.error} />
      ) : (
        <p className={styles.quiet}>Loading keys</p>
      )}
      {asking && (
        <form
          className={styles.confirm}
          onSubmit={confirm}
          aria-label={asking.to === "rotate" ? `Replace ${asking.key.prefix}` : `Revoke ${asking.key.prefix}`}
        >
          {asking.to === "rotate" ? (
            <>
              <p>
                A new key is made now. When should <code>{asking.key.prefix}…</code> stop working?
              </p>
              <div className={styles.choices} role="radiogroup" aria-label="The old key stops">
                {OVERLAPS.map(([seconds, label]) => (
                  <label key={seconds}>
                    <input
                      type="radio"
                      name="overlap"
                      checked={overlap === seconds}
                      onChange={() => setOverlap(seconds)}
                    />
                    {label}
                  </label>
                ))}
              </div>
            </>
          ) : (
            <p>
              <code>{asking.key.prefix}…</code> stops working at once, for every caller using it.
              {asking.key.this_session && " This page signs out too, because it signed in with that key."}
            </p>
          )}
          <div className={styles.buttons}>
            <button type="submit" className={styles.primary} disabled={busy}>
              {asking.to === "rotate" ? "Replace key" : "Revoke key"}
            </button>
            <button type="button" className={styles.secondary} onClick={() => setAsking(null)}>
              Cancel
            </button>
          </div>
        </form>
      )}
      <p className={styles.small}>Only the start of each key is shown. A new key is shown once, when it is made.</p>
    </section>
  );
}

function NewKey({ issued, close }: { issued: Issued; close: () => void }) {
  const [copied, setCopied] = useState<"yes" | "no" | null>(null);
  const copy = () =>
    navigator.clipboard
      .writeText(issued.api_key)
      .then(() => setCopied("yes"))
      .catch(() => setCopied("no"));
  return (
    <div className={styles.newKey} role="group" aria-label="Copy this key now">
      <p>
        <strong>Copy this key now.</strong> This is the only time it is shown.
      </p>
      <code className={styles.secret} data-testid="new-key">
        {issued.api_key}
      </code>
      <div className={styles.buttons}>
        <button type="button" className={styles.primary} onClick={() => void copy()}>
          Copy key
        </button>
        <button type="button" className={styles.secondary} onClick={close}>
          I have saved it
        </button>
        <span role="status">
          {copied === "yes" && "Copied."}
          {copied === "no" && "The browser did not allow copying. Select the key and copy it yourself."}
        </span>
      </div>
    </div>
  );
}

/** Limits, routing, safety and cache. Limits can go up to what the administrator set. */
export function TeamSettings({ load, changed }: { load: Load; changed: () => void }) {
  const settings = useData("settings", () => load(client.GET("/api/client/settings")));
  return (
    <section aria-labelledby="settings" className={styles.full}>
      <h2 id="settings" className={styles.section}>
        Settings
      </h2>
      {settings.data ? (
        <SettingsForm
          key={settings.data.config_version}
          settings={settings.data}
          load={load}
          saved={() => {
            settings.refresh();
            changed();
          }}
        />
      ) : settings.error ? (
        <Problem text={settings.error} />
      ) : (
        <p className={styles.quiet}>Loading settings</p>
      )}
    </section>
  );
}

function SettingsForm({ settings, load, saved }: { settings: Settings; load: Load; saved: () => void }) {
  const { config, limits } = settings;
  const [budget, setBudget] = useState(String(Number(config.monthly_budget_inr)));
  const [rpm, setRpm] = useState(String(config.rpm));
  const [capped, setCapped] = useState(config.monthly_token_cap !== null && config.monthly_token_cap !== undefined);
  const [cap, setCap] = useState(String(config.monthly_token_cap ?? limits.monthly_token_cap ?? 1_000_000));
  const [strategy, setStrategy] = useState<Strategy>(config.route_strategy ?? "cheapest");
  const [models, setModels] = useState<string[]>(config.allowed_models ?? []);
  const [topics, setTopics] = useState((config.blocked_topics ?? []).join("\n"));
  const [cacheOn, setCacheOn] = useState(config.cache_enabled ?? true);
  const [minutes, setMinutes] = useState(String(Math.round((config.cache_ttl_seconds ?? 3600) / 60)));
  const [similarity, setSimilarity] = useState(String(Number(config.cache_similarity_threshold)));
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [done, setDone] = useState<string | null>(null);
  const capRequired = limits.monthly_token_cap !== null && limits.monthly_token_cap !== undefined;

  const save = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setProblem(null);
    setDone(null);
    try {
      await load(
        client.PATCH("/api/client/settings", {
          body: {
            expected_version: settings.config_version,
            config: {
              monthly_budget_inr: budget.trim(),
              rpm: Number(rpm),
              monthly_token_cap: capped || capRequired ? Number(cap) : null,
              route_strategy: strategy,
              allowed_models: models,
              blocked_topics: topics.split("\n"),
              cache_enabled: cacheOn,
              cache_ttl_seconds: Math.round(Number(minutes) * 60),
              cache_similarity_threshold: similarity.trim(),
            },
          },
        }),
      );
      saved();
    } catch (cause) {
      setProblem(messageOf(cause));
      setBusy(false);
    }
  };

  const clear = async () => {
    setProblem(null);
    setDone(null);
    try {
      const { removed } = await load(client.DELETE("/api/client/cache"));
      setDone(removed === 1 ? "Removed 1 cached answer." : `Removed ${count(removed)} cached answers.`);
    } catch (cause) {
      setProblem(messageOf(cause));
    }
  };

  const toggle = (model: string) =>
    setModels((now) => (now.includes(model) ? now.filter((m) => m !== model) : [...now, model]));

  return (
    <form className={styles.settings} onSubmit={(event) => void save(event)} aria-label="Team settings">
      <fieldset>
        <legend>Limits</legend>
        <p className={styles.small}>
          You can lower these, and raise them again up to what your administrator set.
        </p>
        <label htmlFor="budget">Monthly budget in rupees</label>
        <input
          id="budget"
          inputMode="decimal"
          value={budget}
          onChange={(e) => setBudget(e.target.value)}
          aria-describedby="budget-most"
        />
        <p id="budget-most" className={styles.hint}>
          At most {inr(limits.monthly_budget_inr)}
        </p>
        <label htmlFor="rpm">Requests a minute</label>
        <input
          id="rpm"
          type="number"
          min={0}
          max={limits.rpm}
          value={rpm}
          onChange={(e) => setRpm(e.target.value)}
          aria-describedby="rpm-most"
        />
        <p id="rpm-most" className={styles.hint}>
          At most {count(limits.rpm)}
        </p>
        {!capRequired && (
          <label className={styles.check}>
            <input type="checkbox" checked={capped} onChange={(e) => setCapped(e.target.checked)} />
            Cap tokens each month
          </label>
        )}
        {(capped || capRequired) && (
          <>
            <label htmlFor="cap">Tokens a month</label>
            <input
              id="cap"
              type="number"
              min={0}
              max={limits.monthly_token_cap ?? undefined}
              value={cap}
              onChange={(e) => setCap(e.target.value)}
              aria-describedby="cap-most"
            />
            <p id="cap-most" className={styles.hint}>
              {capRequired ? `At most ${count(limits.monthly_token_cap as number)}` : "No upper limit"}
            </p>
          </>
        )}
      </fieldset>

      <fieldset>
        <legend>Models</legend>
        <label htmlFor="strategy">For model &quot;auto&quot;, try</label>
        <select id="strategy" value={strategy} onChange={(e) => setStrategy(e.target.value as Strategy)}>
          {Object.entries(STRATEGIES).map(([value, label]) => (
            <option key={value} value={value}>
              {label}
            </option>
          ))}
        </select>
        <p className={styles.label} id="models-label">
          Models your requests may use
        </p>
        <div className={styles.models} role="group" aria-labelledby="models-label" aria-describedby="models-hint">
          {settings.models.map((model) => (
            <label key={model} className={styles.check}>
              <input type="checkbox" checked={models.includes(model)} onChange={() => toggle(model)} />
              <code>{model}</code>
            </label>
          ))}
        </div>
        <p id="models-hint" className={styles.hint}>
          None ticked: every model.
        </p>
        <label htmlFor="topics">Blocked topics, one a line</label>
        <textarea
          id="topics"
          rows={3}
          value={topics}
          onChange={(e) => setTopics(e.target.value)}
          aria-describedby="topics-hint"
        />
        <p id="topics-hint" className={styles.hint}>
          Requests about these are refused before they reach a model.
        </p>
      </fieldset>

      <fieldset>
        <legend>Cache</legend>
        <label className={styles.check}>
          <input type="checkbox" checked={cacheOn} onChange={(e) => setCacheOn(e.target.checked)} />
          Answer repeated questions from the cache, at no cost
        </label>
        <label htmlFor="minutes">Keep answers for, in minutes</label>
        <input
          id="minutes"
          type="number"
          min={1}
          max={43_200}
          value={minutes}
          onChange={(e) => setMinutes(e.target.value)}
        />
        <label htmlFor="similarity">How alike a question must be, from 0.5 to 1</label>
        <input
          id="similarity"
          inputMode="decimal"
          value={similarity}
          onChange={(e) => setSimilarity(e.target.value)}
          aria-describedby="similarity-hint"
        />
        <p id="similarity-hint" className={styles.hint}>
          Higher reuses fewer answers, and only for closer matches.
        </p>
        <button type="button" className={styles.secondary} onClick={() => void clear()}>
          Clear the cache
        </button>
      </fieldset>

      <Problem text={problem} />
      {done && (
        <p className={styles.done} role="status">
          {done}
        </p>
      )}
      <div className={styles.buttons}>
        <button type="submit" className={styles.primary} disabled={busy}>
          Save settings
        </button>
      </div>
      <p className={styles.small}>Changes apply to new requests within a few seconds.</p>
    </form>
  );
}

"use client";

import { type FormEvent, useState } from "react";

import { client, messageOf, type Schemas } from "@/lib/api/client";
import { inr, moment } from "@/lib/format";
import { useData } from "@/lib/use-data";

import type { Load } from "./manage";
import styles from "./client.module.scss";

type Alerts = Schemas["ClientAlerts"];
type Item = Schemas["ClientAlertItem"];

const FIELDS = ["First", "Second", "Third"] as const;
const SUGGESTED = ["80", "100", ""];

function stateOf(item: Item): string {
  if (item.state === "delivered") return `Delivered ${moment(item.delivered_at as string)}`;
  const last = item.last_result ? ` Last answer: ${item.last_result}.` : "";
  if (item.state === "failed") return `Not delivered.${last}`;
  return item.attempts === 0 ? "Waiting to be sent" : `Trying again.${last}`;
}

/** Thresholds of the monthly budget, and the webhook they are posted to, once a month each. */
export function SpendAlerts({ load }: { load: Load }) {
  const alerts = useData("alerts", () => load(client.GET("/api/client/alerts")), { every: 5_000 });
  // Kept here: the form below is made again whenever the saved settings change.
  const [secret, setSecret] = useState<string | null>(null);
  const [done, setDone] = useState<string | null>(null);
  return (
    <section aria-labelledby="alerts" className={styles.block}>
      <h2 id="alerts" className={styles.section}>
        Alerts
      </h2>
      {alerts.data ? (
        <AlertForm
          key={JSON.stringify(alerts.data.setup)}
          alerts={alerts.data}
          load={load}
          changed={alerts.refresh}
          showSecret={setSecret}
          setDone={setDone}
        />
      ) : alerts.error ? (
        <p className={styles.problem} role="alert">
          {alerts.error}
        </p>
      ) : (
        <p className={styles.quiet}>Loading alerts</p>
      )}
      {done && (
        <p className={styles.done} role="status">
          {done}
        </p>
      )}
      {secret && <NewSecret secret={secret} close={() => setSecret(null)} />}
      {alerts.data && <Recent items={alerts.data.recent} />}
    </section>
  );
}

function AlertForm({
  alerts,
  load,
  changed,
  showSecret,
  setDone,
}: {
  alerts: Alerts;
  load: Load;
  changed: () => void;
  showSecret: (secret: string) => void;
  setDone: (text: string | null) => void;
}) {
  const { setup } = alerts;
  const start = setup.thresholds.length ? setup.thresholds.map(String) : SUGGESTED;
  const [values, setValues] = useState<string[]>([0, 1, 2].map((index) => start[index] ?? ""));
  const [url, setUrl] = useState(setup.webhook_url ?? "");
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);

  const act = async (work: () => Promise<string | null>) => {
    setBusy(true);
    setProblem(null);
    setDone(null);
    try {
      setDone(await work());
      changed();
    } catch (cause) {
      setProblem(messageOf(cause));
    } finally {
      setBusy(false);
    }
  };

  const save = (event: FormEvent) => {
    event.preventDefault();
    const thresholds = values.filter((value) => value.trim() !== "").map(Number);
    if (thresholds.some((value) => !Number.isInteger(value) || value < 1 || value > 100)) {
      setProblem("Each alert is a whole percent from 1 to 100.");
      return;
    }
    void act(async () => {
      const body = { thresholds, webhook_url: url.trim() || null };
      const saved = await load(client.PUT("/api/client/alerts", { body }));
      if (saved.secret) showSecret(saved.secret);
      return "Alerts saved.";
    });
  };

  const replace = () =>
    act(async () => {
      showSecret((await load(client.POST("/api/client/alerts/secret"))).secret);
      return null;
    });

  const sendTest = () =>
    act(async () => {
      await load(client.POST("/api/client/alerts/test"));
      return "A test alert is on its way.";
    });

  const canTest = setup.enabled && Boolean(setup.webhook_url) && setup.has_secret;
  return (
    <>
      {!setup.enabled && (
        <p className={styles.problem} role="status">
          Your administrator has switched alerts off. Your settings are kept, and nothing is sent.
        </p>
      )}
      <form className={styles.settings} onSubmit={save} aria-label="Spend alerts">
        <fieldset>
          <legend>When to tell you</legend>
          <p className={styles.small}>
            Each alert is sent once a month, when this month&apos;s spending reaches that share of your
            budget, or when a request is refused for the budget. Leave a field empty for fewer alerts.
          </p>
          {FIELDS.map((name, index) => (
            <div key={name} className={styles.field}>
              <label htmlFor={`alert-${index}`}>{name} alert at, in percent</label>
              <input
                id={`alert-${index}`}
                type="number"
                min={1}
                max={100}
                step={1}
                value={values[index]}
                onChange={(e) => setValues(values.map((value, at) => (at === index ? e.target.value : value)))}
              />
            </div>
          ))}
        </fieldset>
        <fieldset>
          <legend>Where to send them</legend>
          <label htmlFor="webhook">Webhook address</label>
          <input
            id="webhook"
            type="url"
            inputMode="url"
            placeholder="https://"
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            aria-describedby="webhook-help"
          />
          <p id="webhook-help" className={styles.hint}>
            A public https address. Each alert is a POST with JSON, signed in the X-Tomato-Signature header:
            sha256 HMAC of the X-Tomato-Timestamp, a dot, and the body, with your signing secret.
          </p>
          <div className={styles.buttons}>
            <button type="submit" className={styles.primary} disabled={busy}>
              Save alerts
            </button>
            {setup.has_secret && (
              <button type="button" className={styles.secondary} disabled={busy} onClick={() => void replace()}>
                Replace the secret
              </button>
            )}
            <button
              type="button"
              className={styles.secondary}
              disabled={busy || !canTest}
              onClick={() => void sendTest()}
            >
              Send a test alert
            </button>
          </div>
        </fieldset>
      </form>
      {problem && (
        <p className={styles.problem} role="alert">
          {problem}
        </p>
      )}
    </>
  );
}

function Recent({ items }: { items: Item[] }) {
  if (items.length === 0) return <p className={styles.small}>No alerts yet this month.</p>;
  return (
    <ul className={styles.alerts} aria-label="Recent alerts">
      {items.map((item) => (
        <li key={item.id}>
          <strong>{item.test ? "Test" : `${item.threshold}%`}</strong>
          <span>
            {inr(item.spent_inr)} of {inr(item.budget_inr)}
          </span>
          <span className={styles.quiet}>{moment(item.created_at)}</span>
          <span>{stateOf(item)}</span>
        </li>
      ))}
    </ul>
  );
}

function NewSecret({ secret, close }: { secret: string; close: () => void }) {
  const [copied, setCopied] = useState<"yes" | "no" | null>(null);
  const copy = () =>
    navigator.clipboard
      .writeText(secret)
      .then(() => setCopied("yes"))
      .catch(() => setCopied("no"));
  return (
    <div className={styles.newKey} role="group" aria-label="Copy this secret now">
      <p>
        <strong>Copy this signing secret now.</strong> This is the only time it is shown. Your receiver uses it to
        check that an alert came from Tomato.
      </p>
      <code className={styles.secret} data-testid="new-secret">
        {secret}
      </code>
      <div className={styles.buttons}>
        <button type="button" className={styles.primary} onClick={() => void copy()}>
          Copy secret
        </button>
        <button type="button" className={styles.secondary} onClick={close}>
          I have saved it
        </button>
        <span role="status">
          {copied === "yes" && "Copied."}
          {copied === "no" && "The browser did not allow copying. Select the secret and copy it yourself."}
        </span>
      </div>
    </div>
  );
}

"use client";

import { useEffect, useState } from "react";

import { Glass } from "@/components/glass";
import { type CheckState, type Component, fetchSystemStatus, type SystemStatus } from "@/lib/status";

import styles from "./status-board.module.scss";

const POLL_MS = 5_000;
const TIMEOUT_MS = 8_000;

const LABELS: Record<string, string> = {
  gateway: "Gateway",
  postgres: "PostgreSQL",
  redis: "Redis",
  control: "Control API",
  "refund-agent": "Refund app",
  "trace-worker": "Trace consumer",
  "eval-worker": "Eval worker",
};

const GROUPS = [
  {
    title: "In the path of every request",
    note: "If one of these stops, API calls stop.",
    members: ["gateway", "postgres", "redis"],
  },
  {
    title: "Beside the request path",
    note: "Settings and refunds pause. API calls carry on.",
    members: ["control", "refund-agent"],
  },
  {
    title: "In the background",
    note: "Work queues up until these return.",
    members: ["trace-worker", "eval-worker"],
  },
];

const STATE_TEXT: Record<CheckState, string> = {
  ok: "Running",
  failed: "Down",
  unknown: "Unknown",
};

interface View {
  status: SystemStatus | null;
  error: string | null;
}

function headline({ status, error }: View): string {
  if (error) return "Can't reach the platform";
  if (!status) return "Checking the platform";
  const failing = [...status.services, ...status.dependencies].filter((c) => c.state !== "ok");
  if (failing.length === 0) return "Every process is running";
  if (failing.length === 1) return `${LABELS[failing[0].name] ?? failing[0].name} needs attention`;
  return `${failing.length} components need attention`;
}

export function StatusBoard() {
  const [view, setView] = useState<View>({ status: null, error: null });

  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;

    async function poll() {
      try {
        const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(TIMEOUT_MS)]);
        const status = await fetchSystemStatus(signal);
        setView({ status, error: null });
      } catch (cause) {
        if (controller.signal.aborted) return;
        const error =
          cause instanceof Error && cause.name === "Error"
            ? cause.message
            : "The health endpoint did not answer.";
        // Keep the last reading on screen, marked as out of date.
        setView((previous) => ({ ...previous, error }));
      }
      if (!controller.signal.aborted) timer = setTimeout(() => void poll(), POLL_MS);
    }

    void poll();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, []);

  const { status, error } = view;
  const components = new Map<string, Component>(
    [...(status?.services ?? []), ...(status?.dependencies ?? [])].map((c) => [c.name, c]),
  );
  const checkedAt = status && new Date(status.checked_at).toLocaleTimeString("en-IN");

  return (
    <>
      <header className={styles.header}>
        <p className={styles.product}>Tomato status</p>
        <h1 className={styles.headline} aria-live="polite">
          {headline(view)}
        </h1>
        {error && (
          <p className={styles.error}>
            {error} Trying again every {POLL_MS / 1000} seconds.
            {checkedAt && ` The readings below are from ${checkedAt}.`}
          </p>
        )}
        {status && !error && (
          <p className={styles.meta}>
            Last checked at <time dateTime={status.checked_at}>{checkedAt}</time> in the{" "}
            {status.environment} environment.
            {status.provider_mode === "fixture" &&
              " Provider mode is set to test fixtures, so no real AI provider will be used."}
          </p>
        )}
      </header>

      <Glass className={styles.vine} data-stale={error !== null}>
        {GROUPS.map((group) => (
          <section key={group.title} className={styles.group}>
            <div>
              <h2 className={styles.groupTitle}>{group.title}</h2>
              <p className={styles.groupNote}>{group.note}</p>
            </div>
            <ul className={styles.components}>
              {group.members.map((name) => {
                const component = components.get(name);
                const state = component?.state ?? "unknown";
                return (
                  <li key={name} className={styles.component} data-state={state}>
                    <span className={styles.name}>{LABELS[name]}</span>
                    <span className={styles.state}>{STATE_TEXT[state]}</span>
                    <span className={styles.detail}>
                      {component?.detail ?? "Waiting for the first reading"}
                    </span>
                  </li>
                );
              })}
            </ul>
          </section>
        ))}
      </Glass>

      {status && status.not_implemented.length > 0 && (
        <section className={styles.planned}>
          <h2 className={styles.plannedTitle}>Not built yet</h2>
          <p className={styles.plannedNote}>
            A running process above does not mean these features work. They arrive in later build
            phases.
          </p>
          <ul className={styles.plannedList}>
            {status.not_implemented.map((item) => (
              <li key={item.name}>
                <span>{item.name}</span>
                <span className={styles.phase}>Phase {item.phase}</span>
              </li>
            ))}
          </ul>
        </section>
      )}
    </>
  );
}

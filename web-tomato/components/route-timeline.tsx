"use client";

import { useGSAP } from "@gsap/react";
import gsap from "gsap";
import { useRef, useState } from "react";

import { type Attempt, happened, PROVIDERS } from "@/lib/explain";
import { count, inr, ms } from "@/lib/format";

import styles from "./route-timeline.module.scss";
import { Button, SectionHead, ui } from "./ui";

/** The attempts in order, on one time scale. GSAP owns the bars here, and nothing else does. */
export function RouteTimeline({ attempts, total }: { attempts: Attempt[]; total: number }) {
  const list = useRef<HTMLOListElement>(null);
  const [replays, setReplays] = useState(0);

  // useGSAP stops and undoes the previous replay before each new one, and when this unmounts.
  useGSAP(
    () => {
      if (replays === 0) return;
      if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
      const timeline = gsap.timeline();
      for (const step of gsap.utils.toArray<HTMLElement>("[data-step]")) {
        const share = Number(step.dataset.share);
        timeline
          .fromTo(step, { opacity: 0.25 }, { opacity: 1, duration: 0.15 })
          .fromTo(
            step.querySelector("[data-bar]"),
            { scaleX: 0 },
            { scaleX: 1, duration: 0.25 + share * 1.2, ease: "none" },
            "<",
          );
      }
    },
    { scope: list, dependencies: [replays], revertOnUpdate: true },
  );

  // Attempts run one after another, so each starts where the last one ended.
  const durations = attempts.map((attempt) => attempt.duration_ms ?? 0);
  const scale = Math.max(total, durations.reduce((sum, value) => sum + value, 0), 1);
  return (
    <section>
      <SectionHead title="Attempts, in order">
        {attempts.length > 0 && (
          <Button tone="quiet" onClick={() => setReplays((value) => value + 1)}>
            Replay the route
          </Button>
        )}
      </SectionHead>
      {attempts.length === 0 ? (
        <p className={ui.soft}>No provider was called.</p>
      ) : (
        <ol ref={list} className={styles.list}>
          {attempts.map((attempt, index) => {
            const share = (durations[index] ?? 0) / scale;
            const before = durations.slice(0, index).reduce((sum, value) => sum + value, 0) / scale;
            return (
              <li key={index} className={styles.step} data-step data-share={share}>
                <p className={styles.name}>
                  <span>
                    {PROVIDERS[attempt.provider] ?? attempt.provider}, {attempt.model}
                  </span>
                  <span>{ms(attempt.duration_ms)}</span>
                </p>
                <div className={styles.track} aria-hidden="true">
                  <span
                    data-bar
                    data-ok={attempt.outcome === "ok"}
                    className={styles.bar}
                    style={{ left: `${before * 100}%`, width: `${share * 100}%` }}
                  />
                </div>
                <p className={`${ui.soft} ${ui.small}`}>
                  It {happened(attempt.outcome)}
                  {attempt.status ? ` (HTTP ${attempt.status})` : ""}.{" "}
                  {attempt.input_tokens === null
                    ? "No tokens were counted."
                    : `${count(attempt.input_tokens)} tokens in, ${count(attempt.output_tokens ?? 0)} out, ${inr(attempt.cost_inr ?? 0)}.`}
                </p>
              </li>
            );
          })}
        </ol>
      )}
    </section>
  );
}

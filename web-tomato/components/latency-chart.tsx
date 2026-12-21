"use client";

import { type CSSProperties, type KeyboardEvent, useEffect, useRef, useState } from "react";

import type { Schemas } from "@/lib/api/client";
import { clock, count, moment, ms } from "@/lib/format";

import styles from "./latency-chart.module.scss";
import { ui } from "./ui";

type Bucket = Schemas["Bucket"];

const HEIGHT = 260;
const EDGE = { top: 12, right: 92, bottom: 26, left: 52 };
const SERIES = [
  { key: "p95", name: "p95, the slowest 1 in 20", color: "var(--series-p95)" },
  { key: "p50", name: "p50, half are faster", color: "var(--series-p50)" },
] as const;

function niceTop(value: number): { top: number; step: number } {
  const rough = Math.max(value, 10) / 4;
  const size = 10 ** Math.floor(Math.log10(rough));
  const step = ([1, 2, 2.5, 5, 10].find((n) => n * size >= rough) ?? 10) * size;
  return { top: Math.ceil(Math.max(value, 10) / step) * step, step };
}

export function LatencyChart({ series }: { series: Schemas["SeriesView"] }) {
  const { buckets, bucket_seconds: seconds } = series;
  const frame = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(720);
  const [active, setActive] = useState<number | null>(null);

  useEffect(() => {
    if (!frame.current) return;
    const observer = new ResizeObserver(([entry]) => entry && setWidth(entry.contentRect.width));
    observer.observe(frame.current);
    return () => observer.disconnect();
  }, []);

  const filled = buckets.flatMap((bucket, index) => (bucket.total_ms.count > 0 ? [index] : []));
  if (filled.length === 0) return null;

  const { top, step } = niceTop(Math.max(...buckets.map((bucket) => bucket.total_ms.p95 ?? 0)));
  const plotWidth = Math.max(80, width - EDGE.left - EDGE.right);
  const plotHeight = HEIGHT - EDGE.top - EDGE.bottom;
  const x = (index: number) =>
    EDGE.left + (buckets.length === 1 ? 0.5 : index / (buckets.length - 1)) * plotWidth;
  const y = (value: number) => EDGE.top + plotHeight * (1 - value / top);
  const label = (at: string) => (seconds >= 14_400 ? moment(at) : clock(at, false));
  const ticks = Array.from({ length: Math.round(top / step) + 1 }, (_, index) => index * step);
  const every = Math.max(1, Math.ceil(buckets.length / Math.max(2, Math.floor(plotWidth / 130))));
  const chosen = active !== null ? buckets[active] : undefined;

  // Empty periods break the line. Drawing across one would invent a value.
  const runs: number[][] = [];
  for (const index of filled) {
    const last = runs.at(-1);
    if (last && last.at(-1) === index - 1) last.push(index);
    else runs.push([index]);
  }

  const lastIndex = filled.at(-1) as number;
  const ends = SERIES.map(({ key }) => y(buckets[lastIndex]?.total_ms[key] ?? 0));
  const apart = Math.abs((ends[0] ?? 0) - (ends[1] ?? 0)) >= 16;

  function nearest(clientX: number) {
    const left = frame.current?.getBoundingClientRect().left ?? 0;
    const gap = (index: number) => Math.abs(x(index) - (clientX - left));
    setActive(filled.reduce((best, index) => (gap(index) < gap(best) ? index : best)));
  }

  function move(event: KeyboardEvent) {
    const steps: Record<string, number> = { ArrowLeft: -1, ArrowRight: 1, Home: -Infinity, End: Infinity };
    const by = steps[event.key];
    if (event.key === "Escape") setActive(null);
    if (by === undefined) return;
    event.preventDefault();
    const at = active === null ? filled.length - 1 : filled.indexOf(active) + by;
    setActive(filled[Math.min(filled.length - 1, Math.max(0, at))] ?? null);
  }

  return (
    <div>
      <ul className={styles.legend}>
        {SERIES.map(({ key, name, color }) => (
          <li key={key}>
            <span className={styles.key} style={{ "--series": color } as CSSProperties} />
            {name}
          </li>
        ))}
      </ul>
      <div
        ref={frame}
        className={styles.plot}
        role="group"
        aria-label="Response time chart. Use the left and right arrow keys to read each period."
        tabIndex={0}
        onPointerMove={(event) => nearest(event.clientX)}
        onPointerDown={(event) => nearest(event.clientX)}
        onPointerLeave={() => setActive(null)}
        onBlur={() => setActive(null)}
        onKeyDown={move}
      >
        <svg viewBox={`0 0 ${width} ${HEIGHT}`} height={HEIGHT} aria-hidden="true">
          {ticks.map((value) => (
            <g key={value}>
              <line className={styles.grid} x1={EDGE.left} x2={EDGE.left + plotWidth} y1={y(value)} y2={y(value)} />
              <text className={styles.tick} x={EDGE.left - 8} y={y(value) + 4} textAnchor="end">
                {top >= 2000 ? `${value / 1000} s` : `${count(value)} ms`}
              </text>
            </g>
          ))}
          {buckets.map(
            (bucket, index) =>
              index % every === 0 && (
                <text key={bucket.at} className={styles.tick} x={x(index)} y={HEIGHT - 4} textAnchor="middle">
                  {label(bucket.at)}
                </text>
              ),
          )}
          {active !== null && (
            <line className={styles.crosshair} x1={x(active)} x2={x(active)} y1={EDGE.top} y2={EDGE.top + plotHeight} />
          )}
          {SERIES.map(({ key, color }, position) => {
            const at = (index: number) => y(buckets[index]?.total_ms[key] ?? 0);
            const dots = [
              ...runs.filter((run) => run.length === 1).flat(),
              lastIndex,
              ...(active === null ? [] : [active]),
            ];
            return (
              <g key={key} style={{ "--series": color } as CSSProperties}>
                {runs.map((run) => (
                  <polyline key={run[0]} className={styles.line} points={run.map((i) => `${x(i)},${at(i)}`).join(" ")} />
                ))}
                {[...new Set(dots)].map((index) => (
                  <circle key={index} className={styles.dot} cx={x(index)} cy={at(index)} r={5} />
                ))}
                {apart && (
                  <text className={styles.end} x={x(lastIndex) + 11} y={(ends[position] ?? 0) + 4}>
                    {key} {ms(buckets[lastIndex]?.total_ms[key])}
                  </text>
                )}
              </g>
            );
          })}
        </svg>
        {chosen && active !== null && (
          <div
            className={styles.tip}
            style={x(active) > width / 2 ? { right: width - x(active) + 14 } : { left: x(active) + 14 }}
          >
            <p>{label(chosen.at)}</p>
            {SERIES.map(({ key, color }) => (
              <p key={key}>
                <span className={styles.key} style={{ "--series": color } as CSSProperties} />
                <strong>{ms(chosen.total_ms[key])}</strong> {key}
              </p>
            ))}
            <p>
              <strong>{count(chosen.requests)}</strong> requests, {count(chosen.failed)} failed
            </p>
          </div>
        )}
        <p className={ui.srOnly} aria-live="polite">
          {chosen &&
            `${label(chosen.at)}: p50 ${ms(chosen.total_ms.p50)}, p95 ${ms(chosen.total_ms.p95)}, ${chosen.requests} requests`}
        </p>
      </div>
      <details className={styles.details}>
        <summary>Show as a table</summary>
        <div role="region" aria-label="Response times" tabIndex={0}>
          <table className={ui.table}>
            <thead>
              <tr>
                <th scope="col">Period starting</th>
                <th scope="col" className={ui.number}>p50</th>
                <th scope="col" className={ui.number}>p95</th>
                <th scope="col" className={ui.number}>Requests</th>
              </tr>
            </thead>
            <tbody>
              {filled.toReversed().map((index) => {
                const bucket = buckets[index] as Bucket;
                return (
                  <tr key={bucket.at}>
                    <th scope="row">{label(bucket.at)}</th>
                    <td className={ui.number}>{ms(bucket.total_ms.p50)}</td>
                    <td className={ui.number}>{ms(bucket.total_ms.p95)}</td>
                    <td className={ui.number}>{count(bucket.requests)}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </details>
    </div>
  );
}

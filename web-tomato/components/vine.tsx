"use client";

import dynamic from "next/dynamic";
import { Component, type ReactNode, useEffect, useState } from "react";

import styles from "./vine.module.scss";

// Three.js is large. It is fetched once the page is loaded and the browser has nothing better to do.
const Scene = dynamic(() => import("./vine-scene"), { ssr: false });

export interface Fruit {
  name: string;
  /** The share of the budget used, which is how ripe it is. */
  used: number;
  /** From 0 to 1, against the largest one shown. */
  size: number;
  note: string;
}

/**
 * Teams as tomatoes. `row` hangs them on a wire with their names, `one` is a team's own, and
 * `huge` is the one at the door. A picture only: the page around it says the same in text, so
 * screen readers skip it, and without WebGL the page is only less pretty.
 */
export function Vine({ kind, fruits, className = "" }: { kind: "row" | "one" | "huge"; fruits: Fruit[]; className?: string }) {
  const [ready, setReady] = useState(false);

  useEffect(() => {
    let idle: number | undefined;
    const later = () => {
      // Safari has no requestIdleCallback.
      if ("requestIdleCallback" in window) idle = window.requestIdleCallback(() => setReady(true), { timeout: 2_000 });
      else setReady(true);
    };
    if (document.readyState === "complete") later();
    else window.addEventListener("load", later, { once: true });
    return () => {
      window.removeEventListener("load", later);
      if (idle !== undefined) window.cancelIdleCallback(idle);
    };
  }, []);

  return (
    <div className={`${styles.vine} ${className}`} data-kind={kind} aria-hidden="true">
      {ready && fruits.length > 0 && (
        <NoWebGl>
          <Scene kind={kind} fruits={fruits} />
        </NoWebGl>
      )}
    </div>
  );
}

/** Shows the fallback when the browser can't draw in 3D, or can't fetch the code for it. */
export class NoWebGl extends Component<{ children: ReactNode; fallback?: ReactNode }, { failed: boolean }> {
  override state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  override render() {
    return this.state.failed ? this.props.fallback : this.props.children;
  }
}

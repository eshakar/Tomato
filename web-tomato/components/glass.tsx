"use client";

import type { HTMLAttributes, PointerEvent } from "react";

import styles from "./glass.module.scss";

/**
 * One sheet of glass: every section inside it is a pane. A light follows the mouse behind the
 * sheet, so it shows only in the bars between panes and never changes the contrast of text.
 */
export function Glass({ className = "", ...rest }: HTMLAttributes<HTMLDivElement>) {
  const follow = (event: PointerEvent<HTMLDivElement>) => {
    const box = event.currentTarget.getBoundingClientRect();
    event.currentTarget.style.setProperty("--x", `${event.clientX - box.left}px`);
    event.currentTarget.style.setProperty("--y", `${event.clientY - box.top}px`);
  };
  return <div className={`${styles.sheet} ${className}`} onPointerMove={follow} {...rest} />;
}

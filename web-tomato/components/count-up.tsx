"use client";

/*
 * Adapted from "CountUp" in React Bits, https://reactbits.dev
 * Copyright (c) 2026 David Haz. MIT License with the Commons Clause: it may be used as part of an
 * application, and may not be sold as a component. The full text is in THIRD_PARTY_LICENSES.md.
 *
 * Changes: only the counting mode is left, it uses this project's Framer Motion, it starts at the
 * first value instead of zero, and screen readers get the final value only.
 */

import { animate, useReducedMotion } from "framer-motion";
import { useEffect, useRef } from "react";

import { ui } from "./ui";

export function CountUp({ to, format }: { to: number; format: (value: number) => string }) {
  const text = useRef<HTMLSpanElement>(null);
  const shown = useRef(to);
  const still = useReducedMotion();

  useEffect(() => {
    const show = (value: number) => {
      shown.current = value;
      if (text.current) text.current.textContent = format(value);
    };
    if (still || shown.current === to) {
      show(to);
      return;
    }
    const controls = animate(shown.current, to, { duration: 0.6, ease: "easeOut", onUpdate: show });
    return () => controls.stop();
  }, [to, format, still]);

  return (
    <>
      {/* React never writes the text again, so only the animation controls it. */}
      <span ref={text} aria-hidden="true" suppressHydrationWarning />
      <span className={ui.srOnly}>{format(to)}</span>
    </>
  );
}

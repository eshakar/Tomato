"use client";

/*
 * Adapted from "Condensation" in ThreeUI, https://threeui.com
 * Copyright (c) 2026 Meng To. MIT License. The full text is in THIRD_PARTY_LICENSES.md.
 *
 * Changes: one component instead of a renderer and its wrapper, no options, drops in this design's
 * colours for day and night, no ripples at the floor, and a still picture with reduced motion.
 */

import { useEffect, useRef } from "react";

interface Drop {
  x: number;
  y: number;
  r: number;
  most: number;
  grow: number;
  /** 0 while it clings to the glass. */
  speed: number;
}

const CASCADE_MS = 6_400;

/** Drops that gather on the glass, and run down it once they are heavy enough. */
export function Condensation({ className }: { className?: string }) {
  const canvas = useRef<HTMLCanvasElement>(null);

  useEffect(() => {
    const element = canvas.current;
    const pen = element?.getContext("2d");
    if (!element || !pen) return;
    const night = window.matchMedia("(prefers-color-scheme: dark)");
    const still = window.matchMedia("(prefers-reduced-motion: reduce)");
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    let drops: Drop[] = [];
    let most = 0;
    let frame = 0;
    let last = 0;
    let cascade = 0;

    const add = (start: number) => {
      drops.push({
        x: Math.random() * element.width,
        y: Math.random() * element.height,
        r: (0.5 + start * 0.7) * dpr,
        most: (2.1 + Math.random() * 2.3) * dpr,
        grow: (0.0022 + Math.random() * 0.0032) * dpr,
        speed: 0,
      });
    };

    const step = (time: number) => {
      if (drops.length < most && Math.random() < 0.34 * time) add(0);
      if (last - cascade > CASCADE_MS) {
        cascade = last;
        for (const drop of drops.filter((one) => one.speed === 0).sort((a, b) => b.r - a.r).slice(0, 3)) {
          drop.speed = 0.35 * dpr;
        }
      }
      const taken = new Set<Drop>();
      for (const drop of drops) {
        if (taken.has(drop)) continue;
        if (drop.speed === 0) {
          drop.r += drop.grow * time;
          if (drop.r >= drop.most) drop.speed = 0.3 * dpr;
          continue;
        }
        drop.speed = Math.min(drop.speed + 0.075 * dpr * time, 5.4 * dpr);
        drop.y += drop.speed * time;
        // A running drop takes the ones in its way with it.
        for (const other of drops) {
          if (other === drop || other.speed > 0 || taken.has(other)) continue;
          if (Math.abs(other.x - drop.x) > drop.r + other.r + 1.5 * dpr) continue;
          if (other.y < drop.y - drop.r || other.y > drop.y + drop.speed + drop.r) continue;
          drop.r = Math.hypot(drop.r, other.r);
          taken.add(other);
        }
      }
      drops = drops.filter((drop) => !taken.has(drop) && drop.y - drop.r < element.height);
    };

    const draw = () => {
      const [body, edge, light] = night.matches
        ? ["rgb(169 214 190 / 16%)", "rgb(169 214 190 / 34%)", "rgb(255 255 255 / 45%)"]
        : ["rgb(72 128 104 / 20%)", "rgb(48 96 76 / 42%)", "rgb(255 255 255 / 70%)"];
      pen.clearRect(0, 0, element.width, element.height);
      pen.lineWidth = 0.9 * dpr;
      pen.strokeStyle = edge;
      for (const { x, y, r } of drops) {
        pen.fillStyle = body;
        pen.beginPath();
        pen.arc(x, y, r, 0, Math.PI * 2);
        pen.fill();
        pen.stroke();
        pen.fillStyle = light;
        pen.beginPath();
        pen.arc(x - r * 0.32, y - r * 0.36, Math.max(0.45 * dpr, r * 0.24), 0, Math.PI * 2);
        pen.fill();
      }
    };

    const tick = (now: number) => {
      const time = last ? Math.min(50, now - last) / 16.67 : 1;
      last = now;
      step(time);
      draw();
      frame = requestAnimationFrame(tick);
    };

    const observer = new ResizeObserver(([entry]) => {
      if (!entry) return;
      const { width, height } = entry.contentRect;
      element.width = Math.max(1, Math.floor(width * dpr));
      element.height = Math.max(1, Math.floor(height * dpr));
      most = Math.max(80, Math.min(240, Math.round((width * height) / 5_200)));
      drops = [];
      for (let i = 0; i < most * 0.62; i++) add(Math.random() * 3);
      draw();
    });
    observer.observe(element);
    if (!still.matches) frame = requestAnimationFrame(tick);
    return () => {
      observer.disconnect();
      cancelAnimationFrame(frame);
    };
  }, []);

  return <canvas ref={canvas} className={className} aria-hidden="true" />;
}

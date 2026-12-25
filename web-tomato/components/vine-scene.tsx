"use client";

import { useGSAP } from "@gsap/react";
import { Canvas, useFrame, useThree } from "@react-three/fiber";
import gsap from "gsap";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  AddOperation,
  CatmullRomCurve3,
  CubeTexture,
  DoubleSide,
  type Group,
  MeshLambertMaterial,
  PlaneGeometry,
  SphereGeometry,
  SRGBColorSpace,
  Vector3,
} from "three";

import { ripeness } from "@/lib/ripeness";

import type { Fruit } from "./vine";
import styles from "./vine.module.scss";

/** How much of the world the camera sees from top to bottom, where the fruit hangs. */
const TALL = 7;
// Far away with a narrow view, so that fruit at the edge of a wide page is not stretched.
const AWAY = 60;
const FOV = (Math.atan(TALL / 2 / AWAY) * 360) / Math.PI;

const LOW = 200;

type Kind = "row" | "one" | "huge";
type Point = [number, number, number];

interface Hung {
  fruit: Fruit;
  /** Where the stalk is tied. The fruit swings around it. */
  at: Point;
  stalk: Point[];
  thick: number;
  /** The fruit's own place below `at`. */
  below: number;
  radius: number;
  tilt: number;
}

/** A sphere with a tomato's five soft lobes, flattened, and dented where the stalk goes in. */
function tomatoShape(): SphereGeometry {
  const shape = new SphereGeometry(1, 96, 72);
  const points = shape.getAttribute("position");
  for (let i = 0; i < points.count; i++) {
    const [x, y, z] = [points.getX(i), points.getY(i), points.getZ(i)];
    const turn = Math.atan2(z, x);
    const lobe = 1 + 0.045 * Math.cos(turn * 5 + 0.6) * (0.35 + 0.65 * Math.max(0, y)) + 0.02 * Math.cos(turn * 3 + 2);
    const dent = 0.3 * Math.exp(-(x * x + z * z) / 0.075) * (y > 0 ? -1 : 0.35);
    points.setXYZ(i, x * lobe * 1.06, y * 0.86 + dent, z * lobe * 1.06);
  }
  shape.computeVertexNormals();
  return shape;
}

/** One leaf of the green star on top. */
function leafShape(): PlaneGeometry {
  const shape = new PlaneGeometry(1, 1, 14, 4);
  const points = shape.getAttribute("position");
  for (let i = 0; i < points.count; i++) {
    const t = points.getX(i) + 0.5;
    const width = 0.26 * Math.sin(Math.PI * Math.min(1, t * 0.86 + 0.14)) * (1 - t * 0.55);
    const height = 0.68 + 0.15 * Math.sin(t * 2.5) + 0.1 * t - 0.26 * t * t + 0.2 * t ** 5;
    points.setXYZ(i, t * 0.74, height, points.getY(i) * width);
  }
  shape.computeVertexNormals();
  return shape;
}

const TOMATO = tomatoShape();
const LEAF = leafShape();
const GREEN = new MeshLambertMaterial({ color: "#3f8436", side: DoubleSide });
const PANES = greenhousePanes();

/**
 * What a glossy skin mirrors: soft window light from the sides and the roof. It is painted here
 * because three.js's own way of making reflections stops the page for over a second on a small
 * graphics chip.
 */
function greenhousePanes(): CubeTexture {
  // Right, left, roof, floor, behind the reader, and behind the fruit.
  const faces = [0.55, 0.95, 0.8, 0, 0.75, 0.3].map((light, face) => {
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 128;
    const pen = canvas.getContext("2d");
    if (!pen) return canvas;
    pen.fillStyle = face === 3 ? "#000" : "#141414";
    pen.fillRect(0, 0, 128, 128);
    pen.filter = "blur(2px)";
    pen.fillStyle = `rgb(255 255 255 / ${light})`;
    if (light > 0) for (const [x, y] of [[34, 26], [66, 26], [34, 62], [66, 62]] as const) pen.fillRect(x, y, 28, 32);
    return canvas;
  });
  const texture = new CubeTexture(faces);
  texture.colorSpace = SRGBColorSpace;
  texture.needsUpdate = true;
  return texture;
}

function hang(kind: Kind, fruits: Fruit[], width: number, height: number): { hung: Hung[]; wire: Point[] | null } {
  const wide = (TALL * width) / height;
  if (kind !== "row") {
    const radius = kind === "one" ? 2.2 : width < height ? 0.95 : 2.5;
    return {
      wire: null,
      hung: fruits.slice(0, 1).map((fruit) => ({
        fruit,
        radius,
        at: [kind === "one" ? 0 : wide * 0.25, TALL * 0.5 + 0.3, 0],
        stalk: [[0, 0.6, -0.3], [0.2, -radius * 0.3, -0.1], [0, -radius * 0.85, 0.1 * radius]],
        thick: 0.035 * radius,
        below: -radius * (kind === "one" ? 1.5 : 1.35),
        tilt: 0.38,
      })),
    };
  }
  // On a wide page the headline is on the left, so the vine starts beside it. Under the headline it is lower.
  const narrow = height < LOW;
  const left = narrow ? -wide / 2 : -wide * 0.1;
  const step = (wide / 2 - left) / fruits.length;
  const scale = Math.min(1.25, step / 2.3) * 0.84;
  const top = TALL * 0.42;
  return {
    wire: [[left - 0.4, top, -0.2], [left + wide * 0.2, top - 0.04, -0.2], [left + wide * 0.4, top, -0.2], [wide / 2 + 1, top + 0.1, -0.2]],
    hung: fruits.map((fruit, index) => {
      const radius = scale * (0.7 + 0.4 * Math.sqrt(fruit.size));
      const long = (0.75 + 0.55 * (((index * 37) % 5) / 5)) * (narrow ? 0.6 : 1);
      return {
        fruit,
        radius,
        at: [left + step * (index + 0.5), top, 0],
        stalk: [[0, 0, -0.1], [0.07, -long * 0.5, 0], [0, -long - radius * 0.02, 0]],
        thick: 0.035,
        below: -long - radius * 0.5,
        tilt: 0.22,
      };
    }),
  };
}

export default function VineScene({ kind, fruits }: { kind: Kind; fruits: Fruit[] }) {
  const box = useRef<HTMLDivElement>(null);
  const [size, setSize] = useState<{ width: number; height: number } | null>(null);
  const [ready, setReady] = useState(false);

  useEffect(() => {
    if (!box.current) return;
    const observer = new ResizeObserver(([entry]) => {
      if (entry && entry.contentRect.width > 0) setSize({ width: entry.contentRect.width, height: entry.contentRect.height });
    });
    observer.observe(box.current);
    return () => observer.disconnect();
  }, []);

  const plan = size && hang(kind, fruits, size.width, size.height);
  const unit = size ? size.height / TALL : 0;
  return (
    <div ref={box} className={styles.scene}>
      {size && plan && (
        <>
          {/* A frame is drawn only while something moves, so a page left open costs nothing. */}
          <Canvas frameloop="demand" dpr={[1, 2]} camera={{ position: [0, 0, AWAY], fov: FOV }}>
            <hemisphereLight args={["#ffffff", "#5b6b4a", 1.9]} />
            <directionalLight color="#fff4dd" intensity={2.2} position={[-4, 6, 5]} />
            {plan.wire && (
              <>
                <Rope points={plan.wire} thick={0.022} color="#8a9a91" />
                <Rope points={twine(plan.wire)} thick={0.045} />
              </>
            )}
            <Bunch hung={plan.hung} ready={ready} />
            <Draw ready={ready} onReady={setReady} />
          </Canvas>
          {ready &&
            kind === "row" &&
            plan.hung.map(({ fruit, at, below, radius }, index) => (
              <span
                key={index}
                className={styles.tag}
                style={{
                  left: size.width / 2 + at[0] * unit,
                  top: size.height / 2 - (at[1] + below - radius * 1.02) * unit + 6,
                  width: Math.min(150, (size.width / plan.hung.length) * (size.height < LOW ? 0.96 : 0.58)),
                }}
              >
                <b>{fruit.name}</b>
                {fruit.note}
              </span>
            ))}
        </>
      )}
    </div>
  );
}

/** The vine itself, wound around the wire. */
function twine(wire: Point[]): Point[] {
  const [start, end] = [wire[0]?.[0] ?? 0, wire.at(-1)?.[0] ?? 0];
  const top = wire[0]?.[1] ?? 0;
  return Array.from({ length: 30 }, (_, i) => [
    start + (i / 29) * (end - start),
    top + 0.13 * Math.sin(i * 1.5),
    -0.2 + 0.13 * Math.cos(i * 1.5),
  ]);
}

function Rope({ points, thick, color = "#3c7230" }: { points: Point[]; thick: number; color?: string }) {
  const curve = useMemo(() => new CatmullRomCurve3(points.map((point) => new Vector3(...point))), [points]);
  return (
    <mesh>
      <tubeGeometry args={[curve, 80, thick, 10]} />
      <meshLambertMaterial color={color} />
    </mesh>
  );
}

/**
 * Takes over the drawing until the shaders are ready. Building them takes a second or two on a
 * small graphics chip, and drawing sooner would stop the page for that long.
 */
function Draw({ ready, onReady }: { ready: boolean; onReady: (ready: true) => void }) {
  const { gl, scene, camera } = useThree();

  useEffect(() => {
    gl.compile(scene, camera);
    let timer: number;
    const look = () => {
      // Not in the types. It asks the driver without waiting for it.
      const programs = (gl.info.programs ?? []) as unknown as { isReady: () => boolean }[];
      if (programs.every((program) => program.isReady())) onReady(true);
      else timer = window.setTimeout(look, 40);
    };
    timer = window.setTimeout(look, 40);
    return () => window.clearTimeout(timer);
  }, [gl, scene, camera, onReady]);

  useFrame(() => {
    if (ready) gl.render(scene, camera);
  }, 1);
  return null;
}

function Bunch({ hung, ready }: { hung: Hung[]; ready: boolean }) {
  const swings = useRef<(Group | null)[]>([]);
  const grown = useRef<(Group | null)[]>([]);
  const motion = useRef({ push: 0, x: 0, fruits: [] as { angle: number; speed: number }[] });
  const { gl, invalidate, viewport } = useThree();

  // GSAP grows the fruit once, when the vine first appears.
  useGSAP(() => {
    if (!ready) return;
    invalidate();
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    const scales = grown.current.flatMap((group) => (group ? [group.scale] : []));
    gsap.fromTo(
      scales,
      { x: 0.02, y: 0.02, z: 0.02 },
      { x: 1, y: 1, z: 1, duration: 0.9, stagger: 0.09, ease: "power3.out", onUpdate: () => invalidate() },
    );
  }, [ready]);

  useEffect(() => {
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    const move = (event: PointerEvent) => {
      const box = gl.domElement.getBoundingClientRect();
      if (event.clientY < box.top || event.clientY > box.bottom) return;
      motion.current.push += event.movementX;
      motion.current.x = (event.clientX - box.left) / box.width - 0.5;
      invalidate();
    };
    window.addEventListener("pointermove", move);
    return () => window.removeEventListener("pointermove", move);
  }, [gl, invalidate]);

  // A passing mouse brushes the fruit nearest to it, which then swings to rest.
  useFrame((_, delta) => {
    const state = motion.current;
    let busy = false;
    for (let step = Math.min(3, Math.max(1, Math.round(delta * 60))); step > 0; step--) {
      hung.forEach(({ at }, index) => {
        const own = (state.fruits[index] ??= { angle: 0, speed: 0 });
        const gap = (at[0] / viewport.width - state.x) * 2;
        own.speed += -0.012 * own.angle - 0.035 * own.speed + state.push * 0.00045 * Math.exp(-gap * gap * 6);
        own.angle += own.speed;
        busy ||= Math.abs(own.angle) + Math.abs(own.speed) > 0.0005;
      });
      state.push *= 0.8;
    }
    swings.current.forEach((group, index) => {
      if (group) group.rotation.z = state.fruits[index]?.angle ?? 0;
    });
    if (busy) invalidate();
  });

  return hung.map(({ fruit, at, stalk, thick, below, radius, tilt }, index) => (
    <group
      key={index}
      position={at}
      ref={(group) => {
        swings.current[index] = group;
      }}
    >
      <Rope points={stalk} thick={thick} />
      <group position={[0, below, 0]} rotation={[tilt, 0, 0]} scale={radius}>
        <group
          ref={(group) => {
            grown.current[index] = group;
          }}
        >
          <mesh geometry={TOMATO}>
            <meshPhongMaterial
              color={ripeness(fruit.used)}
              specular="#4a4a4a"
              shininess={70}
              envMap={PANES}
              combine={AddOperation}
              reflectivity={0.42}
            />
          </mesh>
          {[0, 1, 2, 3, 4, 5].map((leaf) => (
            <mesh key={leaf} geometry={LEAF} material={GREEN} rotation={[0, (leaf * Math.PI) / 3 + 0.2 * Math.sin(leaf * 7), 0]} />
          ))}
        </group>
      </group>
    </group>
  ));
}

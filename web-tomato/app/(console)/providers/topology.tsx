"use client";

import { Canvas, useFrame, useThree } from "@react-three/fiber";
import { createContext, useContext, useEffect, useMemo, useRef, useSyncExternalStore } from "react";
import { CanvasTexture, type Group, type Mesh, SRGBColorSpace, Vector3 } from "three";

import type { Schemas } from "@/lib/api/client";
import { PROVIDERS } from "@/lib/explain";

// The page's own colours, which a canvas can't read from the style sheet by itself.
const DAY = { ink: "#10291e", tomato: "#cf2617", leaf: "#2b6a43", soft: "#48604f" };
const NIGHT = { ink: "#e9f4ed", tomato: "#ff7a63", leaf: "#7fc793", soft: "#a9c4b5" };
const Colours = createContext(DAY);
const CENTRE = new Vector3(0, 0, 0);
const REDUCED = "(prefers-reduced-motion: reduce)";
const DARK = "(prefers-color-scheme: dark)";

type Model = Schemas["ProviderView"];
interface Node {
  name: string;
  at: Vector3;
  models: { model: Model; at: Vector3; size: number }[];
}

function subscribe(change: () => void) {
  const queries = [REDUCED, DARK].map((query) => window.matchMedia(query));
  for (const query of queries) query.addEventListener("change", change);
  return () => {
    for (const query of queries) query.removeEventListener("change", change);
  };
}

/** Puts each provider on its own side, and its models in a fan behind it. */
function layout(models: Model[]): Node[] {
  const names = [...new Set(models.map((model) => model.provider))];
  const most = Math.max(1, ...models.map((model) => model.calls));
  return names.map((name, index) => {
    const angle = (index / names.length) * Math.PI * 2;
    const own = models.filter((model) => model.provider === name);
    const spot = (distance: number, turn: number, height: number) =>
      new Vector3(Math.cos(angle + turn) * distance, height, Math.sin(angle + turn) * distance);
    return {
      name: PROVIDERS[name] ?? name,
      at: spot(1.7, 0, 0),
      models: own.map((model, place) => {
        const side = own.length === 1 ? 0 : place / (own.length - 1) - 0.5;
        return { model, at: spot(3.1, side * 0.5, side * 2.6), size: 0.13 + 0.2 * Math.sqrt(model.calls / most) };
      }),
    };
  });
}

export default function Topology({ models }: { models: Model[] }) {
  const still = useSyncExternalStore(subscribe, () => window.matchMedia(REDUCED).matches);
  const dark = useSyncExternalStore(subscribe, () => window.matchMedia(DARK).matches);
  return (
    // Without motion, a frame is drawn only when something changes.
    <Canvas
      flat
      aria-hidden="true"
      frameloop={still ? "demand" : "always"}
      camera={{ position: [0, 1.6, 10.4], fov: 42 }}
      dpr={[1, 2]}
    >
      <ambientLight intensity={1.6} />
      <directionalLight position={[4, 6, 5]} intensity={1.8} />
      <Colours value={dark ? NIGHT : DAY}>
        <Scene nodes={layout(models)} still={still} />
      </Colours>
    </Canvas>
  );
}

function Scene({ nodes, still }: { nodes: Node[]; still: boolean }) {
  const group = useRef<Group>(null);
  const dragging = useRef(false);
  const { gl, invalidate } = useThree();
  const colours = useContext(Colours);

  useEffect(() => {
    const canvas = gl.domElement;
    const down = (event: PointerEvent) => {
      dragging.current = true;
      canvas.setPointerCapture(event.pointerId);
    };
    const move = (event: PointerEvent) => {
      if (!dragging.current || !group.current) return;
      group.current.rotation.y += event.movementX * 0.008;
      invalidate();
    };
    const up = () => {
      dragging.current = false;
    };
    canvas.addEventListener("pointerdown", down);
    canvas.addEventListener("pointermove", move);
    canvas.addEventListener("pointerup", up);
    canvas.addEventListener("pointercancel", up);
    return () => {
      canvas.removeEventListener("pointerdown", down);
      canvas.removeEventListener("pointermove", move);
      canvas.removeEventListener("pointerup", up);
      canvas.removeEventListener("pointercancel", up);
    };
  }, [gl, invalidate]);

  useFrame((_, delta) => {
    if (!still && !dragging.current && group.current) group.current.rotation.y += Math.min(delta, 0.1) * 0.06;
  });

  return (
    <group ref={group} rotation={[0.12, 0.35, 0]}>
      <Ball at={CENTRE} size={0.42} color={colours.tomato} />
      <Label at={new Vector3(0, 0.76, 0)} text="Gateway" />
      {nodes.map((node) => (
        <group key={node.name}>
          <Stem from={CENTRE} to={node.at} />
          <Ball at={node.at} size={0.2} color={colours.ink} />
          <Label at={node.at.clone().add(new Vector3(0, 0.46, 0))} text={node.name} />
          {node.models.map(({ model, at, size }) => (
            <group key={model.model}>
              <Stem from={node.at} to={at} />
              <Ball
                at={at}
                size={size}
                color={model.breaker === "open" ? colours.tomato : model.breaker === "closed" ? colours.leaf : colours.soft}
                hollow={model.breaker === "open"}
              />
              <Label at={at.clone().add(new Vector3(0, size + 0.24, 0))} text={model.model} small />
              {!still && model.calls > 0 && model.breaker !== "open" && <Pulse from={node.at} to={at} />}
            </group>
          ))}
        </group>
      ))}
    </group>
  );
}

function Ball({ at, size, color, hollow = false }: { at: Vector3; size: number; color: string; hollow?: boolean }) {
  return (
    <mesh position={at}>
      <sphereGeometry args={[size, hollow ? 10 : 28, hollow ? 8 : 20]} />
      <meshStandardMaterial color={color} roughness={0.55} wireframe={hollow} />
    </mesh>
  );
}

function Stem({ from, to }: { from: Vector3; to: Vector3 }) {
  const mesh = useRef<Mesh>(null);
  const { leaf } = useContext(Colours);
  useEffect(() => {
    // A cylinder stands upright, so its own up is turned towards the end of the stem.
    mesh.current?.quaternion.setFromUnitVectors(new Vector3(0, 1, 0), to.clone().sub(from).normalize());
  }, [from, to]);
  return (
    <mesh ref={mesh} position={from.clone().lerp(to, 0.5)}>
      <cylinderGeometry args={[0.022, 0.022, from.distanceTo(to), 8]} />
      <meshStandardMaterial color={leaf} />
    </mesh>
  );
}

function Pulse({ from, to }: { from: Vector3; to: Vector3 }) {
  const mesh = useRef<Mesh>(null);
  const { tomato } = useContext(Colours);
  useFrame(({ clock }) => {
    mesh.current?.position.lerpVectors(from, to, (clock.elapsedTime * 0.45) % 1);
  });
  return (
    <mesh ref={mesh} position={from}>
      <sphereGeometry args={[0.055, 12, 8]} />
      <meshStandardMaterial color={tomato} />
    </mesh>
  );
}

function Label({ at, text, small = false }: { at: Vector3; text: string; small?: boolean }) {
  const { ink } = useContext(Colours);
  const { texture, ratio } = useMemo(() => {
    const canvas = document.createElement("canvas");
    const pen = canvas.getContext("2d") as CanvasRenderingContext2D;
    const font = `600 44px "Archivo Variable", sans-serif`;
    pen.font = font;
    canvas.width = Math.ceil(pen.measureText(text).width) + 16;
    canvas.height = 60;
    pen.font = font;
    pen.fillStyle = ink;
    pen.textBaseline = "middle";
    pen.fillText(text, 8, 32);
    const made = new CanvasTexture(canvas);
    made.colorSpace = SRGBColorSpace;
    return { texture: made, ratio: canvas.width / canvas.height };
  }, [text, ink]);
  // Made by hand above, so it is freed by hand too. The rest is freed by React Three Fiber.
  useEffect(() => () => texture.dispose(), [texture]);
  const height = small ? 0.34 : 0.42;
  return (
    <sprite position={at} scale={[height * ratio, height, 1]}>
      <spriteMaterial map={texture} transparent depthWrite={false} />
    </sprite>
  );
}

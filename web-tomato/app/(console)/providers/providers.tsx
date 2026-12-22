"use client";

import dynamic from "next/dynamic";
import Link from "next/link";
import { Component, type ReactNode, useState } from "react";

import { usePlatform } from "@/components/shell";
import { TraceTable } from "@/components/trace-table";
import { Button, Data, Empty, Loading, Notice, PageHead, Scroller, SectionHead, State, ui } from "@/components/ui";
import { control, read, type Schemas } from "@/lib/api/client";
import { PROVIDERS } from "@/lib/explain";
import { clock, count, ms, percent, plural, words } from "@/lib/format";
import { useScope } from "@/lib/scope";
import { useData } from "@/lib/use-data";

import styles from "./providers.module.scss";

// Three.js is large, so it is fetched only when somebody asks for the picture.
const Topology = dynamic(() => import("./topology"), {
  ssr: false,
  loading: () => <Loading label="Loading the 3D view" />,
});

export function Providers() {
  const scope = useScope();
  const { status } = usePlatform();
  const key = `${scope.team ?? ""} ${scope.range}`;
  const providers = useData(
    `providers page ${key}`,
    () => read(control.GET("/api/admin/metrics/providers", { params: { query: scope.query() } })),
    { every: 10_000, keep: true },
  );
  const rerouted = useData(
    `rerouted ${key}`,
    () => read(control.GET("/api/admin/traces", { params: { query: { ...scope.query(), fallback: true, limit: 8 } } })),
    { every: 10_000, keep: true },
  );
  const paused = providers.data?.models.filter((model) => model.breaker === "open") ?? [];

  return (
    <>
      <PageHead question="Where does traffic go when a provider fails?">
        {providers.data &&
          (paused.length > 0
            ? `${paused.map((model) => model.model).join(", ")} kept failing, so requests skip ${paused.length === 1 ? "it" : "them"} for now and use the next model on the team's route.`
            : "Every model is taking calls. If one keeps failing it is paused, and the next model on the team's route answers instead.")}
      </PageHead>
      <div className={styles.columns}>
        <div>
          <Data of={providers} label="Loading providers">
            {(data) => (
              <>
                {[...new Set(data.models.map((model) => model.provider))].map((provider) => (
                  <Provider key={provider} name={provider} models={data.models.filter((m) => m.provider === provider)} />
                ))}
                {status?.provider_mode === "fixture" && (
                  <p className={ui.soft}>These calls went to test fixtures, so the times say nothing about the real providers.</p>
                )}
              </>
            )}
          </Data>
        </div>
        <div>
          <Picture models={providers.data?.models ?? []} />
          <section>
            <SectionHead title="Latest rerouted requests">
              <Link className={ui.small} href={scope.href("/traces", { fallback: "true" })}>
                All of them
              </Link>
            </SectionHead>
            <Data of={rerouted} label="Loading requests">
              {(data) =>
                data.items.length > 0 ? (
                  <TraceTable traces={data.items} label="Rerouted requests" withDate brief />
                ) : (
                  <Empty>
                    <p>No request needed a second model in this period.</p>
                  </Empty>
                )
              }
            </Data>
          </section>
        </div>
      </div>
    </>
  );
}

function Provider({ name, models }: { name: string; models: Schemas["ProviderView"][] }) {
  return (
    <section className={styles.provider}>
      <SectionHead title={PROVIDERS[name] ?? name} />
      <Scroller label={`Models of ${PROVIDERS[name] ?? name}`}>
        <table className={`${ui.table} ${styles.models}`}>
          <thead>
            <tr>
              <th scope="col">Model</th>
              <th scope="col">State</th>
              <th scope="col" className={ui.number}>Calls</th>
              <th scope="col" className={ui.number}>Failed</th>
              <th scope="col" className={ui.number}>p50</th>
              <th scope="col" className={ui.number}>p95</th>
            </tr>
          </thead>
          <tbody>
            {models.map((model) => (
              <tr key={model.model}>
                <th scope="row">
                  {model.model}
                  {Object.keys(model.failures).length > 0 && (
                    <div className={`${ui.soft} ${ui.small}`} style={{ fontWeight: 400 }}>
                      {Object.entries(model.failures)
                        .map(([kind, times]) => `${count(times)} ${words(kind)}`)
                        .join(", ")}
                    </div>
                  )}
                </th>
                <td>
                  {model.breaker === "open" ? (
                    <State is="bad">Paused{model.opened_at && ` since ${clock(model.opened_at, false)}`}</State>
                  ) : model.breaker === "closed" ? (
                    <State is="good">Taking calls</State>
                  ) : (
                    <State is="off">Unknown</State>
                  )}
                </td>
                <td className={ui.number}>{count(model.calls)}</td>
                <td className={ui.number}>{model.calls === 0 ? "" : percent(model.error_rate)}</td>
                <td className={ui.number}>{model.calls === 0 ? "" : ms(model.duration_ms.p50)}</td>
                <td className={ui.number}>{model.calls === 0 ? "" : ms(model.duration_ms.p95)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </Scroller>
    </section>
  );
}

/** Adds nothing that the tables lack, so screen readers are sent there instead. */
function Picture({ models }: { models: Schemas["ProviderView"][] }) {
  const [open, setOpen] = useState(false);
  if (models.length === 0) return null;
  const total = models.reduce((sum, model) => sum + model.calls, 0);
  return (
    <section className={styles.provider}>
      <SectionHead title="The route as a picture">
        <Button tone="quiet" aria-expanded={open} onClick={() => setOpen(!open)}>
          {open ? "Hide 3D view" : "Show 3D view"}
        </Button>
      </SectionHead>
      {open ? (
        <>
          <NoWebGl>
            <div className={styles.scene} role="img" aria-label="The gateway joined to each provider and its models. The tables on this page hold the same facts.">
              <Topology models={models} />
            </div>
          </NoWebGl>
          <p className={`${ui.soft} ${ui.small}`}>
            Drag to turn it. Bigger balls got more calls. Green takes calls, and a red wire frame is paused.
          </p>
        </>
      ) : (
        <p className={ui.soft} style={{ marginTop: 0 }}>
          {plural(total, "call")} from the gateway to {plural(models.length, "model")} in this period.
        </p>
      )}
    </section>
  );
}

class NoWebGl extends Component<{ children: ReactNode }, { failed: boolean }> {
  override state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  override render() {
    if (!this.state.failed) return this.props.children;
    return (
      <Notice>
        <p>This browser can&apos;t draw the 3D view. The tables hold the same facts.</p>
      </Notice>
    );
  }
}

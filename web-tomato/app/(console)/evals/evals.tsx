"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useState } from "react";

import { ActionResult } from "@/components/action-result";
import { usePlatform } from "@/components/shell";
import { TeamNeeded } from "@/components/team-needed";
import { Button, ChangeButton, Data, Empty, Field, Notice, PageHead, Scroller, SectionHead, State, ui } from "@/components/ui";
import { control, read, type Schemas } from "@/lib/api/client";
import { count, inr, moment, ms, percent, plural, words } from "@/lib/format";
import { useScope } from "@/lib/scope";
import { useAction } from "@/lib/use-action";
import { useData } from "@/lib/use-data";

import styles from "./evals.module.scss";

export function Evals() {
  return (
    <>
      <PageHead question="Which prompt and model gets the most cases right?">
        Every case is asked once for each prompt version on each model, and the replies are checked against the
        right labels.
      </PageHead>
      <TeamNeeded what="Evals">{(team) => <TeamEvals key={team} team={team} />}</TeamNeeded>
    </>
  );
}

function TeamEvals({ team }: { team: string }) {
  const params = { path: { team_id: team } };
  const { set } = useScope();
  const chosen = useSearchParams().get("eval");
  const runs = useData(
    `runs ${team}`,
    () => read(control.GET("/api/admin/teams/{team_id}/evals", { params: { ...params, query: { limit: 20 } } })),
    { every: 5_000 },
  );
  const shown = chosen ?? runs.data?.[0]?.id;
  return (
    <div className={styles.columns}>
      <div className={styles.stack}>
        <Launch
          team={team}
          onStarted={(run) => {
            runs.refresh();
            set({ eval: run.id });
          }}
        />
        <section>
          <SectionHead title="Runs" />
          <Data of={runs} label="Loading runs">
            {(list) =>
              list.length === 0 ? (
                <Empty>
                  <p>No runs yet.</p>
                </Empty>
              ) : (
                <ul className={styles.runs}>
                  {list.map((run) => (
                    <li key={run.id}>
                      <div className={ui.actions} style={{ justifyContent: "space-between" }}>
                        <Button tone="quiet" aria-current={run.id === shown} onClick={() => set({ eval: run.id })}>
                          {moment(run.created_at)}
                        </Button>
                        <RunState run={run} />
                      </div>
                      <p className={`${ui.soft} ${ui.small}`}>
                        {run.prompt}, {run.dataset}
                        {run.provider_mode === "fixture" && ", test fixtures"}
                      </p>
                    </li>
                  ))}
                </ul>
              )
            }
          </Data>
        </section>
      </div>
      {shown ? (
        <Run key={shown} team={team} id={shown} onEnd={runs.refresh} />
      ) : (
        runs.data && (
          <Empty>
            <p>Start a run to compare prompt versions and models side by side.</p>
          </Empty>
        )
      )}
    </div>
  );
}

function RunState({ run }: { run: Schemas["RunView"] }) {
  if (run.status === "finished") return <State is="good">Finished</State>;
  if (run.status === "failed") return <State is="bad">Failed</State>;
  if (run.status === "cancelled") return <State is="off">Cancelled</State>;
  return <State is="off">{run.cancel_requested ? "Stopping" : run.status === "queued" ? "Waiting" : "Running"}</State>;
}

function Launch({ team, onStarted }: { team: string; onStarted: (run: Schemas["RunView"]) => void }) {
  const params = { path: { team_id: team } };
  const { status } = usePlatform();
  const { href } = useScope();
  const real = status?.provider_mode === "real";
  const setup = useData(`eval setup ${team}`, async () => {
    const [prompts, datasets, catalog] = await Promise.all([
      read(control.GET("/api/admin/teams/{team_id}/prompts", { params: { ...params, query: { limit: 200 } } })),
      read(control.GET("/api/admin/teams/{team_id}/datasets", { params: { ...params, query: { limit: 200 } } })),
      read(control.GET("/api/admin/catalog")),
    ]);
    return { prompts, datasets: [...new Set(datasets.map((dataset) => dataset.name))], catalog };
  });
  const [picked, setPicked] = useState<string | null>(null);
  const name = picked ?? setup.data?.prompts[0]?.name ?? null;
  const prompt = useData(name && `eval prompt ${team} ${name}`, () =>
    read(control.GET("/api/admin/teams/{team_id}/prompts/{name}", { params: { path: { team_id: team, name: name ?? "" } } })),
  );
  const [planned, setPlanned] = useState<{ plan: Schemas["RunPlan"]; estimate: Schemas["Estimate"]; key: string } | null>(null);
  const action = useAction();

  const estimate = (form: FormData) =>
    action.run(async () => {
      const plan = {
        prompt: String(form.get("prompt")),
        prompt_versions: form.getAll("version").map(Number).sort((a, b) => a - b),
        dataset: String(form.get("dataset")),
        models: form.getAll("model").map(String),
      };
      const found = await read(control.POST("/api/admin/teams/{team_id}/evals/estimate", { params, body: plan }));
      // The key makes a second click start nothing new.
      setPlanned({ plan, estimate: found, key: crypto.randomUUID() });
    });
  const start = (budget: string | null) =>
    action.run(async () => {
      if (!planned) return;
      const run = await read(
        control.POST("/api/admin/teams/{team_id}/evals", {
          params,
          body: {
            ...planned.plan,
            provider_mode: planned.estimate.provider_mode,
            idempotency_key: planned.key,
            ...(budget ? { budget_inr: budget } : {}),
          },
        }),
      );
      setPlanned(null);
      onStarted(run);
    });

  return (
    <section>
      <SectionHead title="Start a run" />
      <Data of={setup} label="Loading prompts and datasets">
        {({ prompts, datasets, catalog }) => {
          if (prompts.length === 0 || datasets.length === 0) {
            return (
              <Empty>
                <p>A run needs a prompt and a labelled dataset. The refund example on the prompts page brings both.</p>
                <Link className={ui.button} href={href("/prompts")}>
                  Go to prompts
                </Link>
              </Empty>
            );
          }
          // One model of each provider, so the first comparison is between providers.
          const first = new Set<string>();
          const usual = catalog.models.filter((model) => !first.has(model.provider) && first.add(model.provider));
          return (
            <form
              className={styles.form}
              aria-label="Start a run"
              onChange={() => setPlanned(null)}
              onSubmit={(event) => {
                event.preventDefault();
                const form = new FormData(event.currentTarget);
                if (planned) void start(real ? String(form.get("budget")) : null);
                else void estimate(form);
              }}
            >
              <Field label="Prompt">
                {(props) => (
                  <select {...props} name="prompt" value={name ?? ""} onChange={(event) => setPicked(event.target.value)}>
                    {prompts.map((item) => (
                      <option key={item.id} value={item.name}>
                        {item.name}
                      </option>
                    ))}
                  </select>
                )}
              </Field>
              <fieldset key={`${name} ${prompt.data?.versions.length}`}>
                <legend>Versions</legend>
                {prompt.data?.versions.slice(0, 8).map((version, index) => (
                  <label key={version.number} className={ui.check}>
                    <input type="checkbox" name="version" value={version.number} defaultChecked={index < 2} />
                    <span>Version {version.number}</span>
                  </label>
                ))}
              </fieldset>
              <Field label="Dataset">
                {(props) => (
                  <select {...props} name="dataset">
                    {datasets.map((dataset) => (
                      <option key={dataset}>{dataset}</option>
                    ))}
                  </select>
                )}
              </Field>
              <fieldset>
                <legend>Models</legend>
                {catalog.models.map((model) => (
                  <label key={model.id} className={ui.check}>
                    <input type="checkbox" name="model" value={model.id} defaultChecked={usual.includes(model)} />
                    <span>{model.id}</span>
                  </label>
                ))}
              </fieldset>
              <ActionResult of={action} />
              {planned && (
                <Notice>
                  <p>
                    {plural(planned.estimate.calls, "call")}, at most {inr(planned.estimate.maximum_inr)}.{" "}
                    {real ? "This spends real money." : "Test fixtures answer, so no provider is paid."}
                  </p>
                </Notice>
              )}
              {planned && real && (
                <Field label="Stop at this many rupees">
                  {(props) => <input {...props} name="budget" type="number" min={0} step="any" required onChange={(event) => event.stopPropagation()} />}
                </Field>
              )}
              {planned ? (
                <ChangeButton type="submit" tone="primary" disabled={action.busy}>
                  Start the run
                </ChangeButton>
              ) : (
                <ChangeButton type="submit" disabled={action.busy || !prompt.data}>
                  Work out the cost
                </ChangeButton>
              )}
            </form>
          );
        }}
      </Data>
    </section>
  );
}

function Run({ team, id, onEnd }: { team: string; id: string; onEnd: () => void }) {
  const params = { path: { team_id: team, run_id: id } };
  const [over, setOver] = useState(false);
  const run = useData(
    `run ${id}`,
    async () => {
      const found = await read(control.GET("/api/admin/teams/{team_id}/evals/{run_id}", { params }));
      if (!over && found.finished_at !== null) {
        setOver(true);
        onEnd();
      }
      return found;
    },
    { every: over ? undefined : 1_500 },
  );
  const action = useAction();
  const cancel = () =>
    action.run(async () => {
      await read(control.POST("/api/admin/teams/{team_id}/evals/{run_id}/cancel", { params }));
      run.refresh();
    });
  return (
    <div>
      <Data of={run} label="Loading the run">
        {(data) => (
          <div className={styles.stack}>
            <section>
              <SectionHead title={`${data.prompt} on ${data.dataset}, version ${data.dataset_version}`}>
                <RunState run={data} />
              </SectionHead>
              {data.provider_mode === "fixture" && (
                <Notice>
                  <p>
                    Test fixtures gave these answers. The scores show that evals work. They say nothing about
                    OpenAI&apos;s or Gemini&apos;s models.
                  </p>
                </Notice>
              )}
              {data.problem && (
                <Notice tone="error">
                  <p>{words(data.problem)}</p>
                </Notice>
              )}
              <ActionResult of={action} />
              <Cells run={data} />
              <div className={ui.actions} style={{ marginTop: 16 }}>
                <span>
                  {count(data.cases_done)} of {count(data.cases_total)} answers in. {data.finished_at === null ? "Cost so far" : "Cost"}{" "}
                  {inr(data.cost_inr)} of at
                  most {inr(data.budget_inr)}.
                </span>
                {data.finished_at === null ? (
                  <ChangeButton disabled={action.busy || data.cancel_requested} onClick={cancel}>
                    Stop the run
                  </ChangeButton>
                ) : (
                  <a className={ui.button} href={`/api/admin/teams/${team}/evals/${id}/export?format=csv`} download>
                    Download as CSV
                  </a>
                )}
              </div>
            </section>
            {data.finished_at !== null && <Mistakes team={team} id={id} />}
          </div>
        )}
      </Data>
    </div>
  );
}

function Cells({ run }: { run: Schemas["RunDetail"] }) {
  const best = Math.max(...run.cells.map((cell) => cell.correct));
  return (
    <Scroller label="Results for each version and model">
      <table className={styles.cells} style={{ minWidth: 90 + run.models.length * 130 }}>
        <colgroup>
          <col />
          {run.models.map((model) => (
            <col key={model} />
          ))}
        </colgroup>
        <thead>
          <tr>
            <th scope="col">Prompt</th>
            {run.models.map((model) => (
              <th key={model} scope="col">
                {model}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {run.prompt_versions.map((version) => (
            <tr key={version}>
              <th scope="row">Version {version}</th>
              {run.models.map((model) => {
                const cell = run.cells.find((item) => item.model === model && item.prompt_version === version);
                if (!cell) return <td key={model}>No result</td>;
                const leads = run.finished_at !== null && best > 0 && cell.correct === best;
                return (
                  <td key={model} data-best={leads} data-testid="cell">
                    <p className={styles.score}>{cell.accuracy === null ? "Waiting" : percent(cell.accuracy)}</p>
                    <p>
                      {count(cell.correct)} of {plural(cell.cases, "case")} right{leads && ", the most"}
                    </p>
                    <p className={`${ui.soft} ${ui.small}`}>
                      {cell.failed + cell.skipped > 0 && `${count(cell.failed + cell.skipped)} without an answer. `}
                      {inr(cell.cost_inr)}, half within {ms(cell.latency_ms_p50)}
                    </p>
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </Scroller>
  );
}

function Mistakes({ team, id }: { team: string; id: string }) {
  const { set } = useScope();
  const [all, setAll] = useState(false);
  const results = useData(`results ${id}`, () =>
    read(control.GET("/api/admin/teams/{team_id}/evals/{run_id}/results", { params: { path: { team_id: team, run_id: id } } })),
  );
  return (
    <section>
      <SectionHead title="Cases that went wrong" />
      <Data of={results} label="Loading cases">
        {(list) => {
          const wrong = list.filter((result) => !result.correct);
          if (wrong.length === 0) return <p>Every answer was right.</p>;
          return (
            <>
            <Scroller label="Cases that went wrong">
              <table className={ui.table}>
                <thead>
                  <tr>
                    <th scope="col">Case</th>
                    <th scope="col">Version</th>
                    <th scope="col">Model</th>
                    <th scope="col">Right label</th>
                    <th scope="col">Answer</th>
                    <th scope="col">Request</th>
                  </tr>
                </thead>
                <tbody>
                  {wrong.slice(0, all ? undefined : 12).map((result) => {
                    const request = result.request_ids.at(-1);
                    return (
                      <tr key={`${result.case_id} ${result.prompt_version} ${result.model}`}>
                        <th scope="row">{result.case_id}</th>
                        <td>{result.prompt_version}</td>
                        <td>{result.model}</td>
                        <td>{result.expected}</td>
                        <td>
                          {result.status === "answered"
                            ? (result.actual ?? "Not one of the labels")
                            : words(result.error_code ?? result.status)}
                        </td>
                        <td>
                          {request && (
                            <Button tone="quiet" aria-label={`Open the request for ${result.case_id}`} onClick={() => set({ trace: request })}>
                              Open
                            </Button>
                          )}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </Scroller>
            {!all && wrong.length > 12 && (
              <Button style={{ marginTop: 12 }} onClick={() => setAll(true)}>
                Show all {count(wrong.length)}
              </Button>
            )}
            </>
          );
        }}
      </Data>
    </section>
  );
}

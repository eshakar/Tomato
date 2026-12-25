"use client";

import { AnimatePresence } from "framer-motion";
import { useSearchParams } from "next/navigation";
import { useState } from "react";

import { ActionResult } from "@/components/action-result";
import { Drawer } from "@/components/drawer";
import { Glass } from "@/components/glass";
import { TeamNeeded } from "@/components/team-needed";
import { Button, ChangeButton, Data, Empty, Field, PageHead, SectionHead, State, ui } from "@/components/ui";
import { control, read, type Schemas } from "@/lib/api/client";
import { moment, words } from "@/lib/format";
import { useScope } from "@/lib/scope";
import { useAction } from "@/lib/use-action";
import { useData } from "@/lib/use-data";

import { Diff } from "./diff";
import { Editor } from "./editor";
import styles from "./prompts.module.scss";

export function Prompts() {
  return (
    <>
      <PageHead question="What changes if I promote this version?">
        Callers use a prompt by name. They get whichever version is promoted, from the next request on.
      </PageHead>
      <TeamNeeded what="Prompts">{(team) => <TeamPrompts key={team} team={team} />}</TeamNeeded>
    </>
  );
}

function TeamPrompts({ team }: { team: string }) {
  const params = { path: { team_id: team } };
  const { set } = useScope();
  const wanted = useSearchParams().get("prompt");
  const [adding, setAdding] = useState(false);
  const action = useAction();
  const prompts = useData(`prompts ${team}`, () =>
    read(control.GET("/api/admin/teams/{team_id}/prompts", { params: { ...params, query: { limit: 200 } } })),
  );
  const example = () =>
    action.run(async () => {
      const added = await read(control.POST("/api/admin/teams/{team_id}/examples/refunds", { params }));
      prompts.refresh();
      set({ prompt: added.prompt });
    });

  return (
    <Data of={prompts} label="Loading prompts">
      {(list) => {
        const name = list.find((prompt) => prompt.name === wanted)?.name ?? list[0]?.name;
        return (
          <>
            <ActionResult of={action} />
            {name === undefined ? (
              <Empty>
                <p>
                  This team has no prompts yet. Write one, or add the refund example. It brings a prompt
                  with two versions and a labelled dataset to test them on.
                </p>
              </Empty>
            ) : null}
            <div className={styles.top}>
              {name !== undefined && (
                <Field label="Prompt">
                  {(props) => (
                    <select {...props} value={name} onChange={(event) => set({ prompt: event.target.value })}>
                      {list.map((prompt) => (
                        <option key={prompt.id} value={prompt.name}>
                          {prompt.name}
                        </option>
                      ))}
                    </select>
                  )}
                </Field>
              )}
              <ChangeButton onClick={() => setAdding(true)}>Write a new prompt</ChangeButton>
              {!list.some((prompt) => prompt.name.startsWith("refund")) && (
                <ChangeButton disabled={action.busy} onClick={example}>
                  Add the refund example
                </ChangeButton>
              )}
            </div>
            {name !== undefined && <Prompt key={name} team={team} name={name} />}
            <AnimatePresence>
              {adding && (
                <NewPrompt
                  team={team}
                  onClose={() => setAdding(false)}
                  onAdded={(added) => {
                    setAdding(false);
                    prompts.refresh();
                    set({ prompt: added });
                  }}
                />
              )}
            </AnimatePresence>
          </>
        );
      }}
    </Data>
  );
}

function NewPrompt({ team, onClose, onAdded }: { team: string; onClose: () => void; onAdded: (name: string) => void }) {
  const action = useAction();
  return (
    <Drawer as="box" title="Write a new prompt" closeLabel="Cancel" onClose={onClose}>
      <ActionResult of={action} />
      <form
        className={ui.loading}
        onSubmit={(event) => {
          event.preventDefault();
          const form = new FormData(event.currentTarget);
          const body = { name: String(form.get("name")).trim(), description: String(form.get("description")) };
          void action.run(async () => {
            await read(control.POST("/api/admin/teams/{team_id}/prompts", { params: { path: { team_id: team } }, body }));
            onAdded(body.name);
          });
        }}
      >
        <Field label="Name" hint="Small letters, digits and dashes, such as order-summary.">
          {(props) => <input {...props} name="name" required maxLength={63} pattern="[a-z][a-z0-9\-]*" autoComplete="off" />}
        </Field>
        <Field label="What is it for?">{(props) => <input {...props} name="description" maxLength={500} />}</Field>
        <Button type="submit" tone="primary" disabled={action.busy}>
          Add prompt
        </Button>
      </form>
    </Drawer>
  );
}

function Prompt({ team, name }: { team: string; name: string }) {
  const params = { path: { team_id: team, name } };
  const prompt = useData(`prompt ${team} ${name}`, () =>
    read(control.GET("/api/admin/teams/{team_id}/prompts/{name}", { params })),
  );
  const releases = useData(`releases ${team} ${name}`, () =>
    read(control.GET("/api/admin/teams/{team_id}/prompts/{name}/releases", { params: { ...params, query: { limit: 10 } } })),
  );
  const [start, setStart] = useState<number | null>(null);
  const [asking, setAsking] = useState<{ to: "promote"; version: number } | { to: "rollback" } | null>(null);
  const action = useAction();
  const ask = (what: NonNullable<typeof asking>) => {
    action.clear();
    setAsking(what);
  };
  const refresh = () => {
    prompt.refresh();
    releases.refresh();
  };

  const release = (active: number | null) =>
    action.run(async () => {
      if (!asking) return;
      if (asking.to === "promote") {
        await read(
          control.POST("/api/admin/teams/{team_id}/prompts/{name}/promote", {
            params,
            body: { version: asking.version, expected_active: active },
          }),
        );
      } else if (active !== null) {
        await read(
          control.POST("/api/admin/teams/{team_id}/prompts/{name}/rollback", { params, body: { expected_active: active } }),
        );
      }
      const was = asking;
      setAsking(null);
      refresh();
      return was.to === "promote" ? `Version ${was.version} is live.` : "Rolled back to the version before.";
    });

  return (
    <Data of={prompt} label="Loading the prompt">
      {(data) => {
        const newest = data.versions[0]?.number ?? null;
        const base = data.versions.find((version) => version.number === (start ?? newest));
        return (
          <Glass className={styles.columns}>
            <Editor
              key={`${base?.number ?? "new"}`}
              team={team}
              name={name}
              base={base}
              onSaved={() => {
                setStart(null);
                refresh();
              }}
            />
            <div>
              <section>
                <SectionHead title="Versions">
                  {data.active_version !== null && (releases.data?.length ?? 0) > 1 && (
                    <ChangeButton tone="quiet" onClick={() => ask({ to: "rollback" })}>
                      Roll back
                    </ChangeButton>
                  )}
                </SectionHead>
                {!asking && <ActionResult of={action} />}
                {data.versions.length === 0 ? (
                  <Empty>
                    <p>No versions yet. Save the first one from the editor.</p>
                  </Empty>
                ) : (
                  <ul className={styles.versions}>
                    {data.versions.map((version) => (
                      <li key={version.number}>
                        <div className={ui.actions} style={{ justifyContent: "space-between" }}>
                          <strong>Version {version.number}</strong>
                          {version.number === data.active_version ? (
                            <State is="good">Live</State>
                          ) : (
                            <ChangeButton
                              aria-label={`Promote version ${version.number}`}
                              onClick={() => ask({ to: "promote", version: version.number })}
                            >
                              Promote
                            </ChangeButton>
                          )}
                        </div>
                        <p className={`${ui.soft} ${ui.small}`}>
                          {version.note ? `${version.note} ` : ""}Saved {moment(version.created_at)}.{" "}
                          {version.number !== base?.number && (
                            <Button tone="quiet" aria-label={`Edit from this one, version ${version.number}`} onClick={() => setStart(version.number)}>
                              Edit from this one
                            </Button>
                          )}
                        </p>
                      </li>
                    ))}
                  </ul>
                )}
              </section>
              {data.versions.length > 1 && <Compare team={team} name={name} versions={data.versions} active={data.active_version} />}
              <section>
                <SectionHead title="What went live, and when" />
                <Data of={releases} label="Loading releases">
                  {(list) =>
                    list.length === 0 ? (
                      <Empty>
                        <p>Nothing was promoted yet, so callers can&apos;t use this prompt.</p>
                      </Empty>
                    ) : (
                      <ul className={styles.versions}>
                        {list.map((item) => (
                          <li key={item.id}>
                            <p>
                              Version {item.version} {words(item.action)}
                            </p>
                            <p className={`${ui.soft} ${ui.small}`}>
                              {item.actor}, {moment(item.at)}
                            </p>
                          </li>
                        ))}
                      </ul>
                    )
                  }
                </Data>
              </section>
            </div>
            <AnimatePresence>
              {asking && (
                <Drawer
                  title={asking.to === "promote" ? `Promote version ${asking.version}?` : "Roll back?"}
                  closeLabel="Cancel"
                  onClose={() => setAsking(null)}
                >
                  <ActionResult of={action} />
                  {asking.to === "promote" ? (
                    <>
                      <p>
                        {data.active_version === null
                          ? "It becomes the first live version. Callers can use this prompt from then on."
                          : `It takes over from version ${data.active_version} on the next request. This is what changes:`}
                      </p>
                      {data.active_version !== null && (
                        <Diff team={team} name={name} before={data.active_version} after={asking.version} />
                      )}
                    </>
                  ) : (
                    <p>The version that was live before version {data.active_version} takes over again on the next request.</p>
                  )}
                  <ChangeButton tone="primary" disabled={action.busy} onClick={() => release(data.active_version)}>
                    {asking.to === "promote" ? `Promote version ${asking.version}` : "Roll back"}
                  </ChangeButton>
                </Drawer>
              )}
            </AnimatePresence>
          </Glass>
        );
      }}
    </Data>
  );
}

function Compare({ team, name, versions, active }: { team: string; name: string; versions: Schemas["VersionView"][]; active: number | null }) {
  const newest = versions[0]?.number ?? 1;
  const [after, setAfter] = useState(newest);
  const [before, setBefore] = useState(active !== null && active !== newest ? active : (versions[1]?.number ?? 1));
  const choices = versions.map((version) => (
    <option key={version.number} value={version.number}>
      Version {version.number}
    </option>
  ));
  return (
    <section>
      <SectionHead title="Compare two versions" />
      <div className={ui.actions} style={{ marginBottom: 12 }}>
        <Field label="From">
          {(props) => (
            <select {...props} value={before} onChange={(event) => setBefore(Number(event.target.value))}>
              {choices}
            </select>
          )}
        </Field>
        <Field label="To">
          {(props) => (
            <select {...props} value={after} onChange={(event) => setAfter(Number(event.target.value))}>
              {choices}
            </select>
          )}
        </Field>
      </div>
      <Diff team={team} name={name} before={before} after={after} />
    </section>
  );
}

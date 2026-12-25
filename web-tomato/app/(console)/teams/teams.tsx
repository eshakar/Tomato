"use client";

import { useState } from "react";

import { ActionResult } from "@/components/action-result";
import { Drawer } from "@/components/drawer";
import { Glass } from "@/components/glass";
import { usePlatform } from "@/components/shell";
import { Button, ChangeButton, Data, Empty, Field, Meter, PageHead, Scroller, SectionHead, State, ui } from "@/components/ui";
import { control, read, type Schemas } from "@/lib/api/client";
import { count, day, inr, words } from "@/lib/format";
import { useScope } from "@/lib/scope";
import { useAction } from "@/lib/use-action";
import { useData } from "@/lib/use-data";

import { Activity } from "./activity";
import { Keys } from "./keys";
import { Settings } from "./settings";
import styles from "./teams.module.scss";

export function Teams() {
  const scope = useScope();
  const [adding, setAdding] = useState(false);
  return (
    <>
      <PageHead question="What may each team spend, and how do its requests travel?">
        {scope.team
          ? "Changes reach the gateway within a second or two."
          : "Open a team to change its keys, budget, route, cache and blocked topics."}
      </PageHead>
      <div className={ui.actions} style={{ marginBottom: 20 }}>
        {scope.team && <Button onClick={() => scope.set({ team: null })}>All teams</Button>}
        <ChangeButton tone={scope.team ? undefined : "primary"} onClick={() => setAdding(true)}>
          Add a team
        </ChangeButton>
      </div>
      {scope.team ? <Team key={scope.team} id={scope.team} /> : <TeamList />}
      {adding && <NewTeam onClose={() => setAdding(false)} />}
    </>
  );
}

function TeamList() {
  const { teams } = usePlatform();
  const { set } = useScope();
  return (
    <Data of={teams} label="Loading teams">
      {(list) =>
        list.length === 0 ? (
          <Empty>
            <p>There are no teams yet. A team holds a budget, and its keys are what callers use.</p>
          </Empty>
        ) : (
          <Glass>
            <section>
              <Scroller label="Teams">
                <table className={ui.table}>
                  <thead>
                    <tr>
                      <th scope="col">Team</th>
                      <th scope="col">State</th>
                      <th scope="col">Route</th>
                      <th scope="col" className={ui.number}>Requests a minute</th>
                      <th scope="col" className={ui.number}>Monthly budget</th>
                    </tr>
                  </thead>
                  <tbody>
                    {list.map((team) => (
                      <tr key={team.id}>
                        <th scope="row">
                          <Button tone="quiet" onClick={() => set({ team: team.id })}>
                            {team.name}
                          </Button>
                        </th>
                        <td><State is={team.active ? "good" : "off"}>{team.active ? "On" : "Off"}</State></td>
                        <td>{words(team.config.route_strategy ?? "")}</td>
                        <td className={ui.number}>{count(team.config.rpm ?? 0)}</td>
                        <td className={ui.number}>{inr(team.config.monthly_budget_inr ?? 0)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </Scroller>
            </section>
          </Glass>
        )
      }
    </Data>
  );
}

function NewTeam({ onClose }: { onClose: () => void }) {
  const { teams } = usePlatform();
  const { set } = useScope();
  const action = useAction();

  function submit(form: FormData) {
    void action.run(async () => {
      const body = {
        name: String(form.get("name")).trim(),
        config: { monthly_budget_inr: String(form.get("budget")) },
      };
      const team = await read(control.POST("/api/admin/teams", { body }));
      teams.refresh();
      onClose();
      set({ team: team.id });
    });
  }

  return (
    <Drawer as="box" title="Add a team" closeLabel="Cancel" onClose={onClose}>
      <ActionResult of={action} />
      <form
        className={styles.form}
        onSubmit={(event) => {
          event.preventDefault();
          submit(new FormData(event.currentTarget));
        }}
      >
        <Field label="Name">
          {(props) => <input {...props} name="name" required maxLength={100} autoComplete="off" />}
        </Field>
        <Field label="Monthly budget in rupees" hint="Requests stop when it is used up. 0 stops all paid calls.">
          {(props) => <input {...props} name="budget" type="number" min={0} step="any" defaultValue={500} required />}
        </Field>
        <Button type="submit" tone="primary" disabled={action.busy}>
          Add team
        </Button>
      </form>
    </Drawer>
  );
}

function Team({ id }: { id: string }) {
  const params = { path: { team_id: id } };
  const team = useData(`team ${id}`, () => read(control.GET("/api/admin/teams/{team_id}", { params })));
  const usage = useData(
    `usage ${id}`,
    () => read(control.GET("/api/admin/teams/{team_id}/usage", { params })),
    { every: 15_000 },
  );
  return (
    <Data of={team} label="Loading the team">
      {(data) => (
        <>
          <Name team={data} onChange={team.refresh} />
          <Glass className={styles.columns}>
            <div>
              <section>
                <SectionHead title="Budget this month" />
                <Data of={usage} label="Loading the budget">
                  {(used) => <Usage usage={used} />}
                </Data>
              </section>
              {/* A new version of the settings starts the form afresh. */}
              <Settings
                key={data.config_version}
                team={data}
                onSaved={() => {
                  team.refresh();
                  usage.refresh();
                }}
              />
            </div>
            <div>
              <Keys team={id} />
              <Cache team={id} />
              <Activity team={id} version={data.config_version} />
            </div>
          </Glass>
        </>
      )}
    </Data>
  );
}

function Name({ team, onChange }: { team: Schemas["TeamView"]; onChange: () => void }) {
  const { teams } = usePlatform();
  const action = useAction();
  const flip = () =>
    action.run(async () => {
      await read(
        control.PATCH("/api/admin/teams/{team_id}", {
          params: { path: { team_id: team.id } },
          body: { active: !team.active, expected_version: team.config_version },
        }),
      );
      teams.refresh();
      onChange();
      return team.active ? "The team is off. Its keys no longer work." : "The team is on again.";
    });
  return (
    <>
      <div className={styles.name}>
        <h2>{team.name}</h2>
        <State is={team.active ? "good" : "off"}>{team.active ? "On" : "Off"}</State>
        <ChangeButton tone="quiet" disabled={action.busy} onClick={flip}>
          {team.active ? "Turn off" : "Turn on"}
        </ChangeButton>
      </div>
      <ActionResult of={action} />
    </>
  );
}

function Usage({ usage }: { usage: Schemas["UsageView"] }) {
  const budget = Number(usage.budget_inr);
  const taken = Number(usage.spent_inr) + Number(usage.reserved_inr);
  return (
    <div className={styles.budget}>
      <p>
        <strong>{inr(usage.remaining_inr)} left</strong> of {inr(budget)}. {inr(usage.spent_inr)} is spent
        {Number(usage.reserved_inr) > 0 && ` and ${inr(usage.reserved_inr)} is held for running requests`}.
      </p>
      <Meter used={budget === 0 ? 1 : taken / budget} label="Budget used" />
      <p className={`${ui.soft} ${ui.small}`}>
        {count(usage.spent_tokens)} tokens used
        {usage.token_cap === null ? ", with no token limit" : ` of ${count(usage.token_cap)}`}. Resets on{" "}
        {day(usage.resets_at)}.
      </p>
    </div>
  );
}

function Cache({ team }: { team: string }) {
  const params = { path: { team_id: team } };
  const cache = useData(`cache ${team}`, () => read(control.GET("/api/admin/teams/{team_id}/cache", { params })));
  const action = useAction();
  const [asking, setAsking] = useState(false);
  const clear = () =>
    action.run(async () => {
      const { removed } = await read(control.DELETE("/api/admin/teams/{team_id}/cache", { params }));
      setAsking(false);
      cache.refresh();
      return `Removed ${count(removed)} stored answers.`;
    });
  return (
    <section>
      <SectionHead title="Stored answers" />
      <ActionResult of={action} />
      <Data of={cache} label="Loading the cache">
        {(data) => (
          <>
            <p style={{ marginTop: 0 }}>
              {count(data.entries)} stored. Over the last week {count(data.hits)} requests were answered
              from the cache and {count(data.misses)} were not.
            </p>
            {asking ? (
              <div className={ui.actions}>
                <span>Remove all {count(data.entries)}? The next requests will cost money again.</span>
                <ChangeButton tone="danger" disabled={action.busy} onClick={clear}>
                  Remove stored answers
                </ChangeButton>
                <Button onClick={() => setAsking(false)}>Keep them</Button>
              </div>
            ) : (
              <ChangeButton disabled={data.entries === 0} onClick={() => setAsking(true)}>
                Remove stored answers
              </ChangeButton>
            )}
          </>
        )}
      </Data>
    </section>
  );
}

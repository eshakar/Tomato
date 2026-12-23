"use client";

import { AnimatePresence } from "framer-motion";
import { useState } from "react";

import { ActionResult } from "@/components/action-result";
import { Drawer } from "@/components/drawer";
import { Button, ChangeButton, Data, Empty, Field, SectionHead, State, ui } from "@/components/ui";
import { control, read, type Schemas } from "@/lib/api/client";
import { moment } from "@/lib/format";
import { useAction } from "@/lib/use-action";
import { useData } from "@/lib/use-data";

import styles from "./teams.module.scss";

type Key = Schemas["KeyView"];

const OVERLAPS = [
  [0, "Now"],
  [3_600, "In an hour"],
  [86_400, "In a day"],
] as const;

export function Keys({ team }: { team: string }) {
  const params = { path: { team_id: team } };
  const keys = useData(`keys ${team}`, () => read(control.GET("/api/admin/teams/{team_id}/keys", { params })));
  const action = useAction();
  // The only place a new key ever is in this page: memory, until the box closes.
  const [secret, setSecret] = useState<string | null>(null);
  const [asking, setAsking] = useState<{ key: Key; to: "rotate" | "revoke" } | null>(null);

  const create = () =>
    action.run(async () => {
      const issued = await read(control.POST("/api/admin/teams/{team_id}/keys", { params }));
      setSecret(issued.api_key);
      keys.refresh();
    });

  const change = (overlap: number) =>
    action.run(async () => {
      if (!asking) return;
      const target = { path: { team_id: team, key_id: asking.key.id } };
      if (asking.to === "rotate") {
        const issued = await read(
          control.POST("/api/admin/teams/{team_id}/keys/{key_id}/rotate", {
            params: target,
            body: { overlap_seconds: overlap },
          }),
        );
        setSecret(issued.api_key);
      } else {
        await read(control.DELETE("/api/admin/teams/{team_id}/keys/{key_id}", { params: target }));
      }
      setAsking(null);
      keys.refresh();
      return asking.to === "revoke" ? `${asking.key.prefix}… no longer works.` : undefined;
    });

  return (
    <section>
      <SectionHead title="API keys">
        <a
          href="/client"
          target="_blank"
          rel="noopener"
          className={ui.small}
          title="The team signs in there with one of these keys and sees only its own usage"
        >
          Open the client page
        </a>
        <ChangeButton disabled={action.busy} onClick={create}>
          Create a key
        </ChangeButton>
      </SectionHead>
      {!asking && <ActionResult of={action} />}
      <Data of={keys} label="Loading keys">
        {(list) =>
          list.length === 0 ? (
            <Empty>
              <p>No keys yet. Callers need one to use the gateway as this team.</p>
            </Empty>
          ) : (
            <ul className={styles.list}>
              {list.map((key) => (
                <KeyRow key={key.id} of={key} ask={(to) => {
                    action.clear();
                    setAsking({ key, to });
                  }} />
              ))}
            </ul>
          )
        }
      </Data>
      <AnimatePresence>
        {secret && <NewKey key="secret" secret={secret} onClose={() => setSecret(null)} />}
        {asking && (
          <Drawer
            key="ask"
            as="box"
            title={asking.to === "rotate" ? "Replace this key?" : "Revoke this key?"}
            closeLabel="Cancel"
            onClose={() => setAsking(null)}
          >
            <ActionResult of={action} />
            <form
              className={styles.form}
              onSubmit={(event) => {
                event.preventDefault();
                void change(Number(new FormData(event.currentTarget).get("overlap") ?? 0));
              }}
            >
              <p>
                {asking.to === "rotate"
                  ? `You get a new key to use in place of ${asking.key.prefix}….`
                  : `Anything that still uses ${asking.key.prefix}… stops working at once. This can't be undone.`}
              </p>
              {asking.to === "rotate" && (
                <Field label="When should the old key stop working?">
                  {(props) => (
                    <select {...props} name="overlap" defaultValue={3_600}>
                      {OVERLAPS.map(([seconds, text]) => (
                        <option key={seconds} value={seconds}>
                          {text}
                        </option>
                      ))}
                    </select>
                  )}
                </Field>
              )}
              <Button type="submit" tone={asking.to === "rotate" ? "primary" : "danger"} disabled={action.busy}>
                {asking.to === "rotate" ? "Replace key" : "Revoke key"}
              </Button>
            </form>
          </Drawer>
        )}
      </AnimatePresence>
    </section>
  );
}

function KeyRow({ of: key, ask }: { of: Key; ask: (to: "rotate" | "revoke") => void }) {
  const [now] = useState(() => Date.now());
  const ends = key.revoked_at ? Date.parse(key.revoked_at) : null;
  const over = ends !== null && ends <= now;
  return (
    <li>
      <div className={ui.actions} style={{ justifyContent: "space-between" }}>
        <strong className={ui.code}>{key.prefix}…</strong>
        <State is={ends === null ? "good" : "off"}>
          {ends === null ? "Works" : over ? "Revoked" : `Works until ${moment(key.revoked_at as string)}`}
        </State>
      </div>
      <div className={ui.actions} style={{ justifyContent: "space-between" }}>
        <span className={`${ui.soft} ${ui.small}`}>Created {moment(key.created_at)}</span>
        {!over && (
          <span className={ui.actions}>
            {ends === null && (
              <ChangeButton tone="quiet" aria-label={`Replace ${key.prefix}`} onClick={() => ask("rotate")}>
                Replace
              </ChangeButton>
            )}
            <ChangeButton tone="quiet" aria-label={`Revoke ${key.prefix}`} onClick={() => ask("revoke")}>
              Revoke
            </ChangeButton>
          </span>
        )}
      </div>
    </li>
  );
}

function NewKey({ secret, onClose }: { secret: string; onClose: () => void }) {
  const [copied, setCopied] = useState<"yes" | "no" | null>(null);
  const copy = () =>
    navigator.clipboard
      .writeText(secret)
      .then(() => setCopied("yes"))
      .catch(() => setCopied("no"));
  return (
    <Drawer as="box" title="Copy this key now" closeLabel="I have saved it" onClose={onClose}>
      <p>This is the only time it is shown. Tomato keeps a fingerprint of it, not the key itself.</p>
      <p>
        The team also signs in to the{" "}
        <a href="/client" target="_blank" rel="noopener">
          client page
        </a>{" "}
        with this key, to see its own spending and requests.
      </p>
      <code className={styles.secret} data-testid="new-key">
        {secret}
      </code>
      <div className={ui.actions}>
        <Button tone="primary" onClick={() => void copy()}>
          Copy key
        </Button>
        <span role="status">
          {copied === "yes" && "Copied."}
          {copied === "no" && "The browser did not allow copying. Select the key and copy it yourself."}
        </span>
      </div>
    </Drawer>
  );
}

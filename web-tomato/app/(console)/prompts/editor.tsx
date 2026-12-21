"use client";

import { useState } from "react";

import { ActionResult } from "@/components/action-result";
import { Button, ChangeButton, Field, SectionHead, ui } from "@/components/ui";
import { control, read, type Schemas } from "@/lib/api/client";
import { count, words } from "@/lib/format";
import { useAction } from "@/lib/use-action";

import styles from "./prompts.module.scss";

type Message = Schemas["PromptMessage"];
type Role = Message["role"];
type Variable = Schemas["Variable"];
type Value = string | number | boolean;

const ROLES: Record<Role, string> = {
  system: "Instructions (system)",
  developer: "Instructions (developer)",
  user: "User",
  assistant: "Assistant",
};
// The same shape as in python-tomato/shared/prompts.py.
const PLACEHOLDER = /\{\{ *([a-z][a-z0-9_]{0,62}) *\}\}/g;

function names(messages: Message[]): string[] {
  return [...new Set(messages.flatMap((message) => [...message.content.matchAll(PLACEHOLDER)].map((found) => found[1] ?? "")))];
}

/** What was typed, as the variable's own type. The API explains anything that does not fit. */
function typed(text: string, type: Variable["type"]): Value {
  if (type === "boolean") return text === "true";
  if (type === "integer" || type === "number") return text.trim() === "" || Number.isNaN(Number(text)) ? text : Number(text);
  return text;
}

export function Editor({
  team,
  name,
  base,
  onSaved,
}: {
  team: string;
  name: string;
  base: Schemas["VersionView"] | undefined;
  onSaved: () => void;
}) {
  const [messages, setMessages] = useState<Message[]>(
    (base?.messages as Message[] | undefined) ?? [{ role: "system", content: "" }],
  );
  const [settings, setSettings] = useState<Record<string, Variable>>(base?.variables ?? {});
  const [values, setValues] = useState<Record<string, string>>({});
  const [note, setNote] = useState("");
  const [preview, setPreview] = useState<Schemas["Preview"] | null>(null);
  const showing = useAction();
  const saving = useAction();

  const used = names(messages);
  const variables = Object.fromEntries(used.map((variable) => [variable, settings[variable] ?? { type: "string" as const }]));
  const change = (index: number, part: Partial<Message>) =>
    setMessages(messages.map((message, at) => (at === index ? { ...message, ...part } : message)));
  const configure = (variable: string, part: Partial<Variable>) =>
    setSettings({ ...settings, [variable]: { ...variables[variable], ...part } });

  const show = () =>
    showing.run(async () => {
      setPreview(null);
      const given = Object.fromEntries(
        used.filter((variable) => values[variable] !== undefined && values[variable] !== "")
          .map((variable) => [variable, typed(values[variable] ?? "", variables[variable]?.type)]),
      );
      setPreview(
        await read(
          control.POST("/api/admin/teams/{team_id}/prompts/preview", {
            params: { path: { team_id: team } },
            body: { content: { messages, variables }, values: given },
          }),
        ),
      );
    });

  const save = () =>
    saving.run(async () => {
      const version = await read(
        control.POST("/api/admin/teams/{team_id}/prompts/{name}/versions", {
          params: { path: { team_id: team, name } },
          body: { messages, variables, note },
        }),
      );
      setNote("");
      onSaved();
      return `Saved as version ${version.number}. It is not live until you promote it.`;
    });

  return (
    <div className={styles.stack}>
      <section>
        <SectionHead title={base ? `Edit from version ${base.number}` : "Write the first version"} />
        <p className={ui.hint} style={{ marginBottom: 14 }}>
          Write {"{{name}}"} where a value goes in. A saved version never changes, so saving makes a new one.
        </p>
        {messages.map((message, index) => (
          <div key={index} className={styles.message}>
            <div className={ui.actions} style={{ marginBottom: 6 }}>
              <select
                className={ui.input}
                style={{ width: "auto" }}
                aria-label={`Role of message ${index + 1}`}
                value={message.role}
                onChange={(event) => change(index, { role: event.target.value as Role })}
              >
                {Object.entries(ROLES).map(([value, text]) => (
                  <option key={value} value={value}>
                    {text}
                  </option>
                ))}
              </select>
              {messages.length > 1 && (
                <Button tone="quiet" onClick={() => setMessages(messages.filter((_, at) => at !== index))}>
                  Remove message
                </Button>
              )}
            </div>
            <textarea
              className={ui.input}
              aria-label={`Text of message ${index + 1}`}
              value={message.content}
              onChange={(event) => change(index, { content: event.target.value })}
            />
          </div>
        ))}
        <Button onClick={() => setMessages([...messages, { role: "user", content: "" }])}>Add a message</Button>
      </section>

      {used.length > 0 && (
        <section>
          <SectionHead title="Values" />
          {used.map((variable) => {
            const setting = variables[variable] as Variable;
            return (
              <fieldset key={variable} className={styles.variable}>
                <legend>{variable}</legend>
                <Field label="Kind">
                  {(props) => (
                    <select
                      {...props}
                      value={setting.type ?? "string"}
                      onChange={(event) =>
                        // A default or a list of choices belongs to the old kind.
                        configure(variable, { type: event.target.value as Variable["type"], default: null, choices: null })
                      }
                    >
                      <option value="string">Text</option>
                      <option value="integer">Whole number</option>
                      <option value="number">Number</option>
                      <option value="boolean">True or false</option>
                    </select>
                  )}
                </Field>
                <Field label="Used when left out">
                  {(props) => (
                    <input
                      {...props}
                      value={setting.default === null || setting.default === undefined ? "" : String(setting.default)}
                      onChange={(event) =>
                        configure(variable, {
                          default: event.target.value === "" ? null : typed(event.target.value, setting.type),
                        })
                      }
                    />
                  )}
                </Field>
                <Field label="Try with">
                  {(props) => (
                    <input
                      {...props}
                      value={values[variable] ?? ""}
                      onChange={(event) => setValues({ ...values, [variable]: event.target.value })}
                    />
                  )}
                </Field>
              </fieldset>
            );
          })}
        </section>
      )}

      <section>
        <SectionHead title="Preview">
          <Button disabled={showing.busy} onClick={show}>
            Show what the model gets
          </Button>
        </SectionHead>
        <ActionResult of={showing} />
        {preview ? (
          <>
            <ol className={styles.preview} data-testid="preview">
              {preview.messages.map((message, index) => (
                <li key={index}>
                  <strong>{ROLES[message.role as Role] ?? message.role}</strong>
                  {message.content}
                </li>
              ))}
            </ol>
            {Object.keys(preview.redactions).length > 0 && (
              <p>
                Removed before sending:{" "}
                {Object.entries(preview.redactions)
                  .map(([what, times]) => `${count(times)} ${words(what)}`)
                  .join(", ")}
                .
              </p>
            )}
          </>
        ) : (
          <p className={ui.soft} style={{ marginTop: 0 }}>
            Nothing is stored and no model is called.
          </p>
        )}
      </section>

      <section>
        <SectionHead title="Save" />
        <ActionResult of={saving} />
        <Field label="What did you change?">
          {(props) => <input {...props} value={note} maxLength={500} onChange={(event) => setNote(event.target.value)} />}
        </Field>
        <ChangeButton
          tone="primary"
          disabled={saving.busy || messages.some((message) => message.content.trim() === "")}
          onClick={save}
          style={{ marginTop: 12 }}
        >
          Save as a new version
        </ChangeButton>
      </section>
    </div>
  );
}

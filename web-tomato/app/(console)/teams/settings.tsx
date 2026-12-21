"use client";

import { ActionResult } from "@/components/action-result";
import { ChangeButton, Field, Notice, SectionHead, ui } from "@/components/ui";
import { usePlatform } from "@/components/shell";
import { control, read, type Schemas } from "@/lib/api/client";
import { inr } from "@/lib/format";
import { useAction } from "@/lib/use-action";
import { useData } from "@/lib/use-data";

import styles from "./teams.module.scss";

const STRATEGIES: Record<Schemas["RouteStrategy"], string> = {
  cheapest: "Cheapest model first",
  fastest: "Fastest model first",
  best_quality: "Best model first",
};

export function Settings({ team, onSaved }: { team: Schemas["TeamView"]; onSaved: () => void }) {
  const { config } = team;
  const { teams } = usePlatform();
  const action = useAction();
  const catalog = useData("catalog", () => read(control.GET("/api/admin/catalog")));
  const allowed = config.allowed_models ?? [];

  function save(form: FormData) {
    void action.run(async () => {
      const cap = String(form.get("token_cap")).trim();
      const wanted: Schemas["TeamConfigPatch"] = {
        monthly_budget_inr: String(form.get("budget")),
        monthly_token_cap: cap === "" ? null : Number(cap),
        rpm: Number(form.get("rpm")),
        route_strategy: String(form.get("strategy")) as Schemas["RouteStrategy"],
        cache_enabled: form.get("cache") === "on",
        cache_ttl_seconds: Math.round(Number(form.get("ttl")) * 60),
        cache_similarity_threshold: String(Number(form.get("similarity")) / 100),
        blocked_topics: String(form.get("topics"))
          .split("\n")
          .map((topic) => topic.trim())
          .filter(Boolean),
      };
      if (catalog.data) wanted.allowed_models = form.getAll("model").map(String);
      await read(
        control.PATCH("/api/admin/teams/{team_id}", {
          params: { path: { team_id: team.id } },
          body: { config: wanted, expected_version: team.config_version },
        }),
      );
      teams.refresh();
      onSaved();
      return "Saved.";
    });
  }

  return (
    <section>
      <SectionHead title="Settings" />
      <form
        className={styles.form}
        aria-label="Team settings"
        onSubmit={(event) => {
          event.preventDefault();
          save(new FormData(event.currentTarget));
        }}
      >
        <div className={styles.pair}>
          <Field label="Monthly budget in rupees" hint="0 stops all paid calls.">
            {(props) => (
              <input {...props} name="budget" type="number" min={0} step="any" required defaultValue={Number(config.monthly_budget_inr)} />
            )}
          </Field>
          <Field label="Monthly token limit" hint="Leave empty for no limit.">
            {(props) => <input {...props} name="token_cap" type="number" min={0} step={1} defaultValue={config.monthly_token_cap ?? ""} />}
          </Field>
          <Field label="Requests a minute">
            {(props) => <input {...props} name="rpm" type="number" min={0} step={1} required defaultValue={config.rpm} />}
          </Field>
        </div>

        <Field label="Which model gets a request first?" hint="If it fails, the next one in the same order is tried.">
          {(props) => (
            <select {...props} name="strategy" defaultValue={config.route_strategy}>
              {Object.entries(STRATEGIES).map(([value, text]) => (
                <option key={value} value={value}>
                  {text}
                </option>
              ))}
            </select>
          )}
        </Field>
        <fieldset className={styles.models}>
          <legend>Models this team may use</legend>
          <p className={ui.hint}>With none ticked, every model is allowed. Prices are for a million tokens, in and out.</p>
          {catalog.error && (
            <Notice tone="error">
              <p>{catalog.error} The models stay as they are.</p>
            </Notice>
          )}
          {catalog.data?.models.map((model) => (
            <label key={model.id} className={ui.check}>
              <input type="checkbox" name="model" value={model.id} defaultChecked={allowed.includes(model.id)} />
              <span>
                {model.id}{" "}
                <span className={`${ui.soft} ${ui.small}`}>
                  {inr(model.input_inr_per_million)} in, {inr(model.output_inr_per_million)} out
                </span>
              </span>
            </label>
          ))}
        </fieldset>

        <label className={ui.check}>
          <input type="checkbox" name="cache" defaultChecked={config.cache_enabled} />
          <span>Reuse stored answers for questions that mean the same</span>
        </label>
        <div className={styles.pair}>
          <Field label="Keep answers for, in minutes">
            {(props) => (
              <input {...props} name="ttl" type="number" min={1} step="any" required defaultValue={(config.cache_ttl_seconds ?? 3600) / 60} />
            )}
          </Field>
          <Field label="How alike must questions be, in %" hint="Between 50 and 100.">
            {(props) => (
              <input {...props} name="similarity" type="number" min={50} max={100} step="any" required defaultValue={Number((Number(config.cache_similarity_threshold) * 100).toFixed(3))} />
            )}
          </Field>
        </div>

        <Field label="Blocked topics" hint="One on each line. Requests about them are refused before any model is called.">
          {(props) => <textarea {...props} name="topics" rows={4} defaultValue={(config.blocked_topics ?? []).join("\n")} />}
        </Field>
        <div>
          <ActionResult of={action} />
          <ChangeButton type="submit" tone="primary" disabled={action.busy}>
            {action.busy ? "Saving" : "Save settings"}
          </ChangeButton>
        </div>
      </form>
    </section>
  );
}

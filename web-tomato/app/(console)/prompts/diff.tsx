"use client";

import { Data, ui } from "@/components/ui";
import { control, read, type Schemas } from "@/lib/api/client";
import { useData } from "@/lib/use-data";

import styles from "./prompts.module.scss";

export function Diff({ team, name, before, after }: { team: string; name: string; before: number; after: number }) {
  const diff = useData(
    `diff ${team} ${name} ${before} ${after}`,
    () =>
      read(
        control.GET("/api/admin/teams/{team_id}/prompts/{name}/diff", {
          params: { path: { team_id: team, name }, query: { before, after } },
        }),
      ),
    { keep: true },
  );
  return (
    <Data of={diff} label="Comparing versions">
      {(data) => <Lines diff={data} />}
    </Data>
  );
}

function kind(line: string): string | undefined {
  if (/^(---|\+\+\+|@@)/.test(line)) return "place";
  if (line.startsWith("+")) return "added";
  return line.startsWith("-") ? "removed" : undefined;
}

function Lines({ diff }: { diff: Schemas["DiffView"] }) {
  const variables = [
    ["Added", diff.variables_added],
    ["Removed", diff.variables_removed],
    ["Changed", diff.variables_changed],
  ].filter((entry): entry is [string, string[]] => (entry[1]?.length ?? 0) > 0);
  return (
    <>
      {diff.lines.length === 0 ? (
        <p className={ui.soft}>The text is the same.</p>
      ) : (
        // The + and - at the start of a line say the same as its colour.
        <div className={styles.diff} role="region" aria-label="Changed lines" tabIndex={0}>
          {diff.lines.map((line, index) => (
            <div key={index} data-kind={kind(line)}>
              {line}
            </div>
          ))}
        </div>
      )}
      {variables.map(([label, names]) => (
        <p key={label}>
          {label} variables: {names.join(", ")}.
        </p>
      ))}
    </>
  );
}

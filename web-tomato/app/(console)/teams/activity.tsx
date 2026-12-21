"use client";

import { Data, SectionHead, ui } from "@/components/ui";
import { control, read } from "@/lib/api/client";
import { moment } from "@/lib/format";
import { useData } from "@/lib/use-data";

import styles from "./teams.module.scss";

/** The audit trail of one team. `version` makes it read again after a change. */
export function Activity({ team, version }: { team: string; version: number }) {
  const audit = useData(
    `audit ${team} ${version}`,
    () => read(control.GET("/api/admin/audit", { params: { query: { team_id: team, limit: 10 } } })),
    { every: 15_000, keep: true },
  );
  return (
    <section>
      <SectionHead title="Who changed what" />
      <Data of={audit} label="Loading changes">
        {(entries) => (
          <ul className={styles.list}>
            {entries.map((entry) => (
              <li key={entry.id}>
                <p>
                  {/* "key.issued" to "Key issued" */}
                  {entry.action.replace(/[._]/g, " ").replace(/^./, (first) => first.toUpperCase())}
                </p>
                <p className={`${ui.soft} ${ui.small}`}>
                  {entry.actor}, {moment(entry.at)}
                </p>
              </li>
            ))}
          </ul>
        )}
      </Data>
    </section>
  );
}

"use client";

import Link from "next/link";
import type { ReactNode } from "react";

import { useScope } from "@/lib/scope";

import { usePlatform } from "./shell";
import { Data, Empty, Field, ui } from "./ui";

/** For pages about one team: asks for it when the bar above says "All teams". */
export function TeamNeeded({ what, children }: { what: string; children: (team: string) => ReactNode }) {
  const scope = useScope();
  const { teams } = usePlatform();
  if (scope.team) return children(scope.team);
  return (
    <Data of={teams} label="Loading teams">
      {(list) =>
        list.length === 0 ? (
          <Empty>
            <p>There are no teams yet. {what} belong to a team, so add one first.</p>
            <Link className={ui.button} href={scope.href("/teams")}>
              Add a team
            </Link>
          </Empty>
        ) : (
          <div style={{ maxWidth: 360 }}>
            <Field label="Choose a team" hint={`${what} belong to one team.`}>
              {(props) => (
                <select {...props} value="" onChange={(event) => scope.set({ team: event.target.value })}>
                  <option value="" disabled>
                    Team
                  </option>
                  {list.map((team) => (
                    <option key={team.id} value={team.id}>
                      {team.name}
                    </option>
                  ))}
                </select>
              )}
            </Field>
          </div>
        )
      }
    </Data>
  );
}

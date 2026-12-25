"use client";

import EvalsIcon from "@hugeicons/core-free-icons/TestTube01Icon";
import OverviewIcon from "@hugeicons/core-free-icons/DashboardSpeed01Icon";
import PromptsIcon from "@hugeicons/core-free-icons/NoteEditIcon";
import ProvidersIcon from "@hugeicons/core-free-icons/ServerStack01Icon";
import RefundsIcon from "@hugeicons/core-free-icons/ReturnRequestIcon";
import TeamsIcon from "@hugeicons/core-free-icons/UserGroupIcon";
import TracesIcon from "@hugeicons/core-free-icons/Route01Icon";
import { HugeiconsIcon } from "@hugeicons/react";
import { AnimatePresence, motion, MotionConfig } from "framer-motion";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { createContext, type ReactNode, useContext, useState } from "react";

import { control, messageOf, read, type Schemas } from "@/lib/api/client";
import { type Range, RANGES, useScope } from "@/lib/scope";
import { fetchSystemStatus, type SystemStatus } from "@/lib/status";
import { type Loaded, useData } from "@/lib/use-data";

import { useSession } from "./session";
import styles from "./shell.module.scss";
import { TraceDrawer } from "./trace-drawer";
import { Button } from "./ui";

const PAGES = [
  ["/", "Overview", OverviewIcon],
  ["/traces", "Traces", TracesIcon],
  ["/teams", "Teams", TeamsIcon],
  ["/providers", "Providers", ProvidersIcon],
  ["/prompts", "Prompts", PromptsIcon],
  ["/evals", "Evals", EvalsIcon],
  ["/refunds", "Refunds", RefundsIcon],
] as const;

interface Platform {
  teams: Loaded<Schemas["TeamView"][]>;
  status: SystemStatus | null;
  /** The name of a team, also for one that the list does not hold. */
  teamName: (id: string | null | undefined) => string;
}

const PlatformContext = createContext<Platform | null>(null);

export function usePlatform(): Platform {
  const found = useContext(PlatformContext);
  if (!found) throw new Error("usePlatform needs the shell around it");
  return found;
}

export function Shell({ children }: { children: ReactNode }) {
  const scope = useScope();
  const path = usePathname();
  const session = useSession();
  const [problem, setProblem] = useState<string | null>(null);
  const teams = useData("teams", () =>
    read(control.GET("/api/admin/teams", { params: { query: { limit: 200 } } })),
  );
  const status = useData("status", () => fetchSystemStatus(AbortSignal.timeout(8_000)), {
    every: 30_000,
  });
  const listed = teams.data ?? [];

  const platform: Platform = {
    teams,
    status: status.data,
    teamName: (id) => {
      if (!id) return "No valid key";
      return listed.find((team) => team.id === id)?.name ?? `Team ${id.slice(0, 8)}`;
    },
  };

  return (
    <MotionConfig reducedMotion="user">
      <PlatformContext value={platform}>
        <a className={styles.skip} href="#main">
          Skip to the page
        </a>
        <div className={styles.shell}>
          <div className={styles.side}>
            <Link className={styles.brand} href={scope.href("/")}>
              Tomato
            </Link>
            <nav className={styles.nav} aria-label="Pages">
              <ul>
                {PAGES.map(([target, name, icon]) => (
                  <li key={target}>
                    <Link
                      href={scope.href(target)}
                      aria-current={path === target ? "page" : undefined}
                    >
                      {/* One pane that slides to the page you are on. */}
                      {path === target && (
                        <motion.span layoutId="here" className={styles.here} transition={{ duration: 0.25, ease: "easeOut" }} />
                      )}
                      <HugeiconsIcon icon={icon} size={20} strokeWidth={1.7} aria-hidden="true" />
                      <span>{name}</span>
                    </Link>
                  </li>
                ))}
              </ul>
            </nav>
            <div className={styles.foot}>
              <p>{session.name}</p>
              {session.read_only && <p className={styles.readOnly}>Read-only</p>}
              <Button
                tone="quiet"
                onClick={() => session.signOut().catch((cause) => setProblem(messageOf(cause)))}
              >
                Sign out
              </Button>
              {problem && <p role="alert">{problem}</p>}
            </div>
          </div>
          <div className={styles.body}>
            <div className={styles.bar}>
              <label>
                Team
                <select
                  value={scope.team ?? ""}
                  onChange={(event) => scope.set({ team: event.target.value || null })}
                >
                  <option value="">All teams</option>
                  {scope.team && !listed.some((team) => team.id === scope.team) && (
                    <option value={scope.team}>{platform.teamName(scope.team)}</option>
                  )}
                  {listed.map((team) => (
                    <option key={team.id} value={team.id}>
                      {team.name}
                      {team.active ? "" : " (off)"}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                Time
                <select
                  value={scope.range}
                  onChange={(event) => scope.set({ range: event.target.value as Range })}
                >
                  {Object.entries(RANGES).map(([value, { label }]) => (
                    <option key={value} value={value}>
                      {label}
                    </option>
                  ))}
                </select>
              </label>
              <p className={styles.mode}>
                {status.data?.provider_mode === "fixture" &&
                  "Demo data: replies come from test fixtures, not real models. "}
                <Link href="/status">Platform status</Link>
              </p>
            </div>
            <main id="main" className={styles.main} tabIndex={-1}>
              {children}
            </main>
          </div>
        </div>
        <AnimatePresence>
          {scope.trace && (
            <TraceDrawer
              key={scope.trace}
              requestId={scope.trace}
              onClose={() => scope.set({ trace: null })}
            />
          )}
        </AnimatePresence>
      </PlatformContext>
    </MotionConfig>
  );
}

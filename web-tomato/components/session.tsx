"use client";

import {
  createContext,
  type FormEvent,
  type ReactNode,
  useCallback,
  useContext,
  useEffect,
  useState,
} from "react";

import { control, messageOf, read, type Schemas, SIGNED_OUT } from "@/lib/api/client";
import { useData } from "@/lib/use-data";

import { Condensation } from "./condensation";
import styles from "./session.module.scss";
import { Button, Field, Loading, Notice, ui } from "./ui";
import { type Fruit, Vine } from "./vine";

const DOOR: Fruit[] = [{ name: "", used: 0.9, size: 1, note: "" }];

type Session = Schemas["SessionView"] & { signOut: () => Promise<void> };

const SessionContext = createContext<Session>({
  name: "",
  read_only: true,
  expires_at: "",
  signOut: async () => {},
});

export function useSession(): Session {
  return useContext(SessionContext);
}

/** Shows the console to someone who is signed in, and the sign-in form to everyone else. */
export function SessionGate({ children }: { children: ReactNode }) {
  const [over, setOver] = useState<"left" | "ended" | null>(null);
  const [signed, setSigned] = useState<Schemas["SessionView"] | null>(null);
  const found = useData("session", async () => ({
    session: await read(control.GET("/api/admin/session")),
  }));

  useEffect(() => {
    const onSignedOut = () => {
      setSigned(null);
      setOver((before) => before ?? "ended");
    };
    window.addEventListener(SIGNED_OUT, onSignedOut);
    return () => window.removeEventListener(SIGNED_OUT, onSignedOut);
  }, []);

  const signOut = useCallback(async () => {
    await read(control.DELETE("/api/admin/session"));
    // The console unmounts, and everything it had in memory goes with it.
    setSigned(null);
    setOver("left");
  }, []);

  const signIn = (session: Schemas["SessionView"]) => {
    setOver(null);
    setSigned(session);
  };
  const session = signed ?? (over ? null : (found.data?.session ?? null));
  if (session) {
    return <SessionContext value={{ ...session, signOut }}>{children}</SessionContext>;
  }
  const checking = found.data === null && !found.error;
  return (
    <main className={styles.page}>
      {/* Not while checking: somebody who is signed in goes straight on, and needs none of it. */}
      {!checking && (
        <>
          <Vine kind="huge" fruits={DOOR} className={styles.fruit} />
          <Condensation className={styles.drops} />
        </>
      )}
      <div className={styles.panel}>
        <p className={styles.brand}>Tomato</p>
        <h1 className={styles.title}>See what your AI requests cost, and who answered</h1>
        {checking ? (
          <Loading label="Checking your session" />
        ) : (
          <SignIn problem={found.error} over={over} onSigned={signIn} />
        )}
      </div>
    </main>
  );
}

function SignIn({
  problem,
  over,
  onSigned,
}: {
  problem: string | null;
  over: "left" | "ended" | null;
  onSigned: (session: Schemas["SessionView"]) => void;
}) {
  const [error, setError] = useState(problem);
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    setBusy(true);
    setError(null);
    try {
      const body = {
        token: String(form.get("token")).trim(),
        name: String(form.get("name")).trim(),
        read_only: form.get("read_only") === "on",
      };
      onSigned(await read(control.POST("/api/admin/session", { body })));
    } catch (cause) {
      setError(messageOf(cause));
      setBusy(false);
    }
  }

  return (
    <>
      <p className={styles.lead}>
        {over === "ended"
          ? "Your session has ended. Sign in again to go on."
          : over === "left"
            ? "You are signed out."
            : "Sign in with the admin token."}
      </p>
      {error && (
        <Notice tone="error">
          <p>{error}</p>
        </Notice>
      )}
      <form className={styles.form} onSubmit={submit}>
        <Field label="Your name" hint="Shown beside your changes in the audit trail.">
          {(props) => <input {...props} name="name" required maxLength={40} autoComplete="name" />}
        </Field>
        <Field
          label="Admin token"
          hint="TOMATO_ADMIN_TOKEN in .env, or .local\admin-token for a local run. It is not kept in this browser."
        >
          {(props) => (
            <input {...props} name="token" type="password" required autoComplete="off" />
          )}
        </Field>
        <label className={ui.check}>
          <input type="checkbox" name="read_only" />
          <span>Only look, change nothing</span>
        </label>
        <Button type="submit" tone="primary" busy={busy}>
          {busy ? "Signing in" : "Sign in"}
        </Button>
      </form>
    </>
  );
}

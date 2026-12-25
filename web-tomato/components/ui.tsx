"use client";

import { type ButtonHTMLAttributes, type ReactNode, useId } from "react";

import { clock } from "@/lib/format";
import { ripeness } from "@/lib/ripeness";
import type { Loaded } from "@/lib/use-data";

import { useSession } from "./session";
import styles from "./ui.module.scss";

type Tone = "primary" | "danger" | "quiet";

/** `busy` turns a small wheel beside the words, for work that somebody waits for. */
export function Button({
  tone,
  type = "button",
  className = "",
  busy = false,
  disabled,
  children,
  ...rest
}: ButtonHTMLAttributes<HTMLButtonElement> & { tone?: Tone; busy?: boolean }) {
  return (
    <button type={type} data-tone={tone} className={`${styles.button} ${className}`} disabled={disabled || busy} {...rest}>
      {busy && <span className={styles.spinner} aria-hidden="true" />}
      {children}
    </button>
  );
}

/** A button that changes something. A read-only session sees it, but cannot use it. */
export function ChangeButton({
  disabled,
  title,
  ...rest
}: ButtonHTMLAttributes<HTMLButtonElement> & { tone?: Tone }) {
  const { read_only: readOnly } = useSession();
  return (
    <Button
      disabled={disabled || readOnly}
      title={readOnly ? "This session is read-only" : title}
      {...rest}
    />
  );
}

/** Every page asks one question and answers it in a sentence. */
export function PageHead({ question, children }: { question: string; children?: ReactNode }) {
  return (
    <header className={styles.head}>
      <h1 className={styles.question}>{question}</h1>
      <div className={styles.answer}>{children}</div>
    </header>
  );
}

export function SectionHead({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <div className={styles.sectionHead}>
      <h2 className={styles.sectionTitle}>{title}</h2>
      {children}
    </div>
  );
}

export function Notice({ tone, children }: { tone?: "error" | "good"; children: ReactNode }) {
  return (
    <div className={styles.notice} data-tone={tone} role={tone === "error" ? "alert" : "status"}>
      {children}
    </div>
  );
}

export function Loading({ label = "Loading" }: { label?: string }) {
  return (
    <div className={styles.loading} role="status" aria-label={label}>
      <span />
      <span />
      <span />
    </div>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className={styles.empty}>{children}</div>;
}

/** Shows what was loaded, or the state it is in instead: loading, failed, or out of date. */
export function Data<T>({
  of,
  children,
  label,
}: {
  of: Loaded<T>;
  children: (data: T) => ReactNode;
  label?: string;
}) {
  const problem = of.error && (
    <Notice tone="error">
      <p>
        {of.error}
        {of.data !== null && of.at !== null && ` The figures below are from ${clock(of.at)}.`}
      </p>
      <Button tone="quiet" onClick={of.refresh}>
        Try again
      </Button>
    </Notice>
  );
  if (of.data === null) return problem || <Loading label={label} />;
  return (
    <>
      {problem}
      <div style={{ opacity: of.pending || of.error ? 0.6 : undefined }} aria-busy={of.pending}>
        {children(of.data)}
      </div>
    </>
  );
}

export function Field({
  label,
  hint,
  children,
}: {
  label: string;
  hint?: ReactNode;
  children: (props: { id: string; className: string; "aria-describedby"?: string }) => ReactNode;
}) {
  const id = useId();
  return (
    <div className={styles.field}>
      <label htmlFor={id}>{label}</label>
      {children({
        id,
        className: styles.input,
        "aria-describedby": hint ? `${id}-hint` : undefined,
      })}
      {hint && (
        <p id={`${id}-hint`} className={styles.hint}>
          {hint}
        </p>
      )}
    </div>
  );
}

export function Scroller({ label, children }: { label: string; children: ReactNode }) {
  return (
    // Focusable, so that a wide table can be scrolled with the keyboard.
    <div className={styles.scroller} role="region" aria-label={label} tabIndex={0}>
      {children}
    </div>
  );
}

export function State({ is, children }: { is: "good" | "bad" | "off"; children: ReactNode }) {
  return (
    <span className={styles.state} data-state={is}>
      {children}
    </span>
  );
}

export function Meter({ used, label }: { used: number; label: string }) {
  const share = Math.min(1, Math.max(0, used));
  return (
    <span
      className={styles.meter}
      role="meter"
      aria-label={label}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={Math.round(share * 100)}
    >
      <span style={{ width: `${share * 100}%`, background: ripeness(share) }} />
    </span>
  );
}

export { styles as ui };

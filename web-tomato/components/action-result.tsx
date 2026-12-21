import type { Action } from "@/lib/use-action";

import { Notice } from "./ui";

export function ActionResult({ of }: { of: Action }) {
  if (of.error) {
    return (
      <Notice tone="error">
        <p>{of.error}</p>
      </Notice>
    );
  }
  return of.done ? (
    <Notice tone="good">
      <p>{of.done}</p>
    </Notice>
  ) : null;
}

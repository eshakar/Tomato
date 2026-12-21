import { type ReactNode, Suspense } from "react";

import { SessionGate } from "@/components/session";
import { Shell } from "@/components/shell";

export default function ConsoleLayout({ children }: { children: ReactNode }) {
  return (
    <SessionGate>
      {/* The team and the time range come from the address, which a prerendered page lacks. */}
      <Suspense>
        <Shell>{children}</Shell>
      </Suspense>
    </SessionGate>
  );
}

import type { Metadata } from "next";

import { Evals } from "./evals";

export const metadata: Metadata = { title: "Evals" };

export default function EvalsPage() {
  return <Evals />;
}

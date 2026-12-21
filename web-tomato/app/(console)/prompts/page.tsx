import type { Metadata } from "next";

import { Prompts } from "./prompts";

export const metadata: Metadata = { title: "Prompts" };

export default function PromptsPage() {
  return <Prompts />;
}

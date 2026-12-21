import type { Metadata } from "next";

import { Providers } from "./providers";

export const metadata: Metadata = { title: "Providers" };

export default function ProvidersPage() {
  return <Providers />;
}

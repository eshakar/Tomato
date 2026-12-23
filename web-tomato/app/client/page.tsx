import type { Metadata } from "next";

import { ClientDashboard } from "./client";

export const metadata: Metadata = {
  title: "Your API usage",
  description: "Your team's spending, requests and keys on the Tomato API.",
};

export default function ClientPage() {
  return <ClientDashboard />;
}

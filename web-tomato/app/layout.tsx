import "@fontsource-variable/archivo/wdth.css";
import "./globals.scss";

import type { Metadata } from "next";
import type { ReactNode } from "react";

export const metadata: Metadata = {
  title: { default: "Tomato", template: "%s | Tomato" },
  description: "Operations console for the Tomato AI gateway.",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en-IN">
      <body>{children}</body>
    </html>
  );
}

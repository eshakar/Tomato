import type { NextConfig } from "next";

const config: NextConfig = {
  poweredByHeader: false,
  // Set only by the Dockerfile. `next start`, used natively, does not support standalone output.
  output: process.env.TOMATO_STANDALONE === "1" ? "standalone" : undefined,
  turbopack: { root: import.meta.dirname },
};

export default config;

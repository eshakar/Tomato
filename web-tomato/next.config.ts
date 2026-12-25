import type { NextConfig } from "next";

// On Vercel the APIs run on their own server (docs/deployment.md). The browser still calls
// /api and /v1 on this origin, so the HttpOnly session cookies stay first-party, and these
// rewrites forward them there. Elsewhere the proxy in front routes them, and this is unset.
// TOMATO_API_BESIDE=1 (the root vercel.json) means the APIs are in the same Vercel project, and
// Vercel routes to them.
const api = process.env.TOMATO_API_ORIGIN;
if (process.env.VERCEL === "1" && !api && process.env.TOMATO_API_BESIDE !== "1") {
  throw new Error("Set TOMATO_API_ORIGIN, the API server's https origin, in the Vercel project.");
}
if (api && !/^https?:\/\/[a-z0-9.-]+(:\d+)?$/.test(api)) {
  throw new Error("TOMATO_API_ORIGIN must be an origin such as https://api.example.com, with no path.");
}

const config: NextConfig = {
  poweredByHeader: false,
  // Set only by the Dockerfile. `next start`, used natively, does not support standalone output.
  output: process.env.TOMATO_STANDALONE === "1" ? "standalone" : undefined,
  turbopack: { root: import.meta.dirname },
  async rewrites() {
    if (!api) return [];
    return [
      { source: "/api/:path*", destination: `${api}/api/:path*` },
      { source: "/v1/:path*", destination: `${api}/v1/:path*` },
    ];
  },
};

export default config;

// Mirrors SystemStatus in python-tomato/shared/contracts.py.

export type CheckState = "ok" | "failed" | "unknown";

export interface Component {
  name: string;
  state: CheckState;
  detail: string;
}

export interface SystemStatus {
  status: "ok" | "degraded";
  environment: string;
  provider_mode: string;
  checked_at: string;
  dependencies: Component[];
  services: Component[];
  not_implemented: { name: string; phase: number }[];
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function isSystemStatus(value: unknown): value is SystemStatus {
  return (
    isRecord(value) &&
    (value.status === "ok" || value.status === "degraded") &&
    typeof value.checked_at === "string" &&
    Array.isArray(value.dependencies) &&
    Array.isArray(value.services) &&
    Array.isArray(value.not_implemented)
  );
}

export async function fetchSystemStatus(signal: AbortSignal): Promise<SystemStatus> {
  const response = await fetch("/api/health", { signal, cache: "no-store" });
  // 503 is a valid answer here: the body says which component is failing.
  if (!response.ok && response.status !== 503) {
    throw new Error(`The health endpoint answered with HTTP ${response.status}.`);
  }
  const body: unknown = await response.json().catch(() => null);
  if (!isSystemStatus(body)) {
    throw new Error("The health endpoint sent a reply this page can't read.");
  }
  return body;
}

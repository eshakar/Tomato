import createClient from "openapi-fetch";

import type { components, paths as ControlPaths } from "./control";
import type { components as RefundComponents, paths as RefundPaths } from "./refunds";

export type Schemas = components["schemas"];
export type RefundSchemas = RefundComponents["schemas"];

export const SIGNED_OUT = "tomato:signed-out";

/** The session is an HttpOnly cookie, so no script here ever holds a credential for it. */
export const control = createClient<ControlPaths>({
  credentials: "same-origin",
  cache: "no-store",
  headers: { "X-Tomato-Console": "1" },
});

export const refunds = createClient<RefundPaths>({ credentials: "omit", cache: "no-store" });

/** The customer page. Its sign-in is an HttpOnly cookie on /api/refunds, never seen by script. */
export const shop = createClient<RefundPaths>({
  credentials: "same-origin",
  cache: "no-store",
  headers: { "X-Tomato-Shop": "1" },
});

/** The client dashboard. A team signs in with one of its keys; the browser only keeps an HttpOnly
 * cookie on /api/client, and the key itself is never stored. */
export const client = createClient<ControlPaths>({
  credentials: "same-origin",
  cache: "no-store",
  headers: { "X-Tomato-Client": "1" },
});

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

function explain(status: number, body: unknown): string {
  const detail =
    typeof body === "object" && body !== null && "detail" in body ? body.detail : undefined;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    const problems = detail.map((item: { loc?: unknown[]; msg?: string }) => {
      const field = (item.loc ?? []).filter((part) => part !== "body").join(".");
      return `${field ? `${field}: ` : ""}${item.msg ?? "is not valid"}`;
    });
    return problems.join(". ");
  }
  return status >= 500
    ? `The API can't answer right now (HTTP ${status}).`
    : `The request was refused (HTTP ${status}).`;
}

interface Reply<T> {
  data?: T;
  error?: unknown;
  response: Response;
}

/** The data of a reply, or an ApiError whose message can be shown. */
export async function read<T>(call: Promise<Reply<T>>): Promise<T> {
  let reply: Reply<T>;
  try {
    reply = await call;
  } catch (cause) {
    if (cause instanceof SyntaxError) throw new ApiError(0, "The API sent a reply this page can't read.");
    throw new ApiError(0, "Can't reach the API. Check that the platform is running.");
  }
  const { data, error, response } = reply;
  if (!response.ok) {
    if (response.status === 401 && new URL(response.url).pathname.startsWith("/api/admin/")) {
      window.dispatchEvent(new Event(SIGNED_OUT));
    }
    throw new ApiError(response.status, explain(response.status, error));
  }
  return data as T;
}

export function messageOf(cause: unknown): string {
  return cause instanceof ApiError ? cause.message : "Something went wrong on this page.";
}

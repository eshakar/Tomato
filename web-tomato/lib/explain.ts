import type { Schemas } from "./api/client";
import { count, inr, ms, plural, words } from "./format";

export interface Attempt {
  provider: string;
  model: string;
  outcome: string;
  status: number | null;
  duration_ms: number | null;
  input_tokens: number | null;
  output_tokens: number | null;
  cost_inr: string | null;
  billing: string;
}

// openai stays so that traces from before the switch to Groq still read well.
export const PROVIDERS: Record<string, string> = { groq: "Groq", gemini: "Gemini", openai: "OpenAI" };

/** What an attempt's outcome means, written to follow the model's name. */
const HAPPENED: Record<string, string> = {
  ok: "answered",
  chaos: "was made to fail by a chaos test",
  rate_limited: "refused the call because of its rate limit",
  unavailable: "was unavailable",
  timeout: "took too long",
  connection: "could not be reached",
  invalid_response: "sent a reply that could not be read",
  invalid_output: "sent an answer that did not match the requested format",
  rejected: "rejected the request",
  credentials: "did not accept the provider key",
  model_not_found: "is not offered to this provider key",
  cancelled: "was stopped because the caller left",
};

export function happened(outcome: string): string {
  return HAPPENED[outcome] ?? `ended with "${words(outcome)}"`;
}

/** The reasons behind one request's route, time and cost, from what was recorded and nothing else. */
export function explainTrace(trace: Schemas["TraceDetail"]): string[] {
  const attempts = trace.attempts as unknown as Attempt[];
  const lines: string[] = [];
  if (trace.cache_result === "hit") {
    lines.push("A stored answer was used, so no provider was called and nothing was spent.");
  }
  const failed = attempts.filter((attempt) => attempt.outcome !== "ok");
  for (const attempt of failed) lines.push(`${attempt.model} ${happened(attempt.outcome)}.`);
  const answer = attempts.find((attempt) => attempt.outcome === "ok");
  if (trace.fallback && answer) lines.push(`So the next model on the route, ${answer.model}, answered.`);
  if (attempts.length === 0 && trace.cache_result !== "hit") {
    lines.push(
      trace.error_code
        ? `It was turned away before any model was called: ${words(trace.error_code)}.`
        : "No model was called.",
    );
  }

  const spent = Number(trace.ledger_inr);
  if (spent > 0) {
    const wasted = failed.reduce((sum, attempt) => sum + Number(attempt.cost_inr ?? 0), 0);
    lines.push(
      `It cost ${inr(spent)} for ${count(trace.input_tokens)} tokens in and ${plural(trace.output_tokens, "token")} out` +
        (wasted > 0 ? `. ${inr(wasted)} of that went to attempts that gave no answer.` : "."),
    );
  }
  const slowest = attempts.reduce<Attempt | null>(
    (most, attempt) => ((attempt.duration_ms ?? 0) > (most?.duration_ms ?? 0) ? attempt : most),
    null,
  );
  if (slowest?.duration_ms && trace.total_ms > 0) {
    const share = Math.min(100, Math.round((slowest.duration_ms / trace.total_ms) * 100));
    lines.push(`${slowest.model} took ${ms(slowest.duration_ms)}, ${share}% of the total time.`);
  }
  return lines;
}

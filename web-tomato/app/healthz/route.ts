// Liveness of the UI process only. Platform health is /api/health on the control API.
export const dynamic = "force-dynamic";

export function GET() {
  return Response.json({ service: "web", alive: true }, { headers: { "X-Tomato-Service": "web" } });
}

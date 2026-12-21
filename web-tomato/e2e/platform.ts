import AxeBuilder from "@axe-core/playwright";
import { type APIRequestContext, expect, type Page, test as base } from "@playwright/test";

function adminToken(): string {
  const token = process.env.TOMATO_ADMIN_TOKEN;
  if (!token) throw new Error("Set TOMATO_ADMIN_TOKEN, or run scripts/e2e.ps1");
  return token;
}

export interface Team {
  id: string;
  name: string;
  key: string;
}

/** Talks to the real API, to set up what a test needs. */
export class Platform {
  constructor(private readonly http: APIRequestContext) {}

  async admin<T>(method: "GET" | "POST" | "PATCH", path: string, data?: unknown): Promise<T> {
    const response = await this.http.fetch(`/api/admin${path}`, {
      method,
      data,
      headers: { Authorization: `Bearer ${adminToken()}` },
    });
    expect(response.ok(), `${method} ${path} gave ${response.status()}`).toBe(true);
    return (await response.json()) as T;
  }

  async team(config: Record<string, unknown> = {}): Promise<Team> {
    const name = `e2e ${crypto.randomUUID().slice(0, 8)}`;
    const team = await this.admin<{ id: string }>("POST", "/teams", { name, config });
    const { api_key: key } = await this.admin<{ api_key: string }>("POST", `/teams/${team.id}/keys`);
    return { id: team.id, name, key };
  }

  /** Sends one request and returns its status and ID. `chaos` makes that provider fail. */
  async ask(key: string, text: string, chaos?: string): Promise<{ status: number; id: string; code?: string }> {
    const response = await this.http.post("/v1/chat/completions", {
      headers: {
        Authorization: `Bearer ${key}`,
        ...(chaos ? { "X-Tomato-Chaos": `fail-provider=${chaos}` } : {}),
      },
      data: { model: "auto", messages: [{ role: "user", content: text }] },
    });
    const { error } = (await response.json()) as { error?: { code?: string } };
    return { status: response.status(), id: response.headers()["x-request-id"] ?? "", code: error?.code };
  }

  async stored(id: string): Promise<void> {
    await expect
      .poll(async () => {
        const headers = { Authorization: `Bearer ${adminToken()}` };
        return (await this.http.get(`/api/admin/traces/${id}`, { headers })).status();
      })
      .toBe(200);
  }
}

export const test = base.extend<{ platform: Platform; problems: string[] }>({
  platform: async ({ playwright, baseURL }, provide) => {
    const http = await playwright.request.newContext({ baseURL });
    await provide(new Platform(http));
    await http.dispose();
  },
  // Any page error fails the test. Hydration errors arrive here too.
  problems: [
    async ({ page }, provide) => {
      const problems: string[] = [];
      page.on("pageerror", (error) => problems.push(error.message));
      page.on("console", (message) => {
        // The browser logs every refused request by itself. Tests check those where they matter.
        if (message.type() === "error" && !message.text().startsWith("Failed to load resource")) {
          problems.push(message.text());
        }
      });
      await provide(problems);
      expect(problems).toEqual([]);
    },
    { auto: true },
  ],
});

export async function signIn(page: Page, path = "/", readOnly = false): Promise<void> {
  await page.goto(path);
  await page.getByLabel("Your name").fill("E2E test");
  await page.getByLabel("Admin token").fill(adminToken());
  if (readOnly) await page.getByLabel("Only look, change nothing").check();
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("navigation", { name: "Pages" })).toBeVisible();
}

/** WCAG A and AA, on the page as it is now. */
export async function expectAccessible(page: Page): Promise<void> {
  // Halfway through a fade, text has less contrast than it ends up with.
  await page.waitForFunction(() =>
    [...document.querySelectorAll("dialog > div")].every((panel) => getComputedStyle(panel).opacity === "1"),
  );
  const { violations } = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"])
    .analyze();
  expect(
    violations.map((found) => `${found.id}: ${found.nodes.map((node) => node.target.join(" ")).join(", ")}`),
  ).toEqual([]);
}

export async function expectNoOverflow(page: Page): Promise<void> {
  const extra = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(extra, "the page scrolls sideways").toBeLessThanOrEqual(0);
}

export { expect };

import { expect, expectAccessible, expectNoOverflow, signIn, test } from "./platform";

test("a team signs in with its key and sees only its own usage", async ({ page, context, platform }) => {
  const team = await platform.team({ monthly_budget_inr: "50" });
  const other = await platform.team();
  const sent = await platform.ask(team.key, "What are your opening hours?");
  expect(sent.status).toBe(200);
  await platform.stored(sent.id);
  await platform.stored((await platform.ask(other.key, "Someone else's question")).id);

  await page.goto("/client");
  await page.getByLabel("One of your team's API keys").fill(team.key);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByText(`${team.name}, signed in with`)).toBeVisible();
  await expect(page.getByRole("heading", { name: /left of ₹50\.00 this month/ })).toBeVisible();

  // The key is not kept: the browser holds only an HttpOnly session cookie on /api/client.
  expect(await page.evaluate(() => document.cookie)).not.toContain("tmt_");
  expect(await page.evaluate(() => JSON.stringify({ ...localStorage, ...sessionStorage }))).not.toContain("tmt_");
  const kept = (await context.cookies()).find((cookie) => cookie.name === "tomato_client");
  expect(kept?.httpOnly).toBe(true);
  expect(kept?.path).toBe("/api/client");

  const requests = page.getByRole("region", { name: "Recent requests" });
  await expect(requests.getByRole("row")).toHaveCount(2, { timeout: 15_000 });
  const requestCount = page.getByRole("term").filter({ hasText: /^Requests$/ }).locator("xpath=following-sibling::dd[1]");
  await expect(requestCount).toHaveText("1");
  await page.getByRole("button", { name: "24 hours" }).click();
  await expect(page.getByRole("button", { name: "24 hours" })).toHaveAttribute("aria-pressed", "true");
  await expect(requests.getByRole("row")).toHaveCount(2);
  await expectAccessible(page);
  await page.screenshot({ path: "test-results/pages/client.png", fullPage: true });

  await page.setViewportSize({ width: 375, height: 812 });
  await expectNoOverflow(page);
  await page.setViewportSize({ width: 1280, height: 800 });

  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByRole("heading", { name: "See your team's usage" })).toBeVisible();
  await page.reload();
  await expect(page.getByLabel("One of your team's API keys")).toBeVisible();
});

test("the client dashboard refuses a key that is not valid", async ({ page }) => {
  await page.goto("/client");
  await page.getByLabel("One of your team's API keys").fill("tmt_not-a-real-key");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("alert").filter({ hasText: "not valid" })).toBeVisible();
  await expect(page.getByLabel("One of your team's API keys")).toHaveValue("");
});

test("the Teams page links to the client page, where a new key signs in", async ({ page, context, platform }) => {
  const team = await platform.team();
  await signIn(page, `/teams?team=${team.id}`);
  await page.getByRole("button", { name: "Create a key" }).click();
  const box = page.getByRole("dialog", { name: "Copy this key now" });
  const key = (await box.getByTestId("new-key").textContent()) ?? "";
  await expect(box.getByRole("link", { name: "client page" })).toHaveAttribute("href", "/client");
  await box.getByRole("button", { name: "I have saved it" }).click();

  const opening = context.waitForEvent("page");
  await page.getByRole("link", { name: "Open the client page" }).click();
  const client = await opening;
  await client.waitForLoadState();
  await expect(client).toHaveURL(/\/client$/);
  await client.getByLabel("One of your team's API keys").fill(key);
  await client.getByRole("button", { name: "Sign in" }).click();
  await expect(client.getByText(`${team.name}, signed in with`)).toBeVisible();
});

test("a client makes a key, lowers its budget and cannot raise it past the administrator's", async ({
  page,
  platform,
}) => {
  const team = await platform.team({ monthly_budget_inr: "50" });
  await page.goto("/client");
  await page.getByLabel("One of your team's API keys").fill(team.key);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByText(`${team.name}, signed in with`)).toBeVisible();

  await page.getByRole("button", { name: "Create a key" }).click();
  const box = page.getByRole("group", { name: "Copy this key now" });
  const key = (await box.getByTestId("new-key").textContent()) ?? "";
  expect(key).toMatch(/^tmt_/);
  expect((await platform.ask(key, "Hello from a key the client made")).status).toBe(200);
  await expectAccessible(page);
  await box.getByRole("button", { name: "I have saved it" }).click();
  await expect(page.getByRole("button", { name: `Revoke ${key.slice(0, 12)}` })).toBeVisible();

  const form = page.getByRole("form", { name: "Team settings" });
  const budget = form.getByLabel("Monthly budget in rupees");
  await expect(budget).toHaveValue("50");
  await budget.fill("20");
  await form.getByRole("button", { name: "Save settings" }).click();
  await expect(page.getByRole("heading", { name: /left of ₹20\.00 this month/ })).toBeVisible();

  await form.getByLabel("Monthly budget in rupees").fill("60");
  await form.getByRole("button", { name: "Save settings" }).click();
  await expect(form.getByRole("alert")).toContainText("The monthly budget can be at most 50 rupees");
  await expect(page.getByRole("heading", { name: /left of ₹20\.00 this month/ })).toBeVisible();
  await expectAccessible(page);
  await page.screenshot({ path: "test-results/pages/client-settings.png", fullPage: true });

  await page.getByRole("button", { name: `Revoke ${key.slice(0, 12)}` }).click();
  await page.getByRole("button", { name: "Revoke key" }).click();
  await expect(page.getByText(`${key.slice(0, 12)}… no longer works.`)).toBeVisible();
  await expect.poll(async () => (await platform.ask(key, "Hello again")).status).toBe(401);
});

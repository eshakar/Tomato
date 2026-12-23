import { expect, expectAccessible, expectNoOverflow, test } from "./platform";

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

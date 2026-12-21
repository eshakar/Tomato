import { expect, expectAccessible, signIn, test } from "./platform";

test("a new key is shown once, works, and stops when revoked", async ({ page, platform }) => {
  const team = await platform.team();
  await signIn(page, `/teams?team=${team.id}`);
  await page.getByRole("button", { name: "Create a key" }).click();

  const box = page.getByRole("dialog", { name: "Copy this key now" });
  const key = (await box.getByTestId("new-key").textContent()) ?? "";
  expect(key).toMatch(/^tmt_/);
  await expectAccessible(page);
  expect((await platform.ask(key, "Hello from the new key")).status).toBe(200);

  await box.getByRole("button", { name: "I have saved it" }).click();
  await expect(box).toBeHidden();
  expect(await page.content()).not.toContain(key);
  await page.reload();
  await expect(page.getByText(`${key.slice(0, 12)}…`)).toBeVisible();
  expect(await page.content()).not.toContain(key);

  await page.getByRole("button", { name: `Replace ${key.slice(0, 12)}` }).click();
  await page.getByRole("button", { name: "Replace key" }).click();
  const second = (await page.getByTestId("new-key").textContent()) ?? "";
  expect(second).not.toBe(key);
  await page.getByRole("button", { name: "I have saved it" }).click();
  await expect(page.getByText(/Works until/)).toBeVisible();

  await page.getByRole("button", { name: `Revoke ${second.slice(0, 12)}` }).click();
  await page.getByRole("button", { name: "Revoke key" }).click();
  await expect(page.getByText(`${second.slice(0, 12)}… no longer works.`)).toBeVisible();
  await expect.poll(async () => (await platform.ask(second, "Hello again")).status).toBe(401);
});

test("a budget edit is saved, takes effect and is in the audit trail", async ({ page, platform }) => {
  const team = await platform.team({ monthly_budget_inr: 500 });
  await signIn(page, `/teams?team=${team.id}`);
  const form = page.getByRole("form", { name: "Team settings" });
  const budget = form.getByLabel("Monthly budget in rupees");
  await expect(budget).toHaveValue("500");
  await budget.fill("0");
  await form.getByLabel("Blocked topics").fill("cricket betting");
  await form.getByLabel("Which model gets a request first?").selectOption("fastest");
  await form.getByRole("button", { name: "Save settings" }).click();

  await expect(page.getByText("₹0 left of ₹0", { exact: false })).toBeVisible();
  await expect(page.getByText("E2E test (console)").first()).toBeVisible();
  await expect.poll(async () => (await platform.ask(team.key, "What is a tomato?")).code).toBe("budget_exceeded");

  await page.reload();
  await expect(budget).toHaveValue("0");
  await expect(form.getByLabel("Blocked topics")).toHaveValue("cricket betting");
  await expect(form.getByLabel("Which model gets a request first?")).toHaveValue("fastest");
});

test("a change made somewhere else in the meantime is not overwritten", async ({ page, platform }) => {
  const team = await platform.team();
  await signIn(page, `/teams?team=${team.id}`);
  const form = page.getByRole("form", { name: "Team settings" });
  await form.getByLabel("Requests a minute").fill("7");
  await platform.admin("PATCH", `/teams/${team.id}`, { config: { rpm: 99 } });
  await form.getByRole("button", { name: "Save settings" }).click();
  await expect(form.getByRole("alert")).toBeVisible();
  const { config } = await platform.admin<{ config: { rpm: number } }>("GET", `/teams/${team.id}`);
  expect(config.rpm).toBe(99);
});

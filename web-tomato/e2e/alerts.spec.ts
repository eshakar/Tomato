import { expect, expectAccessible, expectNoOverflow, signIn, test } from "./platform";

// Nothing listens on port 9. Delivery itself is checked by the Python tests and
// scripts\alerts-demo.ps1: in CI the trace worker runs in a container and cannot reach this machine.
const HOOK = "http://127.0.0.1:9/tomato-alerts";

test("a team sets an alert, sends a test, and an administrator switches it off", async ({ page, platform }) => {
  const team = await platform.team({ monthly_budget_inr: "50" });
  await page.goto("/client");
  await page.getByLabel("One of your team's API keys").fill(team.key);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByText(`${team.name}, signed in with`)).toBeVisible();

  const form = page.getByRole("form", { name: "Spend alerts" });
  await expect(form.getByLabel("First alert at, in percent")).toHaveValue("80");
  await expect(form.getByLabel("Second alert at, in percent")).toHaveValue("100");
  await form.getByLabel("First alert at, in percent").fill("50");
  await form.getByLabel("Second alert at, in percent").fill("90");
  await form.getByLabel("Webhook address").fill(HOOK);
  await form.getByRole("button", { name: "Save alerts" }).click();

  const box = page.getByRole("group", { name: "Copy this secret now" });
  const secret = (await box.getByTestId("new-secret").textContent()) ?? "";
  expect(secret).toMatch(/^whsec_/);
  await box.getByRole("button", { name: "I have saved it" }).click();
  await expect(box).toBeHidden();
  await expect(page.getByText(secret)).toHaveCount(0);

  await form.getByRole("button", { name: "Send a test alert" }).click();
  const recent = page.getByRole("list", { name: "Recent alerts" });
  await expect(recent.getByRole("listitem").filter({ hasText: "Test" })).toHaveCount(1);
  await expectAccessible(page);
  await page.screenshot({ path: "test-results/pages/client-alerts.png", fullPage: true });
  await page.setViewportSize({ width: 375, height: 812 });
  await expectNoOverflow(page);
  await page.setViewportSize({ width: 1280, height: 800 });

  await signIn(page, `/?team=${team.id}`);
  const budgets = page.getByRole("region", { name: "Budget left this month" });
  await expect(budgets.getByText("Alerts at 50% and 90%")).toBeVisible();
  await budgets.getByRole("button", { name: `Switch alerts off for ${team.name}` }).click();
  await expect(budgets.getByText("Alerts off")).toBeVisible();
  await expectAccessible(page);

  await page.goto("/client");
  await expect(page.getByText("Your administrator has switched alerts off")).toBeVisible();
  await expect(form.getByRole("button", { name: "Send a test alert" })).toBeDisabled();
});

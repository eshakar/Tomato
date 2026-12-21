import { expect, expectAccessible, expectNoOverflow, signIn, test } from "./platform";

test("a fallback can be explained from the live table, with the keyboard", async ({ page, platform }) => {
  const team = await platform.team({ route_strategy: "cheapest" });
  // Whichever provider is the cheapest, one of these two requests has to be rerouted.
  for (const provider of ["openai", "gemini"]) {
    expect((await platform.ask(team.key, `Why do leaves turn yellow? ${provider}`, provider)).status).toBe(200);
  }
  await signIn(page, `/?team=${team.id}`);
  const table = page.getByRole("region", { name: "Latest requests" });
  const row = table.getByRole("row").filter({ hasText: "Answered by fallback" }).first();
  await expect(row).toBeVisible();

  const open = row.getByRole("button");
  await open.focus();
  await page.keyboard.press("Enter");
  const drawer = page.getByRole("dialog");
  await expect(drawer.getByRole("heading", { name: "Why did this request cost what it did?" })).toBeVisible();
  await expect(drawer.getByText("was made to fail by a chaos test.").first()).toBeVisible();
  await expect(drawer.getByText(/So the next model on the route, .+, answered\./)).toBeVisible();
  const steps = drawer.getByRole("listitem").filter({ hasText: /^(OpenAI|Gemini), / });
  await expect(steps).toHaveCount(2);
  await expect(steps.first()).toContainText("chaos test");
  await expect(steps.last()).toContainText("It answered");
  await expect(drawer.getByRole("region", { name: "Ledger entries" })).toBeVisible();
  await drawer.getByRole("button", { name: "Replay the route" }).click();
  await page.waitForTimeout(3_000);
  await page.screenshot({ path: "test-results/pages/drawer-1440.png" });
  await page.setViewportSize({ width: 390, height: 844 });
  await expectNoOverflow(page);
  await page.screenshot({ path: "test-results/pages/drawer-390.png" });
  await expectAccessible(page);

  // The focus can't leave the drawer, and goes back to the row afterwards.
  for (let press = 0; press < 12; press++) {
    await page.keyboard.press("Tab");
    expect(await page.evaluate(() => document.activeElement === document.body || Boolean(document.activeElement?.closest("dialog")))).toBe(true);
  }
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();
  await expect(open).toBeFocused();
});

test("filters find a request and pages go back in time", async ({ page, platform }) => {
  const team = await platform.team({ blocked_topics: ["cricket betting"] });
  await platform.ask(team.key, "Give me cricket betting tips");
  const { id } = await platform.ask(team.key, "How often should I water tomatoes?");
  await platform.stored(id);
  await signIn(page, `/traces?team=${team.id}`);
  const rows = page.getByRole("region", { name: "Requests" }).locator("tbody tr");
  await expect(rows).toHaveCount(2);
  await page.getByLabel("Result").selectOption("refused");
  await expect(rows).toHaveCount(1);
  await page.getByLabel("Result").selectOption("cancelled");
  await expect(page.getByText("No request in this period matches these filters.")).toBeVisible();
  await page.getByRole("button", { name: "Clear filters" }).click();
  await expect(rows).toHaveCount(2);
});

test("a trace that does not exist says so", async ({ page }) => {
  await signIn(page, `/traces?trace=req_${"0".repeat(32)}`);
  await expect(page.getByRole("dialog").getByRole("alert")).toBeVisible();
});

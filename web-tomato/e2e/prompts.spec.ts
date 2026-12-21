import { expect, expectAccessible, signIn, test } from "./platform";

test("a prompt is written, previewed, promoted and rolled back", async ({ page, platform }) => {
  const team = await platform.team();
  await signIn(page, `/prompts?team=${team.id}`);
  await page.getByRole("button", { name: "Write a new prompt" }).click();
  await page.getByLabel("Name").fill("plant-help");
  await page.getByRole("button", { name: "Add prompt" }).click();

  await expect(page.getByRole("dialog")).toHaveCount(0);
  const text = page.getByLabel("Text of message 1");
  await text.fill("Answer about {{plant}} in {{words}} words.");
  const words = page.getByRole("group", { name: "words" });
  await words.getByLabel("Kind").selectOption("integer");
  await words.getByLabel("Used when left out").fill("40");
  await page.getByRole("group", { name: "plant" }).getByLabel("Try with").fill("basil");
  await page.getByRole("button", { name: "Show what the model gets" }).click();
  await expect(page.getByTestId("preview")).toContainText("Answer about basil in 40 words.");
  await page.getByRole("button", { name: "Save as a new version" }).click();
  await expect(page.getByRole("button", { name: "Promote version 1" })).toBeVisible();

  await page.getByRole("button", { name: "Promote version 1" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Promote version 1" }).click();
  await expect(page.getByText("Version 1 is live.")).toBeVisible();

  await expect(page.getByRole("dialog")).toHaveCount(0);
  await text.fill("Answer kindly about {{plant}} in {{words}} words.");
  await page.getByRole("button", { name: "Save as a new version" }).click();
  await page.getByRole("button", { name: "Promote version 2" }).click();
  const box = page.getByRole("dialog", { name: "Promote version 2?" });
  await expect(box.getByRole("status").filter({ hasText: "is live" })).toHaveCount(0);
  await expect(box.getByText("+Answer kindly about", { exact: false })).toBeVisible();
  await expect(box.getByText("-Answer about", { exact: false })).toBeVisible();
  await expectAccessible(page);
  await page.screenshot({ path: "test-results/pages/promote.png" });
  await box.getByRole("button", { name: "Promote version 2" }).click();
  await expect(page.getByText("Version 2 is live.")).toBeVisible();

  await page.getByRole("button", { name: "Roll back" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Roll back" }).click();
  await expect(page.getByText("Version 1 rolled back")).toBeVisible();
  const prompt = await platform.admin<{ active_version: number }>("GET", `/teams/${team.id}/prompts/plant-help`);
  expect(prompt.active_version).toBe(1);
});

test("an eval compares two versions on two models", async ({ page, platform }) => {
  const team = await platform.team();
  await signIn(page, `/prompts?team=${team.id}`);
  await page.getByRole("button", { name: "Add the refund example" }).click();
  await expect(page.getByRole("button", { name: "Promote version 2" })).toBeVisible();

  await page.getByRole("link", { name: "Evals" }).click();
  const form = page.getByRole("form", { name: "Start a run" });
  await expect(form.getByRole("checkbox", { name: "Version 1" })).toBeChecked();
  await form.getByRole("button", { name: "Work out the cost" }).click();
  await expect(form.getByText(/calls, at most ₹/)).toBeVisible();
  await form.getByRole("button", { name: "Start the run" }).click();
  await expect(page.getByTestId("cell")).toHaveCount(4);
  await expect(page.getByRole("link", { name: "Download as CSV" })).toBeVisible({ timeout: 30_000 });
  await expect(page.getByText("Test fixtures gave these answers.", { exact: false })).toBeVisible();
  for (const cell of await page.getByTestId("cell").all()) await expect(cell).toContainText("%");
  await page.screenshot({ path: "test-results/pages/evals-done.png", fullPage: true });
  await expectAccessible(page);
});

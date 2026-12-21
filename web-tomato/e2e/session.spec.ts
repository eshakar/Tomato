import { expect, expectAccessible, signIn, test } from "./platform";

test("a wrong token is refused, and signing out ends the session", async ({ page, context }) => {
  await page.goto("/");
  await page.getByLabel("Your name").fill("Asha");
  await page.getByLabel("Admin token").fill("not-the-token");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("alert").filter({ hasText: "not the admin token" })).toBeVisible();
  await expectAccessible(page);

  await signIn(page);
  // The session is a cookie that page scripts can't read, and nothing else is kept.
  const [cookie] = (await context.cookies()).filter((item) => item.name === "tomato_session");
  expect(cookie?.httpOnly).toBe(true);
  expect(await page.evaluate(() => [localStorage.length, sessionStorage.length, document.cookie])).toEqual([0, 0, ""]);

  await page.reload();
  await expect(page.getByRole("heading", { level: 1 })).toContainText("Are answers fast");
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByText("You are signed out.")).toBeVisible();
  await page.reload();
  await expect(page.getByLabel("Admin token")).toBeVisible();
});

test("a session that ends on the server asks for a new sign-in", async ({ page, context }) => {
  await signIn(page);
  await context.clearCookies();
  // The next poll of the page finds out.
  await expect(page.getByText("Your session has ended.")).toBeVisible();
});

test("a read-only session can look but not change", async ({ page, platform }) => {
  const team = await platform.team();
  await signIn(page, `/teams?team=${team.id}`, true);
  await expect(page.getByText("Read-only", { exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: team.name })).toBeVisible();
  for (const name of ["Create a key", "Save settings", "Turn off", "Add a team"]) {
    await expect(page.getByRole("button", { name })).toBeDisabled();
  }
});

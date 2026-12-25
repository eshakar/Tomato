import { expect, expectAccessible, expectNoOverflow, type Platform, signIn, test, type Team } from "./platform";

const PAGES = ["", "traces", "teams", "providers", "prompts", "evals", "refunds", "status"];
const WIDTHS = [390, 768, 1440];

async function busyTeam(platform: Platform): Promise<Team> {
  const team = await platform.team({ monthly_budget_inr: 50 });
  for (const chaos of [undefined, "groq", "gemini", undefined]) {
    await platform.ask(team.key, `How do I prune a tomato plant? ${crypto.randomUUID()}`, chaos);
  }
  await platform.admin("POST", `/teams/${team.id}/examples/refunds`);
  return team;
}

for (const width of WIDTHS) {
  test(`every page fits and is accessible at ${width} pixels`, async ({ page, platform }) => {
    test.setTimeout(90_000);
    const team = await busyTeam(platform);
    await page.setViewportSize({ width, height: width === 1440 ? 900 : 844 });
    await signIn(page);
    for (const name of PAGES) {
      await page.goto(`/${name}?team=${team.id}`);
      await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
      await expect(page.getByRole("status", { name: /^Loading/ })).toHaveCount(0);
      if (name === "") await expect(page.getByRole("region", { name: "Latest requests" })).toBeVisible();
      await page.waitForLoadState("networkidle");
      // The result folder is ignored by Git. These pictures are for a person to look at.
      await page.screenshot({ path: `test-results/pages/${name || "overview"}-${width}.png`, fullPage: true });
      await test.step(`${name || "overview"} at ${width}`, async () => {
        await expectNoOverflow(page);
        await expectAccessible(page);
      });
    }
  });
}

test("the overview keeps its first answers above the fold", async ({ page, platform }) => {
  await busyTeam(platform);
  await signIn(page);
  for (const name of ["Response time, last 24 hours", "Provider health", "Budget left this month"]) {
    const box = await page.getByRole("heading", { name }).boundingBox();
    expect(box && box.y + box.height, name).toBeLessThan(700);
  }
});

test("the chart can be read with the keyboard and as a table", async ({ page, platform }) => {
  const team = await busyTeam(platform);
  await signIn(page, `/?team=${team.id}`);
  const chart = page.getByRole("group", { name: /Response time chart/ });
  await chart.focus();
  await page.keyboard.press("End");
  await expect(chart.getByText(/p50 .+, p95 .+, \d+ requests/)).toBeAttached();
  await page.getByText("Show as a table").click();
  await expect(page.getByRole("region", { name: "Response times" }).getByRole("row")).not.toHaveCount(1);
});

test("the overview's vine never touches the headline or widens the page", async ({ page }) => {
  await signIn(page, "/");
  const vine = page.locator('[data-kind="row"]');
  for (const width of [390, 1000, 1101, 1200, 1440]) {
    await page.setViewportSize({ width, height: 800 });
    await expect(vine).toBeVisible();
    const [text, picture] = [await page.locator("main header").first().boundingBox(), await vine.boundingBox()];
    if (!text || !picture) throw new Error("the headline or the vine is not on the page");
    const apart = picture.x >= text.x + text.width || picture.y >= text.y + text.height;
    expect(apart, `at ${width} pixels`).toBe(true);
  }

  // Until the vine has measured a window that just shrank, its labels are where the wide one had them.
  await vine.locator("span").first().evaluate((label) => (label.style.left = "3000px"));
  await expectNoOverflow(page);
});

test("the overview shows its figures while the 3D code is still on its way", async ({ page, platform }) => {
  const team = await busyTeam(platform);
  await signIn(page, "/refunds");
  let release = () => {};
  const released = new Promise<void>((resolve) => (release = resolve));
  let held = 0;
  await page.route("**/*.js", async (route) => {
    const response = await route.fetch();
    if ((await response.text()).includes("WebGLRenderer")) {
      held += 1;
      await released;
    }
    await route.fulfill({ response });
  });
  await page.goto(`/?team=${team.id}`);
  await expect(page.getByRole("group", { name: /Response time chart/ })).toBeVisible();
  await expect(page.getByRole("region", { name: "Latest requests" })).toBeVisible();
  await expect.poll(() => held).toBeGreaterThan(0);
  await expect(page.locator("canvas")).toHaveCount(0);
  release();
  await expect(page.locator("canvas")).toBeVisible();
});

test("the 3D view is fetched only when asked for", async ({ page, platform }) => {
  const team = await busyTeam(platform);
  // The door and the overview draw tomatoes of their own, so only what comes after them counts.
  await signIn(page, "/refunds");
  const scripts: string[] = [];
  const reads: Promise<void>[] = [];
  page.on("response", (response) => {
    if (!response.url().endsWith(".js")) return;
    reads.push(response.text().then((text) => void (text.includes("WebGLRenderer") && scripts.push(response.url())), () => {}));
  });
  await page.goto(`/providers?team=${team.id}`);
  await expect(page.getByRole("region", { name: "Models of Groq" })).toBeVisible();
  await page.waitForLoadState("load");
  await Promise.all(reads);
  expect(scripts).toEqual([]);

  await page.getByRole("button", { name: "Show 3D view" }).click();
  await expect(page.locator("canvas")).toBeVisible();
  await expectAccessible(page);
  await page.waitForTimeout(800);
  await page.screenshot({ path: "test-results/pages/providers-3d.png" });
  await Promise.all(reads);
  expect(scripts.length).toBeGreaterThan(0);
  await page.getByRole("button", { name: "Hide 3D view" }).click();
  await expect(page.locator("canvas")).toHaveCount(0);
});

test("a failing API shows an error, then stale figures, then recovers", async ({ page, platform }) => {
  const team = await busyTeam(platform);
  await signIn(page, "/refunds");
  await page.route("**/api/admin/metrics/series*", (route) => route.fulfill({ status: 503, json: { detail: "The database is away" } }));
  await page.goto(`/?team=${team.id}`);
  const alert = page.getByRole("alert").filter({ hasText: "The database is away" });
  await expect(alert).toBeVisible();
  await page.unroute("**/api/admin/metrics/series*");
  await alert.getByRole("button", { name: "Try again" }).click();
  await expect(page.getByRole("group", { name: /Response time chart/ })).toBeVisible();
  await expect(alert).toBeHidden();

  await page.route("**/api/admin/traces?*", (route) => route.abort());
  await expect(page.getByText(/Can't reach the API.*The figures below are from \d\d:/)).toBeVisible();
  await expect(page.getByRole("region", { name: "Latest requests" })).toBeVisible();
});

test("a team without requests is told what to do", async ({ page, platform }) => {
  const team = await platform.team();
  await signIn(page, `/?team=${team.id}`);
  await expect(page.getByRole("link", { name: "Get a team key" })).toBeVisible();
  await expect(page.getByText("Nothing was spent in this period.")).toBeVisible();
});

test.describe("with reduced motion", () => {
  test.use({ contextOptions: { reducedMotion: "reduce" } });

  test("nothing moves by itself, and everything still works", async ({ page, platform }) => {
    const team = await busyTeam(platform);
    await signIn(page, `/?team=${team.id}`);
    await page.getByRole("region", { name: "Latest requests" }).getByRole("button").first().click();
    const drawer = page.getByRole("dialog");
    await drawer.getByRole("button", { name: "Replay the route" }).click();
    expect(await drawer.locator("[data-bar]").first().evaluate((bar) => getComputedStyle(bar).transform)).toBe("none");
    await drawer.getByRole("button", { name: "Close" }).click();
    await expect(drawer).toBeHidden();
  });
});

import { expect, expectAccessible, signIn, test } from "./platform";

test("a refund is paid once, after the customer confirms, and links to its requests", async ({ page }) => {
  await signIn(page, "/refunds");
  await page.getByRole("button", { name: "Start as a demo customer" }).click();
  const order = page.getByRole("listitem").filter({ hasText: "Meets every rule" });
  await order.getByRole("button").click();

  const offer = page.getByRole("group", { name: "Confirm the refund" });
  await expect(offer).toBeVisible();
  await expect(page.getByTestId("refund")).toHaveCount(0);
  await expectAccessible(page);
  await page.screenshot({ path: "test-results/pages/refund-offer.png", fullPage: true });
  await offer.getByRole("button", { name: /Confirm refund of ₹/ }).click();
  const result = page.getByTestId("refund");
  await expect(result).toContainText("no money moved");
  const id = /: (\S+)\. This is a test refund/.exec((await result.textContent()) ?? "")?.[1];
  expect(id).toBeTruthy();
  await expect(offer).toBeHidden();

  await page.getByRole("button", { name: "Send the same confirmation again" }).click();
  await expect(result).toContainText("Already refunded. It is still one refund");
  await expect(result).toContainText(id ?? "");

  await page.getByRole("button", { name: "Open this request, step 1" }).click();
  const drawer = page.getByRole("dialog");
  await expect(drawer.getByText("Agent run", { exact: true })).toBeVisible({ timeout: 20_000 });
  // Opening a request must not lose the conversation behind it.
  await page.keyboard.press("Escape");
  await expect(result).toBeVisible();
});

test("a final sale gets no offer", async ({ page }) => {
  await signIn(page, "/refunds");
  await page.getByRole("button", { name: "Start as a demo customer" }).click();
  await page.getByRole("listitem").filter({ hasText: "Was a final sale" }).getByRole("button").click();
  await expect(page.getByRole("list", { name: "Messages" }).getByRole("listitem")).toHaveCount(2);
  await expect(page.getByText("Looking into it")).toHaveCount(0);
  await expect(page.getByRole("group", { name: "Confirm the refund" })).toHaveCount(0);
});

test("the customer page opens signed in from the console, and a refund needs the customer's click", async ({
  page,
  context,
}) => {
  await signIn(page, "/refunds");
  await page.getByRole("button", { name: "Start as a demo customer" }).click();
  const opening = context.waitForEvent("page");
  await page.getByRole("link", { name: "Open the customer page" }).click();
  const shop = await opening;
  await shop.waitForLoadState();
  await expect(shop).toHaveURL(/\/shop$/);
  await expect(shop.getByText("Signed in as Asha Example")).toBeVisible();
  // The customer sees their orders and the chat, but none of the console's traces or spending.
  await expect(shop.getByRole("heading", { name: "Your orders" })).toBeVisible();
  await expect(shop.getByText("Open this request")).toHaveCount(0);
  await expect(shop.getByText(/step by step/i)).toHaveCount(0);
  // The token is in an HttpOnly cookie, so no script on the page can read it.
  expect(await shop.evaluate(() => document.cookie)).not.toContain("cus_");
  const kept = (await context.cookies()).find((cookie) => cookie.name === "tomato_customer");
  expect(kept?.httpOnly).toBe(true);
  expect(kept?.path).toBe("/api/refunds");
  await expectAccessible(shop);

  await shop.getByRole("button", { name: "Get help with Steel kettle" }).click();
  const box = shop.getByRole("textbox", { name: "Your message" });
  await expect(box).toBeFocused();
  await box.pressSequentially("It arrived damaged.");
  await shop.getByRole("button", { name: "Send" }).click();
  const offer = shop.getByRole("group", { name: /Refund ₹.* for Steel kettle/ });
  await expect(offer).toBeVisible();
  await expect(shop.getByTestId("refund")).toHaveCount(0);
  await expectAccessible(shop);
  await shop.screenshot({ path: "test-results/pages/shop-offer.png", fullPage: true });
  await offer.getByRole("button", { name: /Confirm refund of ₹/ }).click();
  await expect(shop.getByTestId("refund")).toContainText("Refund confirmed");
  await expect(shop.getByTestId("refund")).toContainText("no money moved");
  const kettle = shop.getByRole("listitem").filter({ hasText: "Steel kettle" });
  await expect(kettle.getByText("Refunded")).toBeVisible();
  await expect(kettle.getByRole("button")).toHaveCount(0);
  await shop.screenshot({ path: "test-results/pages/shop-refunded.png", fullPage: true });

  await shop.getByRole("button", { name: "Sign out" }).click();
  await expect(shop.getByRole("heading", { name: "Help with an order" })).toBeVisible();
  await shop.reload();
  await expect(shop.getByLabel("Sign-in code")).toBeVisible();
});

test("the customer page refuses a wrong sign-in code", async ({ page }) => {
  await page.goto("/shop");
  await expect(page.getByLabel("Sign-in code")).toBeVisible();
  await expectAccessible(page);
  await page.screenshot({ path: "test-results/pages/shop-sign-in.png", fullPage: true });
  await page.getByLabel("Sign-in code").fill("cus_not-a-real-code");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("alert").filter({ hasText: "not valid" })).toBeVisible();
  await expect(page.getByLabel("Sign-in code")).toHaveValue("");
});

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

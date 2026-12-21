import { test, expect } from "@playwright/test";
import orders from "./fixtures/orders.json";

test("order detail shows fulfillment ETA", async ({ page }) => {
  await page.goto(`/orders/${orders[0].id}`);
  await expect(page.getByText("Ready by")).toBeVisible();
});

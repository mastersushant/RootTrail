import { expect, test } from "@playwright/test";

test("the SPA shell loads", async ({ page }) => {
  await page.goto("/");
  await expect(page).toHaveTitle("RootTrail");
  await expect(page.getByRole("heading", { name: "RootTrail" })).toBeVisible();
});

import { expect, test } from "@playwright/test";
import { signIn, watchForErrors } from "./helpers";

test("Path View draws the hops from an agent to the server", async ({ page }) => {
  const errors = watchForErrors(page);
  await signIn(page, "admin");
  await page.goto("/path");
  const main = page.locator("main.main");
  await expect(main.getByRole("heading", { name: "Path View" })).toBeVisible();
  await expect(main.getByText("Network path")).toBeVisible();
  await expect(main.getByText("End to end")).toBeVisible();
  // Picking a hop shows its details.
  await expect(main.getByText("Reverse DNS")).toBeVisible();
  expect(errors).toEqual([]);
});

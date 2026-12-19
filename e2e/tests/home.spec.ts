import { expect, test } from "@playwright/test";
import { signIn, watchForErrors } from "./helpers";

test("Home shows a card for every remote agent and the recent issues", async ({ page }) => {
  const errors = watchForErrors(page);
  await signIn(page, "admin");
  const main = page.locator("main.main");

  // The demo seed has two agents, and the office one has gone quiet.
  await expect(main.getByText("Pi Living Room")).toBeVisible();
  await expect(main.getByText("Pi Office")).toBeVisible();
  await expect(main.getByText(/of 2 agents reporting/)).toBeVisible();

  // An offline agent must not show stale readings as if they were current.
  await expect(main.locator(".chip-detail", { hasText: "No data since" }).first()).toBeVisible();

  // The seeded issues; the server's own detector may have resolved them since.
  await expect(main.getByText("See all issues")).toBeVisible();
  await expect(main.getByText("Wi-Fi association flapping")).toBeVisible();
  expect(errors).toEqual([]);
});

test("Home links open their pages", async ({ page }) => {
  const errors = watchForErrors(page);
  await signIn(page, "admin");
  await page.locator("main.main").getByText("See all issues").click();
  await expect(page).toHaveURL(/\/issues$/);
  const main = page.locator("main.main");
  await expect(main.getByRole("heading", { name: "Issues" })).toBeVisible();
  await main.getByRole("button", { name: "all" }).click();
  await expect(main).toContainText("Wi-Fi association flapping");
  expect(errors).toEqual([]);
});

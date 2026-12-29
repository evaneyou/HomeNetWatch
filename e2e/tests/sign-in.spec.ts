import { expect, test } from "@playwright/test";
import { signIn, USERS, watchForErrors } from "./helpers";

test("a wrong password is refused and keeps the sign-in form", async ({ page }) => {
  await page.goto("/");
  await page.locator("#username").fill(USERS.admin.username);
  await page.locator("#password").fill("not-the-password");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(page.getByText(/invalid credentials/i)).toBeVisible();
  await expect(page.locator("#password")).toBeVisible();
});

test("the admin signs in, lands on Home, and can log out", async ({ page }) => {
  const errors = watchForErrors(page);
  await signIn(page, "admin");
  await expect(page.getByRole("heading", { level: 1 })).toContainText("Your home network");
  await page.getByRole("button", { name: "Show more" }).click();
  await expect(page.getByRole("menuitem", { name: "Settings" })).toBeVisible();

  // The session survives a reload.
  await page.reload();
  await expect(page.getByRole("heading", { level: 1 })).toContainText("Your home network");

  await page.getByRole("button", { name: "Show more" }).click();
  await page.getByRole("menuitem", { name: "Log out" }).click();
  await expect(page.locator("#username")).toBeVisible();
  expect(errors).toEqual([]);
});

test("a viewer cannot open Settings", async ({ page }) => {
  await signIn(page, "viewer");
  await page.getByRole("button", { name: "Show more" }).click();
  await expect(page.getByRole("menuitem", { name: "About" })).toBeVisible();
  await expect(page.getByRole("menuitem", { name: "Settings" })).toHaveCount(0);
  await page.goto("/settings/telegram");
  await expect(page).toHaveURL(/\/$/);
});

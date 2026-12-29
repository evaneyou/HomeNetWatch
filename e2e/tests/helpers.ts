import { expect, type Page } from "@playwright/test";

// Demo seed accounts (server/app/seed.py with the .env.example defaults). Dev and CI only.
export const USERS = {
  admin: { username: "admin", password: "admin-change-me" },
  viewer: { username: "viewer", password: "viewer-change-me" },
  guest: { username: "guest", password: "guest" },
} as const;

export async function signIn(page: Page, who: keyof typeof USERS): Promise<void> {
  await page.goto("/");
  await page.locator("#username").fill(USERS[who].username);
  await page.locator("#password").fill(USERS[who].password);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(page.locator("main.main")).toBeVisible();
}

// Collects uncaught page errors and failed script loads, so a test can assert the page
// rendered cleanly. A 401 before sign-in is expected and is not counted.
export function watchForErrors(page: Page): string[] {
  const errors: string[] = [];
  page.on("pageerror", (err) => errors.push(`page error: ${err.message}`));
  page.on("response", (res) => {
    const url = res.url();
    if (res.status() >= 500) errors.push(`${res.status()} from ${url}`);
    if (url.includes("/assets/") && res.status() >= 400) errors.push(`${res.status()} loading ${url}`);
  });
  return errors;
}

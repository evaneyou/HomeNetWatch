import { expect, test } from "@playwright/test";
import { signIn, watchForErrors } from "./helpers";

// Every page loads its own code on demand. This opens each one and checks it rendered
// without an error, as a safety net for moving code between files.
const PAGES = [
  "/kpi",
  "/speed-test",
  "/network-test",
  "/airwaves",
  "/airwaves/networks",
  "/airwaves/clients",
  "/airwaves/channels",
  "/airwaves/security",
  "/issues",
  "/server-health",
  "/about",
  "/about/history",
  "/settings/onboarding",
  "/settings/internet-service",
  "/settings/synthetic",
  "/settings/web-services",
  "/settings/telegram",
  "/settings/gemini",
  "/settings/passkeys",
  "/settings/guest-visits",
];

test("every main page opens without an error", async ({ page }) => {
  test.setTimeout(120_000);
  const errors = watchForErrors(page);
  await signIn(page, "admin");
  for (const path of PAGES) {
    await page.goto(path);
    const main = page.locator("main.main");
    await expect(main, path).toBeVisible();
    await expect(main.getByText("Loading…"), path).toHaveCount(0);
    await expect(main.locator(".error, .state-box.error"), path).toHaveCount(0);
    expect(await main.innerText(), path).not.toBe("");
  }
  expect(errors).toEqual([]);
});

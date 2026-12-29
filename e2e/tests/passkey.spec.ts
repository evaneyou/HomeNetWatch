import { expect, test, type Page } from "@playwright/test";
import { USERS, watchForErrors } from "./helpers";

// Browsers refuse passkeys on a bare IP address, so these tests open the dashboard as localhost.
test.use({ baseURL: "http://localhost:3847" });

// Chromium's built-in stand-in for a phone's face or fingerprint reader.
async function addFingerprintReader(page: Page) {
  const cdp = await page.context().newCDPSession(page);
  await cdp.send("WebAuthn.enable");
  await cdp.send("WebAuthn.addVirtualAuthenticator", {
    options: {
      protocol: "ctap2",
      transport: "internal",
      hasResidentKey: true,
      hasUserVerification: true,
      isUserVerified: true,
      automaticPresenceSimulation: true,
    },
  });
}

async function typePassword(page: Page) {
  await page.locator("#username").fill(USERS.admin.username);
  await page.locator("#password").fill(USERS.admin.password);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
}

async function logOut(page: Page) {
  await page.getByRole("button", { name: "Show more" }).click();
  await page.getByRole("menuitem", { name: "Log out" }).click();
}

async function removeAll(page: Page) {
  await page.goto("/settings/passkeys");
  const rows = page.locator(".passkey-list li");
  await expect(page.getByRole("heading", { name: "Your passkeys" })).toBeVisible();
  for (let left = await rows.count(); left > 0; left -= 1) {
    await rows.first().getByRole("button").click();
    await page.getByRole("dialog").getByRole("button", { name: "Remove", exact: true }).click();
    await expect(rows).toHaveCount(left - 1);
  }
}

test("a password sign-in offers a passkey, and one tap signs in with it after that", async ({ page }) => {
  const errors = watchForErrors(page);
  await addFingerprintReader(page);
  await page.goto("/");
  await typePassword(page);
  await expect(page.getByRole("heading", { name: "Turn on passkey sign-in?" })).toBeVisible();
  await page.getByRole("button", { name: "Turn on", exact: true }).click();
  await expect(page.locator("main.main")).toBeVisible();

  await logOut(page);
  await expect(page.getByText("or use your password")).toBeVisible();
  await page.getByRole("button", { name: "Sign in with a passkey" }).click();
  await expect(page.locator("main.main")).toBeVisible();

  await removeAll(page);
  expect(errors).toEqual([]);
});

test("Not now keeps the offer quiet, and Settings can still add a passkey", async ({ page }) => {
  const errors = watchForErrors(page);
  await addFingerprintReader(page);
  await page.goto("/");
  await typePassword(page);
  await page.getByRole("button", { name: "Not now" }).click();
  await expect(page.locator("main.main")).toBeVisible();
  await logOut(page);
  await typePassword(page);
  await expect(page.locator("main.main")).toBeVisible();

  await page.goto("/settings/passkeys");
  await page.getByLabel("Name").fill("Test laptop");
  await page.getByLabel("Your current password").fill(USERS.admin.password);
  await page.getByRole("button", { name: "Add a passkey" }).click();
  await expect(page.getByRole("status")).toContainText("Passkey added");
  await expect(page.locator(".passkey-list li", { hasText: "Test laptop" })).toContainText("Not used yet");
  await removeAll(page);
  expect(errors).toEqual([]);
});

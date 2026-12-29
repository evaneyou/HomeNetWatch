import { expect, test } from "@playwright/test";
import { USERS, watchForErrors } from "./helpers";

// Browsers refuse passkeys on a bare IP address, so this test opens the dashboard as localhost.
test.use({ baseURL: "http://localhost:3847" });

test("the admin adds a passkey, signs in with it, and removes it", async ({ page }) => {
  const errors = watchForErrors(page);
  // Chromium's built-in stand-in for a phone's face or fingerprint reader.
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
  const name = `Test phone ${Date.now()}`;

  await page.goto("/");
  await page.locator("#username").fill(USERS.admin.username);
  await page.locator("#password").fill(USERS.admin.password);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(page.locator("main.main")).toBeVisible();

  await page.goto("/settings/passkeys");
  await page.getByLabel("Name").fill(name);
  await page.getByLabel("Your current password").fill(USERS.admin.password);
  await page.getByRole("button", { name: "Add a passkey" }).click();
  await expect(page.getByRole("status")).toContainText("Passkey added");
  await expect(page.getByText(name)).toBeVisible();

  await page.getByRole("button", { name: "Show more" }).click();
  await page.getByRole("menuitem", { name: "Log out" }).click();
  await page.getByRole("button", { name: "Sign in with a passkey" }).click();
  await expect(page.locator("main.main")).toBeVisible();

  await page.goto("/settings/passkeys");
  await expect(page.locator(".passkey-list li", { hasText: name })).toContainText("Last used");
  await page.getByRole("button", { name: `Remove ${name}` }).click();
  await page.getByRole("button", { name: "Remove", exact: true }).last().click();
  await expect(page.getByText(name)).toHaveCount(0);
  expect(errors).toEqual([]);
});

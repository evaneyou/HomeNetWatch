import { devices, expect, test } from "@playwright/test";
import { signIn } from "./helpers";

function phone(name: string) {
  const { userAgent, viewport, deviceScaleFactor, isMobile, hasTouch } = devices[name];
  return { userAgent, viewport, deviceScaleFactor, isMobile, hasTouch };
}

test.describe("on an Android phone", () => {
  test.use(phone("Pixel 7"));

  test("signing in offers the install, and the button opens the browser's own box", async ({ page }) => {
    await signIn(page, "viewer");
    const offer = page.getByRole("dialog", { name: "Install HomeNetWatch" });
    // Nothing shows until the browser's install box is ready, so the offer is always one tap.
    await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    await expect(offer).toHaveCount(0);

    await page.evaluate(() => {
      const event = new Event("beforeinstallprompt", { cancelable: true });
      Object.assign(event, {
        prompt: async () => document.body.setAttribute("data-prompted", "yes"),
        userChoice: Promise.resolve({ outcome: "accepted" }),
      });
      window.dispatchEvent(event);
    });
    await offer.getByRole("button", { name: "Install", exact: true }).click();
    await expect(page.locator("body")).toHaveAttribute("data-prompted", "yes");
    await expect(offer).toHaveCount(0);
  });
});

test.describe("on an iPhone", () => {
  test.use(phone("iPhone 14"));

  test("Not now keeps the offer quiet, and the menu still has it", async ({ page }) => {
    await signIn(page, "viewer");
    const offer = page.getByRole("dialog", { name: "Install HomeNetWatch" });
    await expect(offer.getByText("Add to Home Screen")).toBeVisible();
    await offer.getByRole("button", { name: "Not now" }).click();
    await expect(offer).toHaveCount(0);

    await page.getByRole("button", { name: "Show more" }).click();
    await page.getByRole("menuitem", { name: "Log out" }).click();
    await signIn(page, "viewer");
    await expect(offer).toHaveCount(0);

    await page.getByRole("button", { name: "Show more" }).click();
    await page.getByRole("menuitem", { name: "Install app" }).click();
    await expect(offer).toBeVisible();
  });

  test("a guest is not offered the app", async ({ page }) => {
    await signIn(page, "guest");
    await page.getByRole("button", { name: "Show more" }).click();
    await expect(page.getByRole("menuitem", { name: "About" })).toBeVisible();
    await expect(page.getByRole("menuitem", { name: "Install app" })).toHaveCount(0);
    await expect(page.getByRole("dialog", { name: "Install HomeNetWatch" })).toHaveCount(0);
  });
});

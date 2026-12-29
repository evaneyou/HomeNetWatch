import { devices, expect, test } from "@playwright/test";
import { signIn } from "./helpers";

function phone(name: string) {
  const { userAgent, viewport, deviceScaleFactor, isMobile, hasTouch } = devices[name];
  return { userAgent, viewport, deviceScaleFactor, isMobile, hasTouch };
}

test.describe("on an Android phone", () => {
  test.use(phone("Pixel 7"));

  function browserOffersInstall() {
    const event = new Event("beforeinstallprompt", { cancelable: true });
    Object.assign(event, {
      prompt: async () => document.body.setAttribute("data-prompted", "yes"),
      userChoice: Promise.resolve({ outcome: "accepted" }),
    });
    window.dispatchEvent(event);
  }

  test("Chrome's own install prompt is left alone, and the menu entry opens the same box", async ({ page }) => {
    await signIn(page, "viewer");
    // Chrome presents the install itself, so the dashboard does not put a card of its own on top.
    const offer = page.getByRole("dialog", { name: "Install HomeNetWatch" });
    await expect(page.getByRole("button", { name: "Show more" })).toBeVisible();
    await expect(offer).toHaveCount(0);
    const cancelled = await page.evaluate(() => {
      const event = new Event("beforeinstallprompt", { cancelable: true });
      Object.assign(event, {
        prompt: async () => document.body.setAttribute("data-prompted", "yes"),
        userChoice: Promise.resolve({ outcome: "accepted" }),
      });
      window.dispatchEvent(event);
      return event.defaultPrevented;
    });
    expect(cancelled).toBe(false);
    await page.getByRole("button", { name: "Show more" }).click();
    await page.getByRole("menuitem", { name: "Install app" }).click();
    await expect(page.locator("body")).toHaveAttribute("data-prompted", "yes");
    await expect(offer).toHaveCount(0);
  });

  test("without Chrome's box, the menu entry shows the taps in Chrome's own menu at once", async ({ page }) => {
    await signIn(page, "viewer");
    await page.getByRole("button", { name: "Show more" }).click();
    await page.getByRole("menuitem", { name: "Install app" }).click();
    const offer = page.getByRole("dialog", { name: "Install HomeNetWatch" });
    await expect(offer.getByText("beside the address bar")).toBeVisible({ timeout: 1000 });
    await expect(offer.getByText("already on this phone")).toBeVisible();
    await expect(offer.getByRole("button", { name: "Install", exact: true })).toHaveCount(0);
  });

  test("a box Chrome refuses to open falls back to the taps", async ({ page }) => {
    await signIn(page, "viewer");
    await page.evaluate(() => {
      const event = new Event("beforeinstallprompt", { cancelable: true });
      Object.assign(event, { prompt: () => Promise.reject(new Error("used")), userChoice: new Promise(() => undefined) });
      window.dispatchEvent(event);
    });
    await page.getByRole("button", { name: "Show more" }).click();
    await page.getByRole("menuitem", { name: "Install app" }).click();
    await expect(page.getByRole("dialog", { name: "Install HomeNetWatch" }).getByText("beside the address bar")).toBeVisible();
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

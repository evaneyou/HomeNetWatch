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

  test("the Install button opens the browser's own box", async ({ page }) => {
    await signIn(page, "viewer");
    const offer = page.getByRole("dialog", { name: "Install HomeNetWatch" });
    await expect(offer.getByRole("button", { name: "Install", exact: true })).toBeVisible();
    // Chrome on Android sends its install event only to a site with a service worker.
    await expect.poll(() => page.evaluate(async () => (await navigator.serviceWorker.getRegistration())?.active?.state)).toBe(
      "activated",
    );
    await page.evaluate(browserOffersInstall);
    await offer.getByRole("button", { name: "Install", exact: true }).click();
    await expect(page.locator("body")).toHaveAttribute("data-prompted", "yes");
    await expect(offer).toHaveCount(0);
  });

  test("tapped before the browser's box is ready, Install shows the menu taps at once", async ({ page }) => {
    await signIn(page, "viewer");
    const offer = page.getByRole("dialog", { name: "Install HomeNetWatch" });
    await offer.getByRole("button", { name: "Install", exact: true }).click();
    // No waiting: the taps that always work are there straight away.
    await expect(offer.getByText("Add to Home screen")).toBeVisible({ timeout: 1000 });
    await expect(offer.getByText("already on this phone")).toBeVisible();
    await expect(offer.getByRole("button", { name: "Install", exact: true })).toHaveCount(0);
    // If the browser's box turns up while the card is open, the button comes back and works.
    await page.evaluate(browserOffersInstall);
    await offer.getByRole("button", { name: "Install", exact: true }).click();
    await expect(page.locator("body")).toHaveAttribute("data-prompted", "yes");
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

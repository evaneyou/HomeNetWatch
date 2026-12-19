import { expect, test } from "@playwright/test";
import { signIn, watchForErrors } from "./helpers";

test("a guest sees masked values and cannot change anything", async ({ page }) => {
  const errors = watchForErrors(page);
  await signIn(page, "guest");
  const main = page.locator("main.main");
  // The server hides agent and place names from guests and the screen shows # marks.
  await expect(main.getByText("Pi ######").first()).toBeVisible();
  await expect(main.getByText("Pi Office")).toHaveCount(0);
  await page.goto("/airwaves/networks");
  await expect(page.locator(".anon-mark").first()).toBeVisible();

  // Writes are refused by the server, whatever the screen shows.
  const status = await page.evaluate(async () => {
    const api = "http://127.0.0.1:8847/api/v1";
    const me = await (await fetch(`${api}/auth/me`, { credentials: "include" })).json();
    const res = await fetch(`${api}/settings/internet-service`, {
      method: "PUT",
      credentials: "include",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": me.csrf_token },
      body: JSON.stringify({}),
    });
    return res.status;
  });
  expect(status).toBe(403);
  expect(errors.filter((e) => !e.includes("/settings/internet-service"))).toEqual([]);
});

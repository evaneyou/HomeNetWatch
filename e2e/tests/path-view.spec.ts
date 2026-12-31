import { expect, test } from "@playwright/test";
import { signIn, watchForErrors } from "./helpers";

test("Path View draws the hops from an agent to the server", async ({ page }) => {
  const errors = watchForErrors(page);
  await signIn(page, "admin");
  await page.goto("/path");
  const main = page.locator("main.main");
  await expect(main.getByRole("heading", { name: "Path View" })).toBeVisible();
  await expect(main.getByText("Network path")).toBeVisible();
  await expect(main.getByText("End to end")).toBeVisible();
  // Picking a hop shows its details.
  await expect(main.getByText("Reverse DNS")).toBeVisible();
  expect(errors).toEqual([]);
});

test("Path View opened directly has its controls styled and in one row", async ({ page }) => {
  await signIn(page, "admin");
  // A full page load, so nothing another page loaded can style this one.
  await page.goto("/path");
  const main = page.locator("main.main");
  const agent = await main.getByRole("button", { name: "Remote agent", exact: true }).boundingBox();
  const destination = await main.getByRole("button", { name: "Destination", exact: true }).boundingBox();
  const trace = await main.getByRole("button", { name: "Trace", exact: true }).boundingBox();
  expect(trace?.height).toBeGreaterThanOrEqual(44);
  expect(agent?.y).toBe(trace?.y);
  expect(destination?.y).toBe(trace?.y);
});

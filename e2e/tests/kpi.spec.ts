import { expect, test } from "@playwright/test";
import { signIn } from "./helpers";

test("Daily KPI history opens on the last three months and fills its panel", async ({ page }) => {
  await signIn(page, "admin");
  // The demo seed is a few days old; report older data so the range is not cut short.
  await page.route(/\/api\/v1\/kpi\?/, async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...(await response.json()), data_since: "2020-01-01" } });
  });
  await page.goto("/kpi");
  const panel = page.locator(".kpi-history");
  await expect(panel.locator(".kpi-heat-days span")).toHaveCount(3);
  await expect(panel.getByLabel("From")).toHaveValue(/-01$/);

  const header = await panel.locator("header").boundingBox();
  const grid = await panel.locator(".kpi-heat-grid").boundingBox();
  const rightEdge = (box: typeof grid) => (box ? box.x + box.width : NaN);
  expect(Math.abs(rightEdge(header) - rightEdge(grid))).toBeLessThanOrEqual(4);
});

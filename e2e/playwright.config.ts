import { defineConfig } from "@playwright/test";

// Runs against the real server and a production build of the dashboard, with the demo seed
// (see README.md). Both are started here unless something is already listening on the port.
const executablePath = process.env.PW_CHROMIUM_PATH || undefined;

export default defineConfig({
  testDir: "./tests",
  timeout: 30_000,
  expect: { timeout: 10_000 },
  fullyParallel: false,
  workers: 1,
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? [["list"], ["html", { open: "never" }]] : "list",
  use: {
    baseURL: "http://127.0.0.1:3847",
    trace: "off",
    viewport: { width: 1320, height: 900 },
    launchOptions: executablePath ? { executablePath } : {},
  },
  webServer: [
    {
      command: "uv run uvicorn app.main:app --host 127.0.0.1 --port 8847",
      cwd: "../server",
      url: "http://127.0.0.1:8847/api/v1/healthz",
      reuseExistingServer: !process.env.CI,
      timeout: 60_000,
    },
    {
      command: "npx vite preview --host 127.0.0.1 --port 3847 --strictPort",
      cwd: "../dashboard",
      url: "http://127.0.0.1:3847/",
      reuseExistingServer: !process.env.CI,
      timeout: 60_000,
    },
  ],
});

# Browser tests

A handful of Playwright tests of the main screens: sign-in, Home, Path View, the KPI daily history, the guest view, the phone install offer, and a pass over every page. They run against the real server and a production build of the dashboard, with the demo seed, so they catch what the server tests can't: a page that fails to load, a broken import after moving code, or a screen that shows a guest something it shouldn't.

```bash
docker compose up -d db                       # Postgres on 127.0.0.1:55432
cd server && uv sync --extra dev && uv run alembic upgrade head && uv run python -m app.seed && cd ..
cd dashboard && npm ci && npm run build && cd ..
cd e2e
npm ci
npx playwright install chromium               # once
npm test
```

The tests start the server (port 8847) and `vite preview` (port 3847) themselves, or reuse ones already running. To use a Chrome that is already installed, set `PW_CHROMIUM_PATH` to its path. CI runs the same tests in the **Browser tests** job.

The demo seed is for dev and CI only; never point these tests at production.

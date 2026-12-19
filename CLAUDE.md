# HomeNetWatch: notes for Claude Code

Home network monitoring. Raspberry Pi and Android TV remote agents push test results to a FastAPI + Postgres server. A React dashboard reads the server's API. `SPEC.md` is the source of truth for architecture, API shape and phases; read it before larger changes.

## Architecture rules

- Remote agent -> server (ingest). Browser -> dashboard -> server (read). The remote agent never talks to the dashboard.
- Stack: FastAPI, Postgres, React + Vite + TypeScript, TanStack Query, Recharts. No Grafana.
- Prefer thin APIs. Charts use Recharts only.
- Auth is cookie based with CSRF. Roles are enforced **server-side**; never rely on the UI to hide or block something.
- Out of scope unless asked: staged test runner, webhooks, full enrollment ETag matrix, long Playwright journeys, Grafana. A handful of browser tests of the main screens live in `e2e/` (owner asked, 2026-12-19); keep that set small.

## Layout

- `server/`: FastAPI app (`app/`), Alembic migrations (`alembic/`), seed, tests (`tests/`)
- `dashboard/`: Vite React UI (`src/`)
- `monitor/`: Raspberry Pi agent package (setup page, enrollment, checks, install scripts). Bump `AGENT_VERSION` in `monitor/agent_state.py` when it changes
- `android/`: Android TV agent (Kotlin). Raise `versionCode` and `versionName` in `android/app/build.gradle.kts` to publish an update; CI builds, tests and releases the APK
- `site/`: the static landing page served at `/welcome/` and on `www.homenetwatch.com` (description, docs links, bio, one-click guest demo via `enter.html`). Plain HTML, CSS and JS; no build.
- `deploy/`, `docker-compose.yml`, `docker-compose.prod.yml`, `wireguard/`, `librespeed/`: stack and production deployment (Caddy, RTNP receiver image, UDP 8998 allowlist units). Server-only sites and services go in the git-ignored `deploy/local/*.caddy` and `docker-compose.local.yml`, never in tracked files
- `docs/deploy.md` (any server) and `docs/deploy-oracle.md` (Oracle Cloud Always Free): production deployment guides
- `e2e/`: Playwright browser tests of sign-in, Home, Path View, the guest view and every page, against the demo seed (see `e2e/README.md`)
- `scripts/`: deploy, backup, local-up, test-server, bump-version, build-rtnp, rtnp-allowlist, update-geoip

## Commands

```bash
cp .env.example .env
docker compose up -d db                      # Postgres on 127.0.0.1:55432

cd server
uv sync --extra dev
uv run alembic upgrade head
uv run python -m app.seed                    # demo seed, dev only
uv run pytest -q                             # server tests
uvx ruff@0.16.9 check app tests                  # lint for mistakes (CI runs this)
uv run uvicorn app.main:app --reload --port 8847

./scripts/test-server.sh                     # same tests in a throwaway container (hns_test database)

cd dashboard
npm ci
npm run dev                                  # http://127.0.0.1:3847
npm run lint                                 # ESLint, mistakes only (CI runs this)
npm run build                                # type-check + production build (CI runs this)

cd e2e
npm ci && npx playwright install chromium    # once
npm test                                     # browser tests (needs the demo seed and a dashboard build)
```

CI (`.github/workflows/ci.yml`) runs server tests, the dashboard build, the browser tests in `e2e/` and `docker compose config`; `.github/workflows/android.yml` runs the Android unit tests and builds the APK (`cd android && ./gradlew testDebugUnitTest assembleDebug`). Run the same checks before pushing.

## Conventions

- Conventional commits: `feat:`, `fix:`, `docs:`, `test:`, `chore:`.
- Add or update tests for any behavior change. Server tests live in `server/tests/`.
- Update `README.md`, `SPEC.md` or the component README when behavior changes, and add a line under **Unreleased** in `CHANGELOG.md` for user-visible changes.
- New database changes need an Alembic migration. Check that dev and prod would end at the same head.
- Seeds are idempotent. Production is seeded with `python -m app.seed --users-only`, never the demo seed.

## Ground rules

- Dev and prod are the same machine (one Pi sensor can report to only one server), so work happens directly on the production server. The owner accepts that a change may break the live site. Still: commit changes to git so they can be reverted, and tell the owner what you are about to restart or rebuild.
- Deploy with `./scripts/deploy.sh` in the repo folder: plain `docker compose up --build -d` leaves `rtnp` detached from the tunnel whenever `wireguard` is recreated. Run `./scripts/backup.sh` first when a change touches the database, migrations, enrollment or the agent/WireGuard ports.
- Do not delete or recreate Docker volumes (database, WireGuard keys, TLS pin) without asking; they cannot be rebuilt from git.
- **This repository is public.** Never commit or paste secrets, device keys, installer codes, `.env` values, WireGuard or TLS keys, real home IP addresses, device MACs, SSIDs or location data. Use `.env.example` for placeholders.
- Keep dashboard changes shared-component safe: the Home page must not change unless the task says so.
- Do not copy dev data (users, audit events, installer codes, check-ins) into production.

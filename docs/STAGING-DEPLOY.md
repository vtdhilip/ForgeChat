# Staging Automatic Deployment Flow

This document describes the automated staging CI/CD flow implemented for Synaptic Chat (`backend-python` + `frontend` + `staging-db` + `staging-redis` + `staging-s3`).

## Pipeline Overview

1. **Local commit** (`.githooks/pre-commit`)
   Enable locally once with:
   ```bash
   git config core.hooksPath .githooks
   ```
   Runs secret pattern scanning, Python syntax compilation (`backend-python/`), shell syntax checks (`scripts/staging/`), and unit tests for modified components.

2. **Test** (`.github/workflows/staging-deploy.yml`)
   Triggered on pushes to `main` and `feat/fastapi-backend` (and `workflow_dispatch`):
   - `test-python`: `compileall`, `ruff` fatal checks, `backend-python/tests/`, and `tests/staging/test_smoke_test.py`
   - `test-frontend`: `npm ci`, `npm run test:unit`, and `npm run build`
   - `test-migrations`: applies every `db/migrations/*.sql` in order against a fresh Postgres 15 service
   - `test-scripts-and-secrets`: `bash -n`, `tests/staging/test_deploy_sh.sh`, regex secret check, and `gitleaks` full-history scan

3. **Build to GHCR** (`build` job)
   Builds self-contained immutable images tagged with `${{ github.sha }}` (and `staging-latest`):
   - `ghcr.io/<owner>/forgechat-staging-backend:<sha>` (from `backend-python/Dockerfile.staging`, bakes `db/migrations/` into `/app/db/migrations`)
   - `ghcr.io/<owner>/forgechat-staging-frontend:<sha>` (from `frontend/Dockerfile` with `NGINX_CONF=nginx.staging.conf`)

4. **Staging deploy** (`deploy-staging` job)
   Connects to the staging VPS via SSH and executes **only** `/root/apps/SynapticChat-staging/deploy.sh deploy <sha> --defer-promote`:
   - Pulls exact `<sha>` images from GHCR
   - Runs advisory-locked `staging-migrate` once to completion
   - Restarts `staging-backend-1`, `staging-backend-2`, `staging-worker`, `staging-scheduler`, and `staging-frontend`
   - Verifies local health (`http://127.0.0.1:8081/api/health` + container states); auto-restores `.deploy_state/last_healthy_sha` if anything fails

5. **Smoke tests** (`smoke-tests` job — `scripts/staging/smoke_test.py`)
   Runs against `https://staging.synapticinfo.com`:
   - **Health**: load-balanced `/api/health` across API replicas, `/api/auth/status` DB check, and `/` SPA check
   - **Login**: rejects invalid credentials (`401`); if `STAGING_SMOKE_EMAIL` & `STAGING_SMOKE_PASSWORD` are set, verifies `POST /api/auth/login` + `GET /api/auth/me`
   - **Webhook**: rejects invalid verify token (`403`) & forged `X-Hub-Signature-256` (`403`/`503`); optionally verifies `GET` challenge & signed `POST` payload
   - On pass: runs `deploy.sh confirm <sha>` to record `.deploy_state/last_healthy_sha`
   - On failure: runs `deploy.sh rollback` to restore the previous healthy SHA automatically

---

## One-Time VPS & GitHub Setup

### 1. Generate a dedicated deploy SSH keypair
On your workstation (do **not** commit the private key):
```bash
ssh-keygen -t ed25519 -C "github-actions-staging" -f ~/.ssh/synapticchat_staging_ci -N ""
```

### 2. Bootstrap the staging VPS (`50.6.44.53`)
Copy `docker-compose.staging.yml`, `.env.staging.example`, `scripts/staging/deploy.sh`, and `scripts/staging/setup_vps.sh` to the VPS and run:
```bash
CI_SSH_PUBKEY="$(cat ~/.ssh/synapticchat_staging_ci.pub)" \
  bash scripts/staging/setup_vps.sh
```
This installs `/root/apps/SynapticChat-staging/deploy.sh` and restricts the CI SSH key in `/root/.ssh/authorized_keys` with:
`command="/root/apps/SynapticChat-staging/deploy.sh --ssh-dispatch",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty,no-user-rc`

If your GHCR packages are private, also pass `GHCR_USERNAME` and `GHCR_TOKEN` (PAT with `read:packages`) to `setup_vps.sh`, or make the GHCR packages public in GitHub Packages settings.

Ensure `/root/apps/SynapticChat-staging/.env.staging` has real generated secrets (`openssl rand -hex 32`) and `DATABASE_URL` pointing to `@staging-db:`.

> **Isolation note:** For full blast-radius isolation from production, run staging on a dedicated VPS/VM rather than co-locating it with the production Docker daemon.

### 3. Configure GitHub Environment (`staging`)
In GitHub **Settings -> Environments -> `staging`** (with **no required reviewers** for automatic staging deploys):

**Secrets**:
- `STAGING_SSH_KEY` — private key (`~/.ssh/synapticchat_staging_ci`)
- `STAGING_SMOKE_EMAIL` *(optional)* — staging login smoke user email
- `STAGING_SMOKE_PASSWORD` *(optional)* — staging login smoke user password
- `STAGING_WEBHOOK_VERIFY_TOKEN` *(optional)* — staging Meta webhook verify token
- `STAGING_META_APP_SECRET` *(optional)* — staging Meta app secret for signed POST smoke test

**Variables**:
- `STAGING_VPS_HOST_KEY` **(required — CI fails closed without it)** — output of `ssh-keyscan -H 50.6.44.53`
- `STAGING_DOMAIN` *(optional override, default: `staging.synapticinfo.com`)*
- `STAGING_VPS_HOST` *(optional override, default: `50.6.44.53`)*
- `STAGING_VPS_USER` *(optional override, default: `root`)*

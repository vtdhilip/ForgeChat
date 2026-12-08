#!/usr/bin/env bash
set -euo pipefail

# Deploy Synaptic Chat Staging ONLY (completely isolated from production).
# Usage:
#   ./scripts/deploy_staging.sh [branch]           # SSH to VPS and deploy
#   ./scripts/deploy_staging.sh --local [branch]   # Run directly on VPS inside staging dir

LOCAL_MODE=0
if [ "${1:-}" = "--local" ]; then
  LOCAL_MODE=1
  shift
fi

VPS_HOST="${VPS_HOST:-50.6.44.53}"
VPS_USER="${VPS_USER:-root}"
STAGING_DIR="${STAGING_DIR:-/root/apps/SynapticChat-staging}"
BRANCH="${1:-$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo 'feat/fastapi-backend')}"

read -r -d '' REMOTE_SCRIPT <<'EOF' || true
set -euo pipefail

STAGING_DIR="${STAGING_DIR:-/root/apps/SynapticChat-staging}"
BRANCH="${DEPLOY_BRANCH:-feat/fastapi-backend}"

if [ ! -d "$STAGING_DIR/.git" ]; then
  echo "ERROR: Staging repo not found at $STAGING_DIR"
  exit 1
fi

cd "$STAGING_DIR"

if [ ! -f ".env.staging" ]; then
  echo "ERROR: .env.staging is missing in $STAGING_DIR"
  exit 1
fi

# Safety guards: refuse to run if .env.staging points anywhere other than staging-db
grep -qE '^DATABASE_URL=.*@staging-db:' .env.staging \
  || { echo "REFUSING: DATABASE_URL in .env.staging does not point to @staging-db:"; exit 1; }

if grep -qiE 'synapticchat-db|forgecrm-db|postgres:forgechat' .env.staging; then
  echo "REFUSING: .env.staging references a production database target!"
  exit 1
fi

echo "==> Updating staging repo ($BRANCH)..."
git fetch origin
git stash 2>/dev/null || true
git checkout "$BRANCH" 2>/dev/null || git checkout -b "$BRANCH" "origin/$BRANCH"
git pull origin "$BRANCH"

if docker compose version >/dev/null 2>&1; then
  DC=(docker compose)
elif command -v docker-compose >/dev/null 2>&1; then
  DC=(docker-compose)
else
  echo "ERROR: Neither 'docker compose' nor 'docker-compose' found."
  exit 1
fi

COMPOSE=("${DC[@]}" -p synapticchat-staging -f docker-compose.staging.yml --env-file .env.staging)

echo "==> Building and starting staging containers..."
"${COMPOSE[@]}" up -d --build --remove-orphans

echo "==> Waiting for staging-db to become healthy..."
for _ in $(seq 1 20); do
  status="$(docker inspect -f '{{.State.Health.Status}}' synapticchat-staging-db 2>/dev/null || true)"
  [ "$status" = "healthy" ] && break
  sleep 2
done

if [ "$(docker inspect -f '{{.State.Health.Status}}' synapticchat-staging-db 2>/dev/null || true)" != "healthy" ]; then
  echo "ERROR: synapticchat-staging-db is not healthy"
  exit 1
fi

echo "==> Applying pending SQL migrations to synapticchat-staging-db..."
docker exec synapticchat-staging-db psql -U staging -d synapticchat_staging -v ON_ERROR_STOP=1 -c \
  "CREATE SCHEMA IF NOT EXISTS coexistence; CREATE TABLE IF NOT EXISTS coexistence.schema_migrations (filename VARCHAR(255) PRIMARY KEY, applied_at TIMESTAMPTZ DEFAULT NOW());"

MIGRATIONS_APPLIED=0
for f in $(ls db/migrations/*.sql 2>/dev/null | sort); do
  fname="$(basename "$f")"
  applied="$(docker exec synapticchat-staging-db psql -U staging -d synapticchat_staging -t -A -c \
    "SELECT 1 FROM coexistence.schema_migrations WHERE filename = '$fname';" 2>/dev/null || echo "0")"
  if [ "$applied" != "1" ]; then
    echo "  Applying migration: $fname..."
    {
      echo "SET search_path TO coexistence, public;"
      cat "$f"
      echo "INSERT INTO coexistence.schema_migrations (filename) VALUES ('$fname') ON CONFLICT DO NOTHING;"
    } | docker exec -i synapticchat-staging-db psql -v ON_ERROR_STOP=1 -U staging -d synapticchat_staging
    MIGRATIONS_APPLIED=$((MIGRATIONS_APPLIED + 1))
  fi
done

if [ "$MIGRATIONS_APPLIED" -gt 0 ]; then
  echo "==> Applied ${MIGRATIONS_APPLIED} migration(s); restarting API and worker containers so lifespan hooks see full schema..."
  "${COMPOSE[@]}" restart staging-backend-1 staging-backend-2 staging-worker
fi

"${COMPOSE[@]}" ps

STAGING_PORT="$(grep -E '^STAGING_HTTP_PORT=' .env.staging | cut -d= -f2- | tr -d '[:space:]' || true)"
STAGING_PORT="${STAGING_PORT:-8081}"
STAGING_DOMAIN="$(grep -E '^STAGING_DOMAIN=' .env.staging | cut -d= -f2- | tr -d '[:space:]' || true)"

echo "==> Verifying local staging health (http://127.0.0.1:${STAGING_PORT}/api/health)..."
for _ in $(seq 1 15); do
  if curl -fsS "http://127.0.0.1:${STAGING_PORT}/api/health" >/dev/null 2>&1; then
    break
  fi
  sleep 2
done
curl -fsS "http://127.0.0.1:${STAGING_PORT}/api/health"
echo ""

if [ -n "$STAGING_DOMAIN" ]; then
  echo "==> Checking public HTTPS health (https://${STAGING_DOMAIN}/api/health)..."
  curl -fsS --max-time 10 "https://${STAGING_DOMAIN}/api/health" || echo "WARN: Public HTTPS check did not succeed yet (check DNS / Caddy)"
  echo ""
fi

echo "==> Staging deploy complete."
EOF

if [ "$LOCAL_MODE" = "1" ]; then
  STAGING_DIR="$(pwd)" DEPLOY_BRANCH="$BRANCH" bash -c "$REMOTE_SCRIPT"
  exit 0
fi

echo "=========================================================="
echo " Synaptic Chat: STAGING Deployment (${BRANCH})"
echo "=========================================================="
echo "VPS Target:  ${VPS_USER}@${VPS_HOST}"
echo "Staging Dir: ${STAGING_DIR}"
echo ""

SSH_CMD="STAGING_DIR='${STAGING_DIR}' DEPLOY_BRANCH='${BRANCH}' bash -s"
if [ -n "${VPS_PASSWORD:-}" ] && command -v sshpass >/dev/null 2>&1; then
  sshpass -p "$VPS_PASSWORD" ssh -o StrictHostKeyChecking=no "${VPS_USER}@${VPS_HOST}" "$SSH_CMD" <<< "$REMOTE_SCRIPT"
else
  ssh -o StrictHostKeyChecking=no "${VPS_USER}@${VPS_HOST}" "$SSH_CMD" <<< "$REMOTE_SCRIPT"
fi

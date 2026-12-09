#!/usr/bin/env bash
set -euo pipefail

# Manual helper for Synaptic Chat Staging deployment.
#
# Preferred (immutable GHCR SHA image via VPS deploy.sh):
#   ./scripts/deploy_staging.sh --sha <commit-sha>
#
# Legacy local build on VPS (no GHCR pull):
#   ./scripts/deploy_staging.sh [branch]
#   ./scripts/deploy_staging.sh --local [branch]

VPS_HOST="${VPS_HOST:-50.6.44.53}"
VPS_USER="${VPS_USER:-root}"
STAGING_DIR="${STAGING_DIR:-/root/apps/SynapticChat-staging}"

if [ "${1:-}" = "--sha" ]; then
  SHA="${2:?Usage: ./scripts/deploy_staging.sh --sha <commit-sha>}"
  if [[ ! "$SHA" =~ ^[0-9a-fA-F]{7,40}$ ]]; then
    echo "ERROR: Invalid commit SHA '${SHA}'. Expected 7-40 hex characters." >&2
    exit 1
  fi
  echo "=========================================================="
  echo " Synaptic Chat: STAGING SHA Deployment (${SHA})"
  echo "=========================================================="
  REMOTE_DEPLOY="${STAGING_DIR}/deploy.sh deploy ${SHA}"
  if [ -n "${VPS_PASSWORD:-}" ] && command -v sshpass >/dev/null 2>&1; then
    sshpass -p "$VPS_PASSWORD" ssh -o StrictHostKeyChecking=accept-new "${VPS_USER}@${VPS_HOST}" "$REMOTE_DEPLOY"
  else
    ssh -o StrictHostKeyChecking=accept-new "${VPS_USER}@${VPS_HOST}" "$REMOTE_DEPLOY"
  fi
  exit 0
fi

LOCAL_MODE=0
if [ "${1:-}" = "--local" ]; then
  LOCAL_MODE=1
  shift
fi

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

echo "==> Building local staging images and starting containers..."
STAGING_IMAGE_TAG="local-$(git rev-parse --short HEAD)" "${COMPOSE[@]}" up -d --build --remove-orphans

MIGRATE_EXIT="$(docker inspect -f '{{.State.ExitCode}}' synapticchat-staging-migrate 2>/dev/null || echo '1')"
if [ "$MIGRATE_EXIT" != "0" ]; then
  echo "ERROR: synapticchat-staging-migrate exited with code ${MIGRATE_EXIT}"
  docker logs synapticchat-staging-migrate --tail 40 || true
  exit 1
fi

"${COMPOSE[@]}" ps

STAGING_PORT="$(grep -E '^STAGING_HTTP_PORT=' .env.staging | cut -d= -f2- | tr -d '[:space:]' || true)"
STAGING_PORT="${STAGING_PORT:-8081}"

for _ in $(seq 1 15); do
  if curl -fsS "http://127.0.0.1:${STAGING_PORT}/api/health" >/dev/null 2>&1; then
    break
  fi
  sleep 2
done
curl -fsS "http://127.0.0.1:${STAGING_PORT}/api/health"
echo ""
EOF

if [ "$LOCAL_MODE" = "1" ]; then
  STAGING_DIR="$(pwd)" DEPLOY_BRANCH="$BRANCH" bash -c "$REMOTE_SCRIPT"
  exit 0
fi

SSH_CMD="STAGING_DIR='${STAGING_DIR}' DEPLOY_BRANCH='${BRANCH}' bash -s"
if [ -n "${VPS_PASSWORD:-}" ] && command -v sshpass >/dev/null 2>&1; then
  sshpass -p "$VPS_PASSWORD" ssh -o StrictHostKeyChecking=accept-new "${VPS_USER}@${VPS_HOST}" "$SSH_CMD" <<< "$REMOTE_SCRIPT"
else
  ssh -o StrictHostKeyChecking=accept-new "${VPS_USER}@${VPS_HOST}" "$SSH_CMD" <<< "$REMOTE_SCRIPT"
fi

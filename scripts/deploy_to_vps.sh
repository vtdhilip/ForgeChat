#!/bin/bash
set -e

# Deploy latest changes to production VPS (`forgechat` project ONLY)
VPS_HOST="${VPS_HOST:-50.6.44.53}"
VPS_USER="${VPS_USER:-root}"
BRANCH="${1:-$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo 'feat/fastapi-backend')}"

echo "=========================================================="
echo " Synaptic Chat: VPS PRODUCTION Deployment (${BRANCH})"
echo "=========================================================="
echo "VPS Target: ${VPS_USER}@${VPS_HOST}"
echo "Branch:     ${BRANCH}"
echo ""

read -r -d '' REMOTE_SCRIPT <<'EOF' || true
set -e

BRANCH="${DEPLOY_BRANCH:-feat/fastapi-backend}"

echo "==> Locating production repository on VPS..."
REPO_DIR=""
PROJECT_NAME="forgechat"
CONFIG_FILES=""

# Match ONLY the exact production container name (never staging)
BACKEND_CID=$(docker ps -qf "name=^synapticchat-backend$" | head -n 1)
if [ -n "$BACKEND_CID" ]; then
  REPO_DIR=$(docker inspect "$BACKEND_CID" --format '{{ index .Config.Labels "com.docker.compose.project.working_dir" }}' 2>/dev/null || echo "")
  DETECTED_PROJECT=$(docker inspect "$BACKEND_CID" --format '{{ index .Config.Labels "com.docker.compose.project" }}' 2>/dev/null || echo "")
  CONFIG_FILES=$(docker inspect "$BACKEND_CID" --format '{{ index .Config.Labels "com.docker.compose.project.config_files" }}' 2>/dev/null || echo "")
  [ -n "$DETECTED_PROJECT" ] && PROJECT_NAME="$DETECTED_PROJECT"
fi

# Fallback search if not found from docker label (never match *-staging)
if [ -z "$REPO_DIR" ] || [ ! -d "$REPO_DIR/.git" ]; then
  for dir in /root/apps/ForgeChat /root/forgechat /root/ForgeChat /root/SynapticChat /root/synapticchat /home/*/forgechat /home/*/ForgeChat /var/www/forgechat; do
    if [ -d "$dir/.git" ]; then
      REPO_DIR="$dir"
      break
    fi
  done
fi

if [ -z "$REPO_DIR" ] || [ ! -d "$REPO_DIR/.git" ]; then
  echo "ERROR: Could not locate production git repository directory on VPS."
  exit 1
fi

case "$REPO_DIR" in
  *staging*)
    echo "REFUSING: Resolved directory ($REPO_DIR) looks like staging, not production!"
    exit 1
    ;;
esac

echo "==> Production directory: ${REPO_DIR} (project: ${PROJECT_NAME})"
cd "${REPO_DIR}"

# Safety guard: refuse to deploy production if .env points to staging-db
if [ -f ".env" ] && grep -qiE 'staging-db|synapticchat_staging' .env; then
  echo "REFUSING: Production .env references staging-db or synapticchat_staging!"
  exit 1
fi

echo "==> Fetching latest changes from origin..."
git fetch origin

echo "==> Stashing any local changes on VPS..."
git stash 2>/dev/null || true

echo "==> Checking out branch: ${BRANCH}..."
git checkout "${BRANCH}" 2>/dev/null || git checkout -b "${BRANCH}" "origin/${BRANCH}"
git pull origin "${BRANCH}"

echo "==> Rebuilding and restarting production containers..."
COMPOSE_ARGS=(-p "${PROJECT_NAME}")
if [ -n "$CONFIG_FILES" ]; then
  IFS=',' read -ra CF_ARR <<< "$CONFIG_FILES"
  for cf in "${CF_ARR[@]}"; do
    COMPOSE_ARGS+=(-f "$cf")
  done
elif [ -f "docker-compose.python.yml" ] && docker inspect synapticchat-backend --format '{{.Config.Cmd}}' 2>/dev/null | grep -q 'uvicorn'; then
  COMPOSE_ARGS+=(-f docker-compose.yml -f docker-compose.python.yml)
elif [ -f "docker-compose.prod.yml" ] && ! ss -ltn 2>/dev/null | grep -qE ':80($| )'; then
  COMPOSE_ARGS+=(-f docker-compose.yml -f docker-compose.prod.yml)
else
  COMPOSE_ARGS+=(-f docker-compose.yml)
fi

if docker compose version >/dev/null 2>&1; then
  DC=(docker compose)
elif command -v docker-compose >/dev/null 2>&1; then
  DC=(docker-compose)
else
  echo "ERROR: Neither 'docker compose' nor 'docker-compose' found."
  exit 1
fi

"${DC[@]}" "${COMPOSE_ARGS[@]}" up -d --build

echo "==> Waiting for services to become healthy (10s)..."
sleep 10

echo "==> Applying pending database migrations to synapticchat-db..."
DB_CID=$(docker ps -qf "name=^synapticchat-db$" | head -n 1)

if [ -n "$DB_CID" ]; then
  docker exec -i "$DB_CID" psql -U postgres -d postgres -v ON_ERROR_STOP=1 -c "CREATE SCHEMA IF NOT EXISTS coexistence; CREATE TABLE IF NOT EXISTS coexistence.schema_migrations (filename VARCHAR(255) PRIMARY KEY, applied_at TIMESTAMPTZ DEFAULT NOW());"
  for f in db/migrations/*.sql; do
    [ -f "$f" ] || continue
    fname=$(basename "$f")
    applied=$(docker exec -i "$DB_CID" psql -U postgres -d postgres -t -A -c "SELECT 1 FROM coexistence.schema_migrations WHERE filename = '$fname';" 2>/dev/null || echo "0")
    if [ "$applied" != "1" ]; then
      echo "  Applying migration: $fname..."
      (echo "SET search_path TO coexistence, public;"; cat "$f"; echo "INSERT INTO coexistence.schema_migrations (filename) VALUES ('$fname') ON CONFLICT DO NOTHING;") | docker exec -i "$DB_CID" psql -v ON_ERROR_STOP=1 -U postgres -d postgres
      echo "  Successfully applied $fname"
    fi
  done
  echo "==> Migrations up to date."
else
  echo "WARNING: Could not find synapticchat-db container to run migrations."
fi

echo "==> Production container status:"
"${DC[@]}" "${COMPOSE_ARGS[@]}" ps

echo "==> Production deployment completed successfully!"
EOF

SSH_CMD="DEPLOY_BRANCH='${BRANCH}' bash -s"

if [ -n "$VPS_PASSWORD" ] && command -v sshpass >/dev/null 2>&1; then
  echo "Connecting via sshpass with \$VPS_PASSWORD..."
  sshpass -p "$VPS_PASSWORD" ssh -o StrictHostKeyChecking=no "${VPS_USER}@${VPS_HOST}" "$SSH_CMD" <<< "$REMOTE_SCRIPT"
else
  echo "Connecting via SSH (enter root password if prompted)..."
  ssh -o StrictHostKeyChecking=no "${VPS_USER}@${VPS_HOST}" "$SSH_CMD" <<< "$REMOTE_SCRIPT"
fi

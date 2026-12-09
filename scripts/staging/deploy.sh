#!/usr/bin/env bash
set -euo pipefail

# Synaptic Chat — Isolated Staging Deploy Script (the ONLY command CI may run on VPS)
#
# Subcommands:
#   deploy.sh <sha> [--defer-promote]
#   deploy.sh deploy <sha> [--defer-promote]
#   deploy.sh confirm <sha>
#   deploy.sh rollback
#   deploy.sh status
#   deploy.sh --ssh-dispatch            # OpenSSH authorized_keys forced-command entrypoint
#
# Flow:
#   Pull SHA image -> Migrate once -> Restart API, workers -> Restart nginx -> Health check
#   Records last healthy SHA; restores it automatically on failure.

if [ "${1:-}" = "--ssh-dispatch" ]; then
  unset STAGING_DIR STAGING_STATE_DIR STAGING_ENV_FILE STAGING_COMPOSE_FILE \
        STAGING_HEALTH_TIMEOUT_SEC STAGING_BACKEND_IMAGE STAGING_FRONTEND_IMAGE \
        STAGING_HEALTH_URL DOCKER_COMPOSE_BIN DOCKER_HOST DOCKER_CONFIG \
        GHCR_USERNAME GHCR_TOKEN BASH_ENV
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_STAGING_DIR="/root/apps/SynapticChat-staging"
if [ -n "${STAGING_DIR:-}" ]; then
  STAGING_DIR="$STAGING_DIR"
elif [ -f "${SCRIPT_DIR}/docker-compose.staging.yml" ]; then
  STAGING_DIR="$SCRIPT_DIR"
else
  STAGING_DIR="$DEFAULT_STAGING_DIR"
fi

STATE_DIR="${STAGING_STATE_DIR:-${STAGING_DIR}/.deploy_state}"
LAST_HEALTHY_FILE="${STATE_DIR}/last_healthy_sha"
PREV_HEALTHY_FILE="${STATE_DIR}/previous_healthy_sha"
CURRENT_SHA_FILE="${STATE_DIR}/current_sha"
LOCK_DIR="${STATE_DIR}/deploy.lock"
ENV_FILE="${STAGING_ENV_FILE:-.env.staging}"
COMPOSE_FILE="${STAGING_COMPOSE_FILE:-docker-compose.staging.yml}"
HEALTH_TIMEOUT_SEC="${STAGING_HEALTH_TIMEOUT_SEC:-90}"
if [[ ! "$HEALTH_TIMEOUT_SEC" =~ ^[0-9]+$ ]]; then
  echo "ERROR: Invalid STAGING_HEALTH_TIMEOUT_SEC '${HEALTH_TIMEOUT_SEC}'" >&2
  exit 1
fi

BACKEND_WORKERS=(
  staging-backend-1
  staging-backend-2
  staging-worker
  staging-scheduler
)
PULL_SERVICES=(
  staging-migrate
  "${BACKEND_WORKERS[@]}"
  staging-frontend
)
INFRA_SERVICES=(
  staging-db
  staging-redis
  staging-s3
)

EPHEMERAL_DOCKER_CONFIG=""

log() {
  printf '%s [deploy.sh] %s\n' "$(date -u +'%Y-%m-%dT%H:%M:%SZ')" "$*"
}

die() {
  log "ERROR: $*" >&2
  exit 1
}

cleanup_on_exit() {
  rmdir "$LOCK_DIR" 2>/dev/null || true
  if [ -n "$EPHEMERAL_DOCKER_CONFIG" ] && [ -d "$EPHEMERAL_DOCKER_CONFIG" ]; then
    rm -rf "$EPHEMERAL_DOCKER_CONFIG"
  fi
}

validate_sha() {
  local raw="${1:-}"
  if [[ ! "$raw" =~ ^[0-9a-fA-F]{7,40}$ ]]; then
    die "Invalid commit SHA '${raw}'. Expected 7-40 hex characters."
  fi
  printf '%s' "$(printf '%s' "$raw" | tr '[:upper:]' '[:lower:]')"
}

acquire_lock() {
  mkdir -p "$STATE_DIR"
  local attempts=0
  while ! mkdir "$LOCK_DIR" 2>/dev/null; do
    attempts=$((attempts + 1))
    if [ "$attempts" -ge 30 ]; then
      die "Another staging deployment is already holding lock: $LOCK_DIR"
    fi
    sleep 2
  done
  trap cleanup_on_exit EXIT
}

read_env_value() {
  local key="$1"
  local default_val="${2:-}"
  local file="${3:-$ENV_FILE}"
  local val
  val="$(grep -E "^${key}=" "$file" | tail -n 1 | cut -d= -f2- | tr -d '\r' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//' || true)"
  if [ -n "$val" ]; then
    printf '%s' "$val"
  else
    printf '%s' "$default_val"
  fi
}

check_staging_safety() {
  cd "$STAGING_DIR" || die "Staging directory not found: $STAGING_DIR"

  [ -f "$COMPOSE_FILE" ] || die "Compose file missing: $STAGING_DIR/$COMPOSE_FILE"
  [ -f "$ENV_FILE" ] || die "Environment file missing: $STAGING_DIR/$ENV_FILE"

  local db_url
  db_url="$(read_env_value "DATABASE_URL" "")"
  if [[ ! "$db_url" =~ @staging-db: ]]; then
    die "REFUSING: Effective DATABASE_URL in $ENV_FILE does not point to @staging-db:"
  fi

  if grep -qiE 'synapticchat-db|forgecrm-db|postgres:forgechat' "$ENV_FILE"; then
    die "REFUSING: $ENV_FILE references a production database target!"
  fi

  if grep -qE '^(STAGING_DB_PASSWORD|DATABASE_URL|JWT_SECRET|SYNAPTICCHAT_ENCRYPTION_KEY)=.*CHANGE_ME' "$ENV_FILE"; then
    die "REFUSING: $ENV_FILE still contains CHANGE_ME placeholder values!"
  fi
}

resolve_compose_cmd() {
  if [ -n "${DOCKER_COMPOSE_BIN:-}" ]; then
    read -r -a DC <<< "$DOCKER_COMPOSE_BIN"
  elif docker compose version >/dev/null 2>&1; then
    DC=(docker compose)
  elif command -v docker-compose >/dev/null 2>&1; then
    DC=(docker-compose)
  else
    die "Neither 'docker compose' nor 'docker-compose' found."
  fi

  COMPOSE=("${DC[@]}" -p synapticchat-staging -f "$COMPOSE_FILE" --env-file "$ENV_FILE")
}

ghcr_login_if_configured() {
  local ghcr_env="${STAGING_DIR}/.ghcr_env"
  local ghcr_user="${GHCR_USERNAME:-}"
  local ghcr_tok="${GHCR_TOKEN:-}"

  if [ -f "$ghcr_env" ]; then
    [ -n "$ghcr_user" ] || ghcr_user="$(read_env_value "GHCR_USERNAME" "" "$ghcr_env")"
    [ -n "$ghcr_tok" ] || ghcr_tok="$(read_env_value "GHCR_TOKEN" "" "$ghcr_env")"
  fi

  if [ -n "$ghcr_tok" ] && [ -n "$ghcr_user" ]; then
    EPHEMERAL_DOCKER_CONFIG="$(mktemp -d)"
    chmod 700 "$EPHEMERAL_DOCKER_CONFIG"
    export DOCKER_CONFIG="$EPHEMERAL_DOCKER_CONFIG"
    log "Logging into ghcr.io with ephemeral Docker config as ${ghcr_user}..."
    printf '%s' "$ghcr_tok" | docker login ghcr.io -u "$ghcr_user" --password-stdin >/dev/null
    unset ghcr_tok ghcr_user GHCR_TOKEN GHCR_USERNAME
  fi
}

seed_last_healthy_from_running() {
  if [ -f "$LAST_HEALTHY_FILE" ] && [ -s "$LAST_HEALTHY_FILE" ]; then
    return 0
  fi
  local running_image running_tag
  running_image="$(docker inspect -f '{{.Config.Image}}' synapticchat-staging-backend-1 2>/dev/null || true)"
  running_tag="${running_image##*:}"
  if [[ "$running_tag" =~ ^[0-9a-fA-F]{7,40}$ ]]; then
    printf '%s\n' "$(printf '%s' "$running_tag" | tr '[:upper:]' '[:lower:]')" > "$LAST_HEALTHY_FILE"
    log "Seeded last healthy SHA from running container: $(cat "$LAST_HEALTHY_FILE")"
  fi
}

record_healthy_sha() {
  local sha="$1"
  local existing=""
  if [ -f "$LAST_HEALTHY_FILE" ]; then
    existing="$(tr -d '[:space:]' < "$LAST_HEALTHY_FILE" || true)"
  fi
  if [ -n "$existing" ] && [ "$existing" != "$sha" ]; then
    printf '%s\n' "$existing" > "$PREV_HEALTHY_FILE"
  fi
  printf '%s\n' "$sha" > "$LAST_HEALTHY_FILE"
  printf '%s\n' "$sha" > "$CURRENT_SHA_FILE"
  log "Recorded healthy SHA: $sha"
}

check_disk_warning() {
  local disk_pct
  disk_pct="$(df -P / | awk 'NR==2 {gsub("%","",$5); print $5}' || true)"
  if [ -n "$disk_pct" ] && [ "$disk_pct" -ge 80 ]; then
    log "WARNING: Root filesystem disk usage is at ${disk_pct}% (>= 80%)."
  fi
}

wait_for_containers_healthy() {
  local timeout_sec="$1"
  shift
  local deadline=$(( $(date +%s) + timeout_sec ))
  local cname status

  while [ "$(date +%s)" -le "$deadline" ]; do
    local all_ok=1
    for cname in "$@"; do
      status="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$cname" 2>/dev/null || echo "missing")"
      if [ "$status" != "healthy" ] && [ "$status" != "running" ]; then
        all_ok=0
        break
      fi
    done
    if [ "$all_ok" = "1" ]; then
      return 0
    fi
    sleep 2
  done
  return 1
}

wait_for_infra_healthy() {
  log "Ensuring staging infra services (${INFRA_SERVICES[*]}) are up..."
  "${COMPOSE[@]}" up -d --no-build "${INFRA_SERVICES[@]}"
  if ! wait_for_containers_healthy 60 \
      synapticchat-staging-db \
      synapticchat-staging-redis \
      synapticchat-staging-s3; then
    log "ERROR: Infra services did not become healthy in time."
    "${COMPOSE[@]}" ps || true
    return 1
  fi
}

verify_staging_health() {
  local port="${1:-8081}"
  local health_url="${STAGING_HEALTH_URL:-http://127.0.0.1:${port}/api/health}"
  local deadline=$(( $(date +%s) + HEALTH_TIMEOUT_SEC ))

  log "Verifying staging health at ${health_url} (timeout ${HEALTH_TIMEOUT_SEC}s)..."
  while [ "$(date +%s)" -le "$deadline" ]; do
    if wait_for_containers_healthy 2 \
        synapticchat-staging-backend-1 \
        synapticchat-staging-backend-2 \
        synapticchat-staging-worker \
        synapticchat-staging-scheduler \
        synapticchat-staging-frontend; then
      local ok_count=0
      for _ in 1 2 3 4; do
        if curl -fsS --max-time 5 "$health_url" >/dev/null 2>&1; then
          ok_count=$((ok_count + 1))
        fi
      done
      if [ "$ok_count" -eq 4 ]; then
        curl -fsS --max-time 5 "$health_url"
        printf '\n'
        return 0
      fi
    fi
    sleep 2
  done

  log "ERROR: Staging health check failed."
  "${COMPOSE[@]}" ps || true
  return 1
}

apply_sha() {
  local sha="$1"
  local staging_port
  staging_port="$(read_env_value "STAGING_HTTP_PORT" "8081")"

  export STAGING_IMAGE_TAG="$sha"
  export STAGING_BACKEND_IMAGE="${STAGING_BACKEND_IMAGE:-$(read_env_value "STAGING_BACKEND_IMAGE" "ghcr.io/vtdhilip/forgechat-staging-backend")}"
  export STAGING_FRONTEND_IMAGE="${STAGING_FRONTEND_IMAGE:-$(read_env_value "STAGING_FRONTEND_IMAGE" "ghcr.io/vtdhilip/forgechat-staging-frontend")}"

  log "Step 1/4: Pulling SHA images (${sha})..."
  "${COMPOSE[@]}" pull "${PULL_SERVICES[@]}"

  wait_for_infra_healthy

  log "Step 2/4: Running advisory-locked migration once (${sha})..."
  "${COMPOSE[@]}" rm -f -s staging-migrate >/dev/null 2>&1 || true
  if ! "${COMPOSE[@]}" up --no-build --no-deps --exit-code-from staging-migrate staging-migrate; then
    log "ERROR: synapticchat-staging-migrate failed for ${sha}."
    return 1
  fi

  log "Step 3/4: Restarting API replicas, worker, and scheduler (${sha})..."
  "${COMPOSE[@]}" up -d --no-build --no-deps --remove-orphans "${BACKEND_WORKERS[@]}"

  if ! wait_for_containers_healthy "$HEALTH_TIMEOUT_SEC" \
      synapticchat-staging-backend-1 \
      synapticchat-staging-backend-2 \
      synapticchat-staging-worker \
      synapticchat-staging-scheduler; then
    log "ERROR: Backend/worker containers did not become healthy before frontend reload."
    "${COMPOSE[@]}" ps || true
    return 1
  fi

  # Recreate nginx after backends are healthy so upstream DNS resolves fresh container IPs
  log "Step 4/4: Recreating staging-frontend with fresh upstream IPs (${sha})..."
  "${COMPOSE[@]}" up -d --no-build --no-deps --force-recreate staging-frontend

  verify_staging_health "$staging_port"
}

auto_rollback() {
  local failed_sha="$1"
  local target_sha=""

  if [ -f "$LAST_HEALTHY_FILE" ]; then
    target_sha="$(tr -d '[:space:]' < "$LAST_HEALTHY_FILE" || true)"
  fi

  if [ -z "$target_sha" ] || [ "$target_sha" = "$failed_sha" ]; then
    log "WARNING: No distinct healthy SHA available to auto-rollback from ${failed_sha}."
    return 1
  fi

  log "AUTO-ROLLBACK: Restoring last healthy SHA ${target_sha}..."
  if apply_sha "$target_sha"; then
    printf '%s\n' "$target_sha" > "$CURRENT_SHA_FILE"
    log "AUTO-ROLLBACK SUCCEEDED: Staging restored to healthy SHA ${target_sha}."
    return 0
  fi

  log "CRITICAL: Auto-rollback to ${target_sha} also failed!"
  return 1
}

cmd_deploy() {
  local raw_sha="${1:-}"
  local defer_promote=0
  if [ "${2:-}" = "--defer-promote" ]; then
    defer_promote=1
  elif [ -n "${2:-}" ]; then
    die "Unknown option: ${2}"
  fi

  local sha
  sha="$(validate_sha "$raw_sha")"

  check_staging_safety
  acquire_lock
  resolve_compose_cmd
  check_disk_warning
  ghcr_login_if_configured
  seed_last_healthy_from_running

  log "Deploying staging SHA ${sha} (defer_promote=${defer_promote})..."
  if ! apply_sha "$sha"; then
    log "Deployment of ${sha} failed; attempting automatic rollback..."
    auto_rollback "$sha" || true
    exit 1
  fi

  printf '%s\n' "$sha" > "$CURRENT_SHA_FILE"
  if [ "$defer_promote" = "0" ]; then
    record_healthy_sha "$sha"
  else
    log "Local health passed for ${sha}; awaiting external smoke-test confirmation."
  fi

  "${COMPOSE[@]}" ps
  log "Staging deploy complete for SHA ${sha}."
}

cmd_confirm() {
  local sha
  sha="$(validate_sha "${1:-}")"
  check_staging_safety
  acquire_lock

  local current=""
  if [ -f "$CURRENT_SHA_FILE" ]; then
    current="$(tr -d '[:space:]' < "$CURRENT_SHA_FILE" || true)"
  fi
  if [ -n "$current" ] && [ "$current" != "$sha" ]; then
    die "Cannot confirm ${sha}: currently deployed SHA is '${current}'."
  fi
  record_healthy_sha "$sha"
}

cmd_rollback() {
  check_staging_safety
  acquire_lock
  resolve_compose_cmd
  ghcr_login_if_configured

  local current="" target="" prev=""
  [ -f "$CURRENT_SHA_FILE" ] && current="$(tr -d '[:space:]' < "$CURRENT_SHA_FILE" || true)"
  [ -f "$LAST_HEALTHY_FILE" ] && target="$(tr -d '[:space:]' < "$LAST_HEALTHY_FILE" || true)"
  [ -f "$PREV_HEALTHY_FILE" ] && prev="$(tr -d '[:space:]' < "$PREV_HEALTHY_FILE" || true)"

  if [ -z "$target" ] || [ "$target" = "$current" ]; then
    target="$prev"
  fi
  [ -n "$target" ] || die "No healthy SHA recorded to roll back to."
  target="$(validate_sha "$target")"

  log "Rolling back staging from '${current:-unknown}' to healthy SHA '${target}'..."
  apply_sha "$target" || die "Rollback to ${target} failed!"
  printf '%s\n' "$target" > "$CURRENT_SHA_FILE"
  printf '%s\n' "$target" > "$LAST_HEALTHY_FILE"
  "${COMPOSE[@]}" ps
  log "Rollback to ${target} succeeded."
}

cmd_status() {
  check_staging_safety
  resolve_compose_cmd
  log "current_sha=$(cat "$CURRENT_SHA_FILE" 2>/dev/null || echo none)"
  log "last_healthy_sha=$(cat "$LAST_HEALTHY_FILE" 2>/dev/null || echo none)"
  log "previous_healthy_sha=$(cat "$PREV_HEALTHY_FILE" 2>/dev/null || echo none)"
  "${COMPOSE[@]}" ps
}

ssh_dispatch() {
  local orig="${SSH_ORIGINAL_COMMAND:-}"
  if [ -z "$orig" ]; then
    die "No SSH command provided."
  fi
  if [[ ! "$orig" =~ ^[A-Za-z0-9_./\ :-]+$ ]]; then
    die "REFUSING: Disallowed characters in SSH command."
  fi

  read -r -a parts <<< "$orig"
  if [[ "${parts[0]:-}" == */deploy.sh || "${parts[0]:-}" == "deploy.sh" ]]; then
    parts=("${parts[@]:1}")
  fi

  local sub="${parts[0]:-}"
  case "$sub" in
    deploy)
      [ "${#parts[@]}" -eq 2 ] && { cmd_deploy "${parts[1]}"; return; }
      [ "${#parts[@]}" -eq 3 ] && [ "${parts[2]}" = "--defer-promote" ] && { cmd_deploy "${parts[1]}" "--defer-promote"; return; }
      die "Usage: deploy <sha> [--defer-promote]"
      ;;
    confirm)
      [ "${#parts[@]}" -eq 2 ] || die "Usage: confirm <sha>"
      cmd_confirm "${parts[1]}"
      ;;
    rollback)
      [ "${#parts[@]}" -eq 1 ] || die "Usage: rollback"
      cmd_rollback
      ;;
    status)
      [ "${#parts[@]}" -eq 1 ] || die "Usage: status"
      cmd_status
      ;;
    *)
      if [[ "$sub" =~ ^[0-9a-fA-F]{7,40}$ ]]; then
        [ "${#parts[@]}" -eq 1 ] && { cmd_deploy "$sub"; return; }
        [ "${#parts[@]}" -eq 2 ] && [ "${parts[1]}" = "--defer-promote" ] && { cmd_deploy "$sub" "--defer-promote"; return; }
      fi
      die "REFUSING: Unsupported command '${sub}'. Allowed: deploy <sha>, confirm <sha>, rollback, status."
      ;;
  esac
}

main() {
  local cmd="${1:-}"
  case "$cmd" in
    --ssh-dispatch)
      ssh_dispatch
      ;;
    deploy)
      shift
      cmd_deploy "$@"
      ;;
    confirm)
      shift
      cmd_confirm "$@"
      ;;
    rollback)
      shift
      cmd_rollback "$@"
      ;;
    status)
      shift
      cmd_status "$@"
      ;;
    *)
      if [[ "$cmd" =~ ^[0-9a-fA-F]{7,40}$ ]]; then
        cmd_deploy "$@"
      else
        die "Usage: deploy.sh {deploy <sha> [--defer-promote] | confirm <sha> | rollback | status | --ssh-dispatch}"
      fi
      ;;
  esac
}

main "$@"

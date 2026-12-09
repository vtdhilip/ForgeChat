#!/usr/bin/env bash
set -euo pipefail

# Unit & integration-simulation tests for scripts/staging/deploy.sh

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DEPLOY_SH="${REPO_ROOT}/scripts/staging/deploy.sh"

TMP_ROOT="$(mktemp -d)"
trap 'rm -rf "$TMP_ROOT"' EXIT

STAGING_DIR="${TMP_ROOT}/staging"
MOCK_BIN="${TMP_ROOT}/bin"
DOCKER_LOG="${TMP_ROOT}/docker_calls.log"
mkdir -p "$STAGING_DIR" "$MOCK_BIN"

cp "$DEPLOY_SH" "${STAGING_DIR}/deploy.sh"
chmod +x "${STAGING_DIR}/deploy.sh"
cp "${REPO_ROOT}/docker-compose.staging.yml" "${STAGING_DIR}/docker-compose.staging.yml"

cat > "${STAGING_DIR}/.env.staging" <<'EOF'
STAGING_HTTP_PORT=18081
DATABASE_URL=postgresql://staging:secret@staging-db:5432/synapticchat_staging
EOF

# Mock docker & curl
cat > "${MOCK_BIN}/docker" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
echo "docker $*" >> "${MOCK_DOCKER_LOG}"

if [ "${1:-}" = "compose" ]; then
  shift
  # Skip compose global flags (-p, -f, --env-file)
  while [ "$#" -gt 0 ]; do
    case "$1" in
      -p|-f|--env-file) shift 2 ;;
      *) break ;;
    esac
  done
  sub="${1:-}"
  if [ "$sub" = "up" ] && echo "$*" | grep -q "staging-migrate"; then
    if [ -n "${MOCK_FAIL_MIGRATE_SHA:-}" ] && [ "${STAGING_IMAGE_TAG:-}" = "${MOCK_FAIL_MIGRATE_SHA}" ]; then
      echo "simulated migration failure for ${STAGING_IMAGE_TAG}" >&2
      exit 1
    fi
  fi
  exit 0
fi

if [ "${1:-}" = "inspect" ]; then
  fmt="${3:-}"
  target="${4:-}"
  if [ "$fmt" = "{{.Config.Image}}" ]; then
    echo "ghcr.io/vtdhilip/forgechat-staging-backend:${MOCK_RUNNING_TAG:-latest}"
    exit 0
  fi
  if echo "$fmt" | grep -q "Health"; then
    echo "healthy"
    exit 0
  fi
  echo "running"
  exit 0
fi

exit 0
EOF
chmod +x "${MOCK_BIN}/docker"

cat > "${MOCK_BIN}/curl" <<'EOF'
#!/usr/bin/env bash
if [ -n "${MOCK_FAIL_HEALTH_FILE:-}" ] && [ -f "${MOCK_FAIL_HEALTH_FILE}" ]; then
  exit 22
fi
exit 0
EOF
chmod +x "${MOCK_BIN}/curl"

export PATH="${MOCK_BIN}:${PATH}"
export MOCK_DOCKER_LOG="$DOCKER_LOG"
export STAGING_DIR
export STAGING_HEALTH_TIMEOUT_SEC=2

assert_eq() {
  local expected="$1" actual="$2" msg="$3"
  if [ "$expected" != "$actual" ]; then
    echo "ASSERT FAILED (${msg}): expected='${expected}' actual='${actual}'" >&2
    exit 1
  fi
}

echo "Test 1: Reject invalid SHA & SSH injection attempts"
if "${STAGING_DIR}/deploy.sh" deploy "not-a-sha" >/dev/null 2>&1; then
  echo "Expected invalid SHA to fail" >&2; exit 1
fi
if SSH_ORIGINAL_COMMAND="deploy deadbeef; rm -rf /" "${STAGING_DIR}/deploy.sh" --ssh-dispatch >/dev/null 2>&1; then
  echo "Expected SSH command injection to be rejected" >&2; exit 1
fi
if SSH_ORIGINAL_COMMAND="cat /etc/shadow" "${STAGING_DIR}/deploy.sh" --ssh-dispatch >/dev/null 2>&1; then
  echo "Expected arbitrary SSH command to be rejected" >&2; exit 1
fi

echo "Test 2: Refuse production DB references in .env.staging"
cp "${STAGING_DIR}/.env.staging" "${STAGING_DIR}/.env.staging.bak"
echo "DATABASE_URL=postgresql://postgres:forgechat@synapticchat-db:5432/postgres" > "${STAGING_DIR}/.env.staging"
if "${STAGING_DIR}/deploy.sh" deploy "1111111" >/dev/null 2>&1; then
  echo "Expected production DB URL to be refused" >&2; exit 1
fi
mv "${STAGING_DIR}/.env.staging.bak" "${STAGING_DIR}/.env.staging"

echo "Test 3: Normal deploy records last_healthy_sha and runs pull -> migrate -> restart"
"${STAGING_DIR}/deploy.sh" deploy "aaaaaaa" >/dev/null
assert_eq "aaaaaaa" "$(cat "${STAGING_DIR}/.deploy_state/last_healthy_sha")" "last_healthy_sha after deploy 1"
assert_eq "aaaaaaa" "$(cat "${STAGING_DIR}/.deploy_state/current_sha")" "current_sha after deploy 1"

echo "Test 4: --defer-promote holds last_healthy_sha until confirm"
SSH_ORIGINAL_COMMAND="/root/apps/SynapticChat-staging/deploy.sh deploy bbbbbbb --defer-promote" \
  "${STAGING_DIR}/deploy.sh" --ssh-dispatch >/dev/null
assert_eq "aaaaaaa" "$(cat "${STAGING_DIR}/.deploy_state/last_healthy_sha")" "last_healthy_sha held during defer-promote"
assert_eq "bbbbbbb" "$(cat "${STAGING_DIR}/.deploy_state/current_sha")" "current_sha updated during defer-promote"

SSH_ORIGINAL_COMMAND="confirm bbbbbbb" "${STAGING_DIR}/deploy.sh" --ssh-dispatch >/dev/null
assert_eq "bbbbbbb" "$(cat "${STAGING_DIR}/.deploy_state/last_healthy_sha")" "last_healthy_sha promoted on confirm"
assert_eq "aaaaaaa" "$(cat "${STAGING_DIR}/.deploy_state/previous_healthy_sha")" "previous_healthy_sha saved"

echo "Test 5: Automatic rollback when migration fails for new SHA"
export MOCK_FAIL_MIGRATE_SHA="ccccccc"
if "${STAGING_DIR}/deploy.sh" deploy "ccccccc" >/dev/null 2>&1; then
  echo "Expected deploy of ccccccc to fail when migrate fails" >&2; exit 1
fi
unset MOCK_FAIL_MIGRATE_SHA
assert_eq "bbbbbbb" "$(cat "${STAGING_DIR}/.deploy_state/current_sha")" "current_sha restored by auto-rollback"
assert_eq "bbbbbbb" "$(cat "${STAGING_DIR}/.deploy_state/last_healthy_sha")" "last_healthy_sha preserved"

echo "Test 6: Explicit rollback after --defer-promote (simulating smoke test failure)"
"${STAGING_DIR}/deploy.sh" deploy "ddddddd" --defer-promote >/dev/null
assert_eq "ddddddd" "$(cat "${STAGING_DIR}/.deploy_state/current_sha")" "current_sha at ddddddd"
assert_eq "bbbbbbb" "$(cat "${STAGING_DIR}/.deploy_state/last_healthy_sha")" "last_healthy_sha still bbbbbbb"
SSH_ORIGINAL_COMMAND="rollback" "${STAGING_DIR}/deploy.sh" --ssh-dispatch >/dev/null
assert_eq "bbbbbbb" "$(cat "${STAGING_DIR}/.deploy_state/current_sha")" "current_sha rolled back to bbbbbbb"

echo "Test 7: status subcommand succeeds"
SSH_ORIGINAL_COMMAND="status" "${STAGING_DIR}/deploy.sh" --ssh-dispatch >/dev/null

echo "Test 8: run_vps_deploy.sh fails closed when STAGING_VPS_HOST_KEY is missing"
if VPS_HOST="50.6.44.53" VPS_SSH_KEY="dummy" VPS_HOST_KEY="" \
    bash "${REPO_ROOT}/.github/scripts/run_vps_deploy.sh" "status" >/dev/null 2>&1; then
  echo "Expected run_vps_deploy.sh to fail closed without VPS_HOST_KEY" >&2; exit 1
fi

echo "Test 9: PLACEHOLDER values in .env.staging are refused"
cp "${STAGING_DIR}/.env.staging" "${STAGING_DIR}/.env.staging.bak"
echo "JWT_SECRET=CHANGE_ME_GENERATE_64_HEX" >> "${STAGING_DIR}/.env.staging"
if "${STAGING_DIR}/deploy.sh" deploy "eeeeeee" >/dev/null 2>&1; then
  echo "Expected CHANGE_ME placeholder to be refused" >&2; exit 1
fi
mv "${STAGING_DIR}/.env.staging.bak" "${STAGING_DIR}/.env.staging"

echo "All deploy.sh tests PASSED."

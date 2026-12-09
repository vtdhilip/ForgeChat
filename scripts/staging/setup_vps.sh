#!/usr/bin/env bash
set -euo pipefail

# One-time bootstrap script to run ON the staging VPS (50.6.44.53)
# Prepares /root/apps/SynapticChat-staging for immutable GHCR SHA deployments
# via `deploy.sh` (the only command the CI pipeline may run).
#
# Optional env vars:
#   STAGING_DIR       Default: /root/apps/SynapticChat-staging
#   CI_SSH_PUBKEY     If set, installs a forced-command restricted entry in authorized_keys
#   GHCR_USERNAME     Optional GitHub username if GHCR packages are private
#   GHCR_TOKEN        Optional GitHub PAT (read:packages) if GHCR packages are private

STAGING_DIR="${STAGING_DIR:-/root/apps/SynapticChat-staging}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

echo "==> Bootstrapping staging directory at ${STAGING_DIR}..."
mkdir -p "${STAGING_DIR}" "${STAGING_DIR}/.deploy_state"
chmod 700 "${STAGING_DIR}/.deploy_state"

cp "${REPO_ROOT}/scripts/staging/deploy.sh" "${STAGING_DIR}/deploy.sh"
chmod 750 "${STAGING_DIR}/deploy.sh"

cp "${REPO_ROOT}/docker-compose.staging.yml" "${STAGING_DIR}/docker-compose.staging.yml"

if [ ! -f "${STAGING_DIR}/.env.staging" ]; then
  cp "${REPO_ROOT}/.env.staging.example" "${STAGING_DIR}/.env.staging"
  chmod 600 "${STAGING_DIR}/.env.staging"
  echo "CREATED ${STAGING_DIR}/.env.staging — edit CHANGE_ME values before first deploy!"
else
  echo "Keeping existing ${STAGING_DIR}/.env.staging"
fi

if [ -n "${GHCR_USERNAME:-}" ] && [ -n "${GHCR_TOKEN:-}" ]; then
  if [[ "$GHCR_USERNAME" == *$'\n'* || "$GHCR_TOKEN" == *$'\n'* ]]; then
    echo "ERROR: GHCR credentials must not contain newlines." >&2
    exit 1
  fi
  umask 077
  printf 'GHCR_USERNAME=%s\nGHCR_TOKEN=%s\n' "$GHCR_USERNAME" "$GHCR_TOKEN" > "${STAGING_DIR}/.ghcr_env"
  chmod 600 "${STAGING_DIR}/.ghcr_env"
  echo "Configured ${STAGING_DIR}/.ghcr_env"
fi

if [ -n "${CI_SSH_PUBKEY:-}" ]; then
  PUBKEY_CLEAN="$(printf '%s' "$CI_SSH_PUBKEY" | tr -d '\r')"
  if [[ "$PUBKEY_CLEAN" == *$'\n'* ]] || [[ ! "$PUBKEY_CLEAN" =~ ^(ssh-(ed25519|rsa)|ecdsa-sha2-nistp(256|384|521))[[:space:]]+[A-Za-z0-9+/=]+([[:space:]]+[^[:cntrl:]]*)?$ ]]; then
    echo "ERROR: CI_SSH_PUBKEY must be a single valid OpenSSH public key line without options or control characters." >&2
    exit 1
  fi

  mkdir -p /root/.ssh
  chmod 700 /root/.ssh
  touch /root/.ssh/authorized_keys
  chmod 600 /root/.ssh/authorized_keys

  FORCED_LINE="command=\"${STAGING_DIR}/deploy.sh --ssh-dispatch\",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty,no-user-rc ${PUBKEY_CLEAN}"
  KEY_BODY="$(printf '%s' "$PUBKEY_CLEAN" | awk '{print $2}')"

  # Replace any existing entry for this exact key body so an unrestricted key cannot persist
  TMP_KEYS="$(mktemp /root/.ssh/authorized_keys.XXXXXX)"
  chmod 600 "$TMP_KEYS"
  grep -vF "$KEY_BODY" /root/.ssh/authorized_keys > "$TMP_KEYS" || true
  printf '%s\n' "$FORCED_LINE" >> "$TMP_KEYS"
  mv "$TMP_KEYS" /root/.ssh/authorized_keys
  echo "Installed forced-command restricted CI SSH key in /root/.ssh/authorized_keys"
fi

echo "==> Staging VPS bootstrap complete."
echo "Next: verify ${STAGING_DIR}/.env.staging has real secrets & @staging-db:, then run:"
echo "  ${STAGING_DIR}/deploy.sh status"

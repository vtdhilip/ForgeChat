#!/usr/bin/env bash
set -euo pipefail

# Shared SSH wrapper used by GitHub Actions to invoke deploy.sh on the staging VPS.
# Usage: run_vps_deploy.sh "<deploy.sh subcommand and args>"

REMOTE_ARGS="${1:?Usage: run_vps_deploy.sh <deploy-command>}"
VPS_HOST="${VPS_HOST:?VPS_HOST is required}"
VPS_USER="${VPS_USER:-root}"
VPS_SSH_KEY="${VPS_SSH_KEY:-}"
VPS_HOST_KEY="${VPS_HOST_KEY:-}"
STAGING_DIR="${STAGING_DIR:-/root/apps/SynapticChat-staging}"

if [ -z "$VPS_SSH_KEY" ]; then
  echo "::error::Secret STAGING_SSH_KEY is not configured in GitHub secrets." >&2
  exit 1
fi

if [ -z "$VPS_HOST_KEY" ]; then
  echo "::error::Variable STAGING_VPS_HOST_KEY is not configured. Run 'ssh-keyscan -H ${VPS_HOST}' and store it in GitHub environment/repository variables." >&2
  exit 1
fi

umask 077
WORK_DIR="$(mktemp -d "${RUNNER_TEMP:-/tmp}/synapticchat-ssh.XXXXXX")"
KEY_FILE="${WORK_DIR}/staging_deploy_key"
KNOWN_HOSTS="${WORK_DIR}/known_hosts"
trap 'rm -rf "$WORK_DIR"' EXIT

printf '%s\n' "$VPS_SSH_KEY" > "$KEY_FILE"
printf '%s\n' "$VPS_HOST_KEY" > "$KNOWN_HOSTS"
chmod 600 "$KEY_FILE" "$KNOWN_HOSTS"

ssh -i "$KEY_FILE" -o UserKnownHostsFile="$KNOWN_HOSTS" -o StrictHostKeyChecking=yes -o BatchMode=yes \
  "${VPS_USER}@${VPS_HOST}" "${STAGING_DIR}/deploy.sh ${REMOTE_ARGS}"

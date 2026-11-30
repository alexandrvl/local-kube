#!/usr/bin/env bash
# ==============================================================================
# Delete the Entra ID resource app and client app created by setup-azure-entra.sh.
#
# Finds apps by display name in the tenant. Nothing is read from or written
# to disk. Optional RESOURCE_APP_ID and CLIENT_APP_ID env vars are also deleted
# when set. App deletion removes the enterprise app, role assignments, and secrets.
# ==============================================================================

set -euo pipefail

API_NAME="${RESOURCE_APP_NAME:-Physical Trading API}"
CLIENT_NAME="${CLIENT_APP_NAME:-Client - Acme Corp}"

run_az() {
  if command -v timeout >/dev/null 2>&1; then
    timeout --foreground 180 az "$@"
  else
    az "$@"
  fi
}

odata_eq() {
  local value=$1
  value=${value//\'/\'\'}
  printf "%s" "$value"
}

if ! run_az account show >/dev/null; then
  echo "Error: Not logged in to Azure CLI. Run 'az login' and try again." >&2
  exit 1
fi

RESOURCE_APP_ID="${RESOURCE_APP_ID:-}"
CLIENT_APP_ID="${CLIENT_APP_ID:-}"

collect_ids() {
  local name=$1
  local known=$2
  {
    if [[ -n "${known}" ]]; then
      printf '%s\n' "${known}"
    fi
    run_az ad app list \
      --filter "displayName eq '$(odata_eq "${name}")'" \
      --query "[].appId" -o tsv
  } | awk 'NF && !seen[$0]++'
}

mapfile -t CLIENT_IDS < <(collect_ids "${CLIENT_NAME}" "${CLIENT_APP_ID}")
mapfile -t RESOURCE_IDS < <(collect_ids "${API_NAME}" "${RESOURCE_APP_ID}")

if [[ ${#CLIENT_IDS[@]} -eq 0 && ${#RESOURCE_IDS[@]} -eq 0 ]]; then
  echo "Nothing to delete. No client or resource app matched."
  exit 0
fi

echo "=============================================================================="
echo " Deleting Entra ID apps:"
for id in "${CLIENT_IDS[@]}"; do
  [[ -n "${id}" ]] && echo " - Client application:   ${id}"
done
for id in "${RESOURCE_IDS[@]}"; do
  [[ -n "${id}" ]] && echo " - Resource application: ${id}"
done
echo "=============================================================================="

delete_app() {
  local label=$1
  local app_id=$2
  [[ -z "${app_id}" ]] && return 0
  echo "==> Deleting ${label} (${app_id})..."
  if run_az ad app show --id "${app_id}" --query appId -o tsv >/dev/null 2>&1; then
    # Remove the enterprise app first so a later setup does not attach to it
    # while Graph is still soft-deleting the registration.
    if run_az ad sp show --id "${app_id}" --query id -o tsv >/dev/null 2>&1; then
      run_az ad sp delete --id "${app_id}"
    fi
    run_az ad app delete --id "${app_id}"
    echo "    Deleted ${label}: ${app_id}"
  else
    echo "    ${label} ${app_id} is already gone."
  fi
}

for id in "${CLIENT_IDS[@]}"; do
  delete_app "client app" "${id}"
done
for id in "${RESOURCE_IDS[@]}"; do
  delete_app "resource app" "${id}"
done

echo ""
echo "=============================================================================="
echo " Teardown finished."
echo "=============================================================================="

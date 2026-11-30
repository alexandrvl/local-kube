#!/usr/bin/env bash
# ==============================================================================
# Setup Azure Entra ID client credentials for the KrakenD gateway demo.
#
# Idempotent: re-runs reuse an exact display-name match and only create what
# is missing. Nothing is written to disk. Ids and the client secret are
# printed at the end. This shell has no storage.
#
# Do not call `az ad app permission admin-consent`. That command POSTs to the
# legacy portal API (main.iam.ad.ext.azure.com) and blocks until Azure CLI can
# mint a token for that first-party app. In Cloud Shell and on a headless
# session the prompt is easy to miss, and this script used to hide it with
# `>/dev/null`, so the run sat forever on "granting Admin Consent".
# Application permissions are granted with Microsoft Graph appRoleAssignments,
# which returns as soon as Graph accepts the assignment.
# ==============================================================================

set -euo pipefail

API_NAME="${RESOURCE_APP_NAME:-Physical Trading API}"
CLIENT_NAME="${CLIENT_APP_NAME:-Client - Acme Corp}"
ROLE_VALUE="${ROLE_VALUE:-TimeSeries.ReadWrite}"
ROLE_DISPLAY_NAME="${ROLE_DISPLAY_NAME:-Time Series Read and Write}"

run_az() {
  if command -v timeout >/dev/null 2>&1; then
    timeout --foreground 120 az "$@"
  else
    az "$@"
  fi
}

odata_eq() {
  local value=$1
  value=${value//\'/\'\'}
  printf "%s" "$value"
}

echo "==> 1. Verifying Azure authentication..."
if ! run_az account show >/dev/null; then
  echo "Error: Not logged in to Azure CLI. Run 'az login' and try again." >&2
  exit 1
fi

TENANT_ID=$(run_az account show --query tenantId -o tsv)
API_ID="${RESOURCE_APP_ID:-}"
CLIENT_ID="${CLIENT_APP_ID:-}"
ROLE_ID=""
CLIENT_SECRET=""

echo "    Tenant ID: ${TENANT_ID}"

app_exists() {
  local app_id=$1
  [[ -n "${app_id}" ]] && run_az ad app show --id "${app_id}" --query appId -o tsv >/dev/null 2>&1
}

find_app_id() {
  local name=$1
  run_az ad app list \
    --filter "displayName eq '$(odata_eq "${name}")'" \
    --query "[0].appId" -o tsv
}

echo "==> 2. Resolving Resource API application ('${API_NAME}')..."
if ! app_exists "${API_ID}"; then
  API_ID=$(find_app_id "${API_NAME}")
fi
if [[ -z "${API_ID}" || "${API_ID}" == "None" ]]; then
  echo "    Creating resource application..."
  API_ID=$(run_az ad app create \
    --display-name "${API_NAME}" \
    --sign-in-audience AzureADMyOrg \
    --requested-access-token-version 2 \
    --query appId -o tsv)
  echo "    Created resource app: ${API_ID}"
else
  echo "    Using resource app: ${API_ID}"
  TOKEN_VER=$(run_az ad app show --id "${API_ID}" --query "api.requestedAccessTokenVersion" -o tsv || true)
  if [[ "${TOKEN_VER}" != "2" ]]; then
    run_az ad app update --id "${API_ID}" --set api.requestedAccessTokenVersion=2 >/dev/null
  fi
fi

echo "==> 3. Setting Application ID URI to api://${API_ID}..."
CURRENT_URI=$(run_az ad app show --id "${API_ID}" --query "identifierUris[0]" -o tsv)
if [[ "${CURRENT_URI}" != "api://${API_ID}" ]]; then
  run_az ad app update --id "${API_ID}" --identifier-uris "api://${API_ID}" >/dev/null
fi

echo "==> 4. Ensuring app role '${ROLE_VALUE}'..."
FOUND_ROLE=$(run_az ad app show --id "${API_ID}" --query "appRoles[?value=='${ROLE_VALUE}' && isEnabled].id | [0]" -o tsv || true)
if [[ -n "${FOUND_ROLE}" && "${FOUND_ROLE}" != "None" ]]; then
  ROLE_ID="${FOUND_ROLE}"
  echo "    Using app role: ${ROLE_ID}"
else
  if command -v uuidgen >/dev/null 2>&1; then
    ROLE_ID=$(uuidgen | tr '[:upper:]' '[:lower:]')
  else
    ROLE_ID=$(python3 -c "import uuid; print(str(uuid.uuid4()))")
  fi
  echo "    Creating app role ${ROLE_ID}..."
  ROLE_JSON=$(
    cat <<JSON
[
  {
    "id": "${ROLE_ID}",
    "allowedMemberTypes": ["Application"],
    "description": "Allows daemon client to read and write time series data",
    "displayName": "${ROLE_DISPLAY_NAME}",
    "isEnabled": true,
    "value": "${ROLE_VALUE}"
  }
]
JSON
  )
  run_az ad app update --id "${API_ID}" --app-roles "${ROLE_JSON}" >/dev/null
fi

wait_for_role() {
  local i role
  for i in 1 2 3 4 5 6 7 8 9 10 11 12; do
    role=$(run_az ad app show --id "${API_ID}" --query "appRoles[?id=='${ROLE_ID}'].id | [0]" -o tsv || true)
    if [[ "${role}" == "${ROLE_ID}" ]]; then
      return 0
    fi
    sleep 5
  done
  echo "Error: App role ${ROLE_ID} was not visible on ${API_ID} after 60s." >&2
  return 1
}
wait_for_role

ensure_sp() {
  local app_id=$1
  local i
  if run_az ad sp show --id "${app_id}" --query id -o tsv >/dev/null 2>&1; then
    return 0
  fi
  run_az ad sp create --id "${app_id}" >/dev/null
  for i in 1 2 3 4 5 6 7 8 9 10 11 12; do
    if run_az ad sp show --id "${app_id}" --query id -o tsv >/dev/null 2>&1; then
      return 0
    fi
    sleep 5
  done
  echo "Error: Service principal for ${app_id} was not readable after 60s." >&2
  return 1
}

echo "==> 5. Ensuring service principal for the resource API..."
ensure_sp "${API_ID}"

echo "==> 6. Resolving client application ('${CLIENT_NAME}')..."
if ! app_exists "${CLIENT_ID}"; then
  CLIENT_ID=$(find_app_id "${CLIENT_NAME}")
fi
if [[ -z "${CLIENT_ID}" || "${CLIENT_ID}" == "None" ]]; then
  echo "    Creating client application..."
  CLIENT_ID=$(run_az ad app create \
    --display-name "${CLIENT_NAME}" \
    --sign-in-audience AzureADMyOrg \
    --query appId -o tsv)
  echo "    Created client app: ${CLIENT_ID}"
else
  echo "    Using client app: ${CLIENT_ID}"
fi

echo "==> 7. Ensuring service principal for the client..."
ensure_sp "${CLIENT_ID}"

echo "==> 8. Generating a client secret..."
CLIENT_SECRET=$(run_az ad app credential reset \
  --id "${CLIENT_ID}" \
  --append \
  --display-name "KrakenDClientSecret" \
  --query password -o tsv)

echo "==> 9. Recording the application permission on the client..."
EXISTING_PERM=$(run_az ad app show --id "${CLIENT_ID}" \
  --query "requiredResourceAccess[?resourceAppId=='${API_ID}']" \
  -o json || true)
if ! printf '%s' "${EXISTING_PERM}" | grep -q "${ROLE_ID}"; then
  run_az ad app permission add \
    --id "${CLIENT_ID}" \
    --api "${API_ID}" \
    --api-permissions "${ROLE_ID}=Role" >/dev/null
fi

echo "==> 10. Granting the app role through Microsoft Graph..."
CLIENT_SP=$(run_az ad sp show --id "${CLIENT_ID}" --query id -o tsv)
RESOURCE_SP=$(run_az ad sp show --id "${API_ID}" --query id -o tsv)

grant_app_role() {
  local i assigned err body
  body="{\"principalId\":\"${CLIENT_SP}\",\"resourceId\":\"${RESOURCE_SP}\",\"appRoleId\":\"${ROLE_ID}\"}"
  for i in 1 2 3 4 5 6 7 8 9 10 11 12; do
    assigned=$(run_az rest --method GET \
      --uri "https://graph.microsoft.com/v1.0/servicePrincipals/${CLIENT_SP}/appRoleAssignments" \
      --query "value[?appRoleId=='${ROLE_ID}' && resourceId=='${RESOURCE_SP}'].id | [0]" \
      -o tsv || true)
    if [[ -n "${assigned}" && "${assigned}" != "None" ]]; then
      echo "    App role assignment already present."
      return 0
    fi
    if err=$(run_az rest --method POST \
      --uri "https://graph.microsoft.com/v1.0/servicePrincipals/${CLIENT_SP}/appRoleAssignments" \
      --body "${body}" 2>&1); then
      echo "    Granted ${ROLE_VALUE} to the client service principal."
      return 0
    fi
    if printf '%s' "${err}" | grep -Eq 'Authorization_RequestDenied|Insufficient privileges|AuthorizationFailed'; then
      printf '%s\n' "${err}" >&2
      echo "Error: this account cannot assign app roles. Need Application Administrator or AppRoleAssignment.ReadWrite.All." >&2
      return 1
    fi
    echo "    Graph has not published the role yet (attempt ${i}/12). Waiting..."
    sleep 5
  done
  echo "Error: Could not assign app role ${ROLE_ID}. The signed-in account needs AppRoleAssignment.ReadWrite.All or Application Administrator." >&2
  return 1
}
grant_app_role

echo ""
echo "=============================================================================="
echo " Azure Entra ID setup finished"
echo "=============================================================================="
echo " Tenant ID:         ${TENANT_ID}"
echo " Resource App ID:   ${API_ID}"
echo " App ID URI:        api://${API_ID}"
echo " Client App ID:     ${CLIENT_ID}"
echo " Client Secret:     ${CLIENT_SECRET}"
echo " Assigned App Role: ${ROLE_VALUE}"
echo " Scope:             api://${API_ID}/.default"
echo "=============================================================================="
echo ""
echo "==> Requesting a client-credentials token..."
TOKEN_OK=0
for _try in 1 2 3 4 5 6; do
  TOKEN_RESPONSE=$(curl --silent --show-error --max-time 30 \
    -X POST "https://login.microsoftonline.com/${TENANT_ID}/oauth2/v2.0/token" \
    -H "Content-Type: application/x-www-form-urlencoded" \
    --data-urlencode "client_id=${CLIENT_ID}" \
    --data-urlencode "client_secret=${CLIENT_SECRET}" \
    --data-urlencode "scope=api://${API_ID}/.default" \
    --data-urlencode "grant_type=client_credentials" || true)
  if printf '%s' "${TOKEN_RESPONSE}" | grep -q '"access_token"'; then
    TOKEN_OK=1
    break
  fi
  echo "    Token not ready yet (attempt ${_try}/6). Entra ID can lag a few seconds after the role grant."
  sleep 5
done

if [[ "${TOKEN_OK}" -eq 1 ]]; then
  echo " SUCCESS. Access token acquired."
  if command -v jq >/dev/null 2>&1; then
    echo " Token lifetime: $(printf '%s' "${TOKEN_RESPONSE}" | jq -r .expires_in) seconds"
    payload=$(printf '%s' "${TOKEN_RESPONSE}" | jq -r '.access_token' | awk -F. '{print $2}' | tr '_-' '/+')
    padded="${payload}"
    while (( ${#padded} % 4 )); do
      padded="${padded}="
    done
    roles=$(printf '%s' "${padded}" | base64 -d 2>/dev/null | jq -c '.roles' 2>/dev/null || true)
    if [[ -n "${roles}" && "${roles}" != "null" ]]; then
      echo " roles claim: ${roles}"
    fi
  fi
else
  echo " Warning: token request did not return an access token:" >&2
  printf '%s\n' "${TOKEN_RESPONSE}" >&2
  exit 1
fi
echo "=============================================================================="

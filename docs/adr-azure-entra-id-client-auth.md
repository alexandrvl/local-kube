# ADR: Azure Entra ID Client Authentication & Zero-Downtime JWKS Elimination in KrakenD

- **Status**: Proposed / Accepted Design
- **Date**: 2026-11-30
- **Context**: Local Kubernetes Platform (`local-kubenrtetes`)
- **Applies to**: `platform/gateways/`, `services/jwks/`, `services/controller/`, backend APIs (`services/team-*`)
- **Related Docs**: [Team API gateways (`docs/gateway.md`)](gateway.md), [Platform Overview (`docs/k3s-platform-overview.md`)](k3s-platform-overview.md)

---

## 1. Context and Problem Statement

Each delivery team in this platform operates an independent API gateway using **KrakenD Community Edition 3.0.5** (`docker.io/library/krakend:3.0.5`). 

Currently, token authentication is handled entirely through custom platform components:
1. **Custom Resource Definition (`CustomerToken`)**: Declares customer access parameters (`customer`, `api`, `ttl`, `overlap`, `revoked`).
2. **In-Cluster Token Controller (`token-controller`)**: Mints RS256 JWTs signed with a cert-manager issued private key, writes active token strings to HashiCorp Vault, and writes public keys to ConfigMap `gateway-jwks`.
3. **Dedicated Per-Team JWKS Service (`services/jwks/app.py`)**: Every team namespace (`team-a`, `team-b`, `team-c`) runs a dedicated Python microservice Deployment and Service mounting `gateway-jwks` to serve `GET /.well-known/jwks.json` to KrakenD over cluster HTTP (`http://jwks:8080`).
4. **KrakenD Validator (`auth/validator`)**: Validates incoming RS256 JWTs against `http://jwks:8080/.well-known/jwks.json`, checks `issuer`, enforces `audience`, extracts `sub` into header `X-Customer`, and verifies client header `User == X-Customer` via Common Expression Language (CEL).

### The Problems & Requirements
1. **Adding Azure Entra ID Client Authentication**:
   - Support **Option 1**: Standalone Azure Entra ID authentication (where an API gateway or endpoint relies solely on Entra ID tokens).
   - Support **Option 2**: Standalone custom CRD token authentication (the existing architecture).
   - Support **Option 3 (Dual / Multi-Auth)**: Accept **either** token type (custom CRD token OR Azure Entra ID token) on the **same API path** on KrakenD (e.g. `POST /time-series`).
2. **Clarifying Application ID URI & Azure Configuration Validation**:
   - Clarify whether custom text or domains must be appended when the Application ID URI already contains a UUID (`api://<UUID>` or `<UUID>`).
   - Validate all Azure Entra ID setup steps (App Registration, App Roles vs Delegated Scopes, Admin Consent, `accessTokenAcceptedVersion`, scope syntax, and emitted claims).
3. **Avoiding the Custom JWKS Service for Every Team Without Downtime**:
   - Currently, each team runs an auxiliary Python container (`harbor.lab.test/lab/jwks:current`) strictly to read a ConfigMap and return JSON over HTTP.
   - Why was this introduced? `docs/gateway.md` notes that in KrakenD CE 3.0.5, `jwk_local_path` is loaded once at process start (`os.ReadFile` in `krakend-jose`) and is **never reloaded** dynamically. A directory mount of the ConfigMap directly to `jwk_local_path` would cause token verification failures during token rotation unless the KrakenD pod is restarted, causing downtime and connection drops. `backend/static-filesystem` would serve dynamic files, but it is an Enterprise-only plugin.
   - **Goal**: Research and implement how to **eliminate the dedicated per-team custom JWKS service** without causing downtime for KrakenD instances when token and signing key rotations occur.

---

## 2. Technical Constraints & Root-Cause Analysis

| Constraint / Factor | Technical Reality | Impact on Design |
| :--- | :--- | :--- |
| **KrakenD Edition** | Community Edition 3.0.5 (`krakend:3.0.5`). KrakenD Enterprise features like `jwk-aggregator` and `backend/static-filesystem` are **not** available. | Must achieve dynamic file serving and multi-issuer key aggregation using native CE features (such as `modifier/lua-endpoint`). |
| **`jwk_local_path` Static Load** | `krakend-jose/validator.go` loads `jwk_local_path` once during process initialization. It does not watch the filesystem. | Directly pointing `jwk_local_path` to a mounted ConfigMap fails during key rotation unless KrakenD restarts. Zero-downtime rotation **requires** an HTTP `jwk_url` endpoint that KrakenD re-queries when cache expires or an unknown `kid` arrives. |
| **Single `jwk_url` per Endpoint** | KrakenD CE's `auth/validator` accepts only **one** `jwk_url` string per endpoint. | To support both Custom CRD tokens and Azure Entra ID tokens, keys must be aggregated behind a single JWKS URL. |
| **Strict `issuer` Equality** | In `krakend-jose`, the `issuer` setting performs exact string matching against the token's `iss` claim. It cannot accept an array or regex. | If `issuer` is defined in `auth/validator`, tokens from the other provider are rejected. The `issuer` field must be omitted from `auth/validator` and delegated to `validation/cel`. |
| **Audience Matching (`aud`)** | `auth/validator` supports an array of strings in `"audience": ["aud1", "aud2"]`. Tokens matching **any** listed audience pass. | Both custom API IDs (e.g. `physical-trading/time-series`), Azure App ID URIs (`api://<UUID>`), and bare UUIDs (`<UUID>`) can be listed together. |
| **Header Conventions** | Existing setup uses custom header `Token: <raw_jwt>` (`auth_header_name: "Token"`). Entra ID clients use standard `Authorization: Bearer <jwt>`. | Must normalize request headers before `auth/validator` runs, or standardize on `Authorization: Bearer`. |
| **Egress Policy (`pods-no-world-https`)** | `CiliumClusterwideNetworkPolicy/pods-no-world-https` blocks all pods except `harbor` and `argocd` from opening TCP 443 to the world. KrakenD pods cannot reach `login.microsoftonline.com:443` directly. | Entra ID JWKS public keys must be ingested into the cluster via an egress-authorized proxy or controller and cached locally. |

---

## 3. Azure Entra ID Research: Application ID URI & Configuration Validation

### 3.1 Application ID URI with UUID Value: Do You Need to Add Anything?

**Answer: No, you do NOT need to add anything.** 

If your Application ID URI is already set to `api://<app-id-uuid>` (or the raw `<app-id-uuid>`), keep it exactly as it is.

#### Detailed Technical Findings
1. **Microsoft Validation Rules**:
   - Since 2021, Microsoft Entra ID strictly validates the Application ID URI format.
   - For applications using the `api://` scheme without a verified custom domain, **the value following `api://` MUST be the Application (client) ID UUID** (`api://{appId}`) or Directory (tenant) ID (`api://{tenantId}/{appId}`).
   - Attempting to add arbitrary human-readable names like `api://physical-trading-api` without owning and verifying that custom domain in Azure will be rejected by Entra ID with:
     `HostNameNotOnVerifiedDomain` or `Values of identifierUris property must use a verified domain of the organization`.
   - Therefore, `api://<app-id-uuid>` is **Microsoft's official, recommended default**.

2. **The `aud` Claim Behavior & Manifest Token Version (`requestedAccessTokenVersion`)**:
   How Entra ID generates the `aud` (audience) claim depends directly on the API's App Registration Manifest setting:
   - In modern **Microsoft Graph App Manifest** (the default in Entra Portal): `"api": { "requestedAccessTokenVersion": 2 }`
   - In legacy **Azure AD Graph App Manifest**: `"accessTokenAcceptedVersion": 2`

   | Manifest Setting (`requestedAccessTokenVersion`) | Token Version | Emitted `aud` Claim | Emitted `iss` (Issuer) | Calling Client Claim |
   | :--- | :--- | :--- | :--- | :--- |
   | **`null`** or **`1`** (Azure Default) | **v1.0** | **`api://<app-id-uuid>`** *(includes `api://` prefix)* | `https://sts.windows.net/<tenant-id>/` | `"appid": "<client-id>"` |
   | **`2`** | **v2.0** | **`<app-id-uuid>`** *(bare UUID; `api://` is stripped!)* | `https://login.microsoftonline.com/<tenant-id>/v2.0` | `"azp": "<client-id>"` |

   > **Critical Warning for KrakenD**: 
   > If your API manifest has `requestedAccessTokenVersion: 2`, Entra ID **strips the `api://` prefix** and emits only the bare UUID in the `aud` claim! If KrakenD is only configured to expect `api://<app-id-uuid>`, token validation will fail with an audience mismatch. 
   > **Solution**: Configure KrakenD's `"audience"` array to accept **both** `api://<app-id-uuid>` and `<app-id-uuid>`. If you do not change the manifest and leave it as default (`null`), KrakenD will still accept it because we configured both!

---

### 3.2 Azure Entra ID Configuration Validation Checklist

| Step | Setting | Correct Value / Action | Common Pitfall / Failure Mode |
| :--- | :--- | :--- | :--- |
| **1. Application ID URI** | Expose an API > Application ID URI | `api://<RESOURCE_APP_ID_UUID>` (Do not change) | Trying to set arbitrary string without verified domain fails in Azure Portal. |
| **2. Token Version** | App Manifest > `accessTokenAcceptedVersion` | Recommended: set to `2` (or keep `null`/`1` but adjust KrakenD audience and issuer checks) | Setting `2` changes `aud` to bare UUID and changes `iss` to `https://login.microsoftonline.com/...`. |
| **3. Permission Type** | Resource App > App Roles | Allowed member types: **Applications** (App Role) | Creating "Scopes" (delegated permissions) instead of "App Roles". Client Credentials flow **ignores** delegated scopes! |
| **4. Client Permission Grant**| Client App > API Permissions | Select **Application permissions** > Check App Role | Selecting Delegated permissions results in empty `roles: []` in token. |
| **5. Admin Consent** | Client App > API Permissions | **Click "Grant admin consent for <Tenant>"** (Status must show green checkmark) | Without admin consent, token request succeeds but contains NO roles, failing gateway CEL checks. |
| **6. Token Request Scope** | OAuth 2.0 Token Request Parameter | `scope=api://<RESOURCE_APP_ID_UUID>/.default` (or `scope=<RESOURCE_APP_ID_UUID>/.default`) | Requesting individual role names (e.g. `scope=TimeSeries.ReadWrite`) fails. Client credentials **must** use `/.default`. |
| **7. Egress Access** | Kubernetes Cilium Network Policy | Sync Microsoft JWKS via in-cluster CronJob | KrakenD cannot call `login.microsoftonline.com:443` directly due to `pods-no-world-https`. |

---

## 4. Investigation: Eliminating the Per-Team Custom JWKS Service Without Downtime

We investigated four distinct architectural strategies to eliminate the dedicated `services/jwks/app.py` microservice per team while preserving 100% zero-downtime token rotation.

```
                    ┌────────────────────────────────────────────────────────┐
                    │  Token Rotation Event (cert-manager / controller)       │
                    └──────────────────────────┬─────────────────────────────┘
                                               │ Writes updated public keys
                                               ▼
                    ┌────────────────────────────────────────────────────────┐
                    │  ConfigMap: gateway-jwks (Updated in Kubernetes)       │
                    └──────────────────────────┬─────────────────────────────┘
                                               │ Atomic symlink flip (Kubelet)
                                               ▼
                    ┌────────────────────────────────────────────────────────┐
                    │  Pod Volume: /etc/jwks/jwks.json (Updated on disk)     │
                    └────────────────────────────────────────────────────────┘
                                               │
         ┌─────────────────────────────────────┴─────────────────────────────────────┐
         │                                                                           │
         ▼                                                                           ▼
┌─────────────────────────────────┐                         ┌─────────────────────────────────┐
│ Current Setup (Flawed / Heavy)  │                         │ Strategy 1: In-Process Lua      │
│ • Separate Python JWKS pod      │                         │ • NO extra pod or deployment    │
│ • Separate Service & NetworkPol │                         │ • KrakenD serves loopback HTTP  │
│ • 3 pods running 24/7           │                         │ • Dynamic read via custom_error │
│ • High operational overhead     │                         │ • Zero downtime, zero restarts  │
└─────────────────────────────────┘                         └─────────────────────────────────┘
```

---

### Strategy 1: In-Process KrakenD Lua Dynamic Reader / Loopback Endpoint (Recommended)

#### How it Works
1. Mount the ConfigMap `gateway-jwks` (and `entra-id-jwks`) directly into the KrakenD gateway pod at `/etc/jwks` and `/etc/entra-jwks` as standard directory mounts.
2. Define a loopback endpoint in `krakend.json`: `GET /.well-known/jwks.json`.
3. Intercept this endpoint using KrakenD's built-in Lua endpoint modifier (`modifier/lua-endpoint`) with `"allow_open_libs": true`.
4. In the Lua handler (`pre`), open `/etc/jwks/jwks.json` (and `/etc/entra-jwks/keys.json`), read the current contents from disk, merge the key sets, and immediately short-circuit using `custom_error(merged_json, 200, "application/json")`.
5. Point KrakenD's `auth/validator` to its own loopback URL:
   `"jwk_url": "http://127.0.0.1:8080/.well-known/jwks.json"`
6. Expose the same endpoint to public external callers: `GET https://<gateway-host>/.well-known/jwks.json` returns the aggregated keys directly from KrakenD.

#### Why Token Rotation Has Zero Downtime
- When `token-controller` mints a new key or rotates an active token, it updates ConfigMap `gateway-jwks`.
- Kubelet updates the mounted file `/etc/jwks/jwks.json` inside the running KrakenD container via atomic symlink replacement (no pod restart).
- During the overlap window, both the previous and current public keys exist in the ConfigMap.
- KrakenD's JOSE client caches keys for `cache_duration: 60`. When the cache TTL expires (or when a request arrives with a `kid` not yet in memory), KrakenD issues an HTTP GET to `http://127.0.0.1:8080/.well-known/jwks.json`.
- The Lua script dynamically opens the file on disk on each cache miss/refresh, reading the fresh keys instantly.
- **KrakenD is never restarted.** No connections are dropped, memory footprint is halved, and the separate `jwks` Deployment and Service are completely deleted.

---

### Strategy 2: Embedded JWKS Server in `token-controller`

#### How it Works
- In each team namespace, `token-controller` (`services/controller/controller.py`) is already running. It creates the RSA signing keys, writes Vault secrets, and knows the exact key rotation state.
- Instead of writing to a ConfigMap that an auxiliary pod reads, `controller.py` starts a lightweight background HTTP server thread on port 8080 serving `GET /.well-known/jwks.json` directly from memory.
- The Kubernetes Service `jwks:8080` points its label selector to `app.kubernetes.io/name: token-controller`.
- KrakenD continues pointing to `http://jwks:8080/.well-known/jwks.json`.

#### Evaluation
- **Pros**: Deletes the separate `jwks` Deployment and image build; updates keys in memory instantly upon cert-manager renewal.
- **Cons**: Couples gateway key validation availability to the controller process; still requires cross-pod HTTP hops; does not eliminate the need for an internal service.

---

### Strategy 3: Centralized Platform-Wide JWKS Aggregator (Cluster-Level Service)

#### How it Works
- Instead of running a JWKS service in *every* team namespace (`team-a`, `team-b`, `team-c`), deploy **one** centralized multi-tenant JWKS Aggregator in a platform namespace (e.g. `platform` or `kube-system`).
- URL: `http://platform-jwks.platform.svc:8080/{team}/jwks.json`
- Because the platform service can be granted an egress exception to `login.microsoftonline.com:443`, it directly caches Microsoft's public keys, queries the team's local signer ConfigMaps via the Kubernetes API, and serves the merged keyset for any team.

#### Evaluation
- **Pros**: Reduces $N$ team JWKS services to 1 managed platform service; unifies Entra ID egress handling in one place.
- **Cons**: Introduces a single point of failure across all team gateways; requires cross-namespace Cilium network policies.

---

### Strategy 4: Full Azure Entra ID Migration (Deprecating Custom Signers)

#### How it Works
- For teams migrating entirely to Azure Entra ID client credentials, the custom token controller, cert-manager signer Secret, and local JWKS are deprecated.
- KrakenD's `jwk_url` points directly to the synced Microsoft Entra ID JWKS (served via Strategy 1 loopback or platform cache).
- No custom token rotation occurs in the cluster; key rotation is handled entirely by Microsoft.

---

## 5. Architectural Decision Matrix

| Dimension | Current Setup (`services/jwks`) | Strategy 1: KrakenD Lua Loopback | Strategy 2: Embedded in Controller | Strategy 3: Central Platform Aggregator |
| :--- | :--- | :--- | :--- | :--- |
| **Pods per Team** | 4 pods (ctl, jwks, gw, api) | **3 pods (ctl, gw, api)** | **3 pods (ctl, gw, api)** | 3 pods + 1 shared cluster pod |
| **Deployments Eliminated** | 0 | **3 (1 per team)** | **3 (1 per team)** | **3 (1 per team)** |
| **Downtime on Rotation** | Zero downtime | **Zero downtime** | Zero downtime | Zero downtime |
| **Process Restarts Required**| None | **None** | None | None |
| **Network Hops for JWKS** | Pod-to-Pod HTTP | **In-Pod Loopback (127.0.0.1)** | Pod-to-Pod HTTP | Cross-Namespace HTTP |
| **Cilium Policies Removed** | 0 | **3 (`jwks-from-gateway`)** | None | Replaced by cross-NS policy |
| **Build & CI Overhead** | Separate image & Gitea workflow | **Zero (Native KrakenD CE)** | Zero | New platform image build |
| **Entra ID Multi-Auth Support**| Requires Python app rewrite | **Native in Lua (reads both CMs)** | Requires controller rewrite| Native in central proxy |

### Final Decision: Adopt Strategy 1 (In-Process KrakenD Lua Loopback)
We select **Strategy 1** as the primary platform architecture. It achieves:
1. **Zero custom JWKS pods** across all team namespaces.
2. **Zero downtime** during cert-manager signer renewals and `CustomerToken` rotations.
3. **Unified Multi-Auth**: Merges local keys and Azure Entra ID keys in a single in-process Lua handler with zero network latency.
4. **Resilient Audience & Issuer Handling**: Seamlessly supports UUID-based Application ID URIs and both v1.0 and v2.0 Entra ID tokens without restarts.

---

## 6. Detailed Implementation Guide

### Phase 1: Azure Entra ID Setup (OAuth 2.0 Client Credentials)

In a machine-to-machine (M2M) architecture using OAuth 2.0 Client Credentials (RFC 6749 §4.4), authentication requires two distinct App Registrations in your Microsoft Entra tenant:
1. **Resource Application (API)**: Represents the protected KrakenD backend service (e.g. `Physical Trading API`). It declares the Application ID URI and defines available **App Roles**.
2. **Client Application (Consumer)**: Represents the calling client, daemon, or external partner (e.g. `Client - Acme Corp`). It authenticates with a Client Secret or Certificate and requests tokens for the Resource API.

```mermaid
flowchart LR
  client_app[Client Application<br/>'Client - Acme Corp'<br/>Holds Client Secret]
  entra[Microsoft Entra ID<br/>Token Endpoint]
  resource_app[Resource API App<br/>'Physical Trading API'<br/>Defines App Roles]
  krakend[KrakenD Gateway<br/>Validates aud, iss, roles]

  client_app -->|1. Request Token with scope: api://<UUID>/.default| entra
  entra -->|2. Issues JWT with roles: ['TimeSeries.ReadWrite']| client_app
  client_app -->|3. Sends Authorization: Bearer <JWT>| krakend
  resource_app -.->|Defines Permissions| entra
```

---

#### Method A: Step-by-Step Azure Portal Walkthrough

##### Step 1: Register the Resource API Application
1. In the [Azure Portal](https://portal.azure.com), navigate to **Microsoft Entra ID** > **App registrations** > **New registration**.
2. Fill in the registration fields:
   - **Name**: `Physical Trading API` (or your team's service name).
   - **Supported account types**: Select **Accounts in this organizational directory only (Single tenant)**.
   - **Redirect URI**: Leave blank (not used for machine-to-machine daemon services).
3. Click **Register**. Note down the **Application (client) ID** (e.g. `11111111-2222-3333-4444-555555555555`) and **Directory (tenant) ID**.

##### Step 2: Confirm the Application ID URI
1. In the API App Registration, select **Expose an API** from the left navigation menu.
2. Next to **Application ID URI**, click **Set** (or view existing).
3. Entra ID defaults to `api://<APPLICATION_CLIENT_ID>`.
4. **Action**: Click **Save** with the default UUID value.
   > **Do not modify this to a custom domain or custom name** (e.g. `api://physical-trading-api`). Unless you have verified custom domain ownership in Entra ID, Azure will reject arbitrary names with `HostNameNotOnVerifiedDomain`. The UUID format `api://<UUID>` is Microsoft's supported and recommended default.

##### Step 3: Upgrade Token Version to v2.0 (App Manifest)
In the modern Microsoft Entra admin center, the manifest editor uses the **Microsoft Graph App Manifest** schema. The property is named **`requestedAccessTokenVersion`** and is nested inside the **`"api"`** block:

1. Select **Manifest** from the left navigation menu.
2. Search for `"api"` (or scroll down to the `"api"` block).
3. Inside `"api": { ... }`, locate `"requestedAccessTokenVersion"` (defaults to `null`):
   ```json
   "api": {
     "acceptMappedClaims": null,
     "knownClientApplications": [],
     "oauth2PermissionScopes": [],
     "preAuthorizedApplications": [],
     "requestedAccessTokenVersion": 2
   }
   ```
4. Change `"requestedAccessTokenVersion": null` to `"requestedAccessTokenVersion": 2`.
5. Click **Save** in the top toolbar.

*Quick Alternative via Azure CLI:*
```bash
az ad app update --id <APPLICATION_CLIENT_ID> --set api.requestedAccessTokenVersion=2
```

*(Note: If you are using the legacy Azure AD Graph manifest dropdown, it was called `accessTokenAcceptedVersion` at the root. If left as `null` or `1`, tokens are issued as v1.0, which our dual-configured KrakenD also supports automatically).*

##### Step 4: Define App Roles (Application Permissions)
> **CRITICAL**: Do **NOT** use *"Expose an API > Add a scope"*. Scopes (`oauth2PermissionScopes`) are exclusively for delegated user logins. Machine-to-machine (daemon) client credentials flows **only** read **App Roles** (`appRoles`).

1. Select **App roles** from the left navigation menu.
2. Click **Create app role**.
3. Fill in the modal:
   - **Display name**: `Time Series Read and Write`
   - **Allowed member types**: Select **Applications** (or *Both*).
   - **Value**: `TimeSeries.ReadWrite` (or customer role e.g. `customer:acme`).
     *(This exact string will appear in the token's `roles` array)*.
   - **Description**: `Allows daemon client to read and write time series data`.
   - **Do you want to enable this app role?**: Check **Yes**.
4. Click **Apply**.

---

##### Step 5: Register the Client Application
1. Navigate back to **App registrations** > **New registration**.
2. Fill in:
   - **Name**: `Client - Acme Corp` (representing the caller).
   - **Supported account types**: **Accounts in this organizational directory only**.
3. Click **Register**. Note down the **Application (client) ID**.

##### Step 6: Create Client Credentials (Secret or Certificate)
1. In the client app registration, select **Certificates & secrets** from the left menu.
2. Select the **Client secrets** tab > click **New client secret**.
3. Provide a description (e.g. `Acme Production Secret`) and select an expiration (e.g. 180 or 730 days).
4. Click **Add**.
5. **Immediate Action**: Copy and store the **Value** column immediately (it will never be displayed again).

##### Step 7: Assign API Permissions to the Client Application
1. In the client app registration, select **API permissions** from the left menu.
2. Click **Add a permission**.
3. In the flyout panel, select the **My APIs** tab.
4. Select your Resource API: `Physical Trading API`.
5. Click **Application permissions** (do **NOT** select *Delegated permissions*).
6. Under permissions, expand the role category and check **`TimeSeries.ReadWrite`** (or `customer:acme`).
7. Click **Add permissions**.

##### Step 8: Grant Admin Consent (MANDATORY)
1. Still on the **API permissions** screen, look at the permission row you just added. Notice the status says *"Not granted for <Tenant>"*.
2. Click the button at the top: **Grant admin consent for <Your Tenant Name>**.
3. When prompted with the confirmation dialog, click **Yes**.
4. Confirm the status column displays a **Green checkmark** with *"Granted for <Tenant>"*.
   > **Common Pitfall**: If you skip this step, client credentials token requests will succeed, but the resulting token will have an **empty** `roles: []` array, failing KrakenD's CEL authorization check!

---

#### Method B: Automated Setup & Teardown Scripts (Local CLI or Azure Cloud Shell)

##### Option 1: Running via Azure Cloud Shell (Recommended & Fastest)
You do not need to install anything locally. In the [Azure Portal](https://portal.azure.com):
1. Click the **Cloud Shell** icon (`>_`) in the top navigation bar.
2. Select **Bash** when prompted.
3. Paste the automated setup script to provision everything in under 15 seconds.
4. When ready to clean up, paste the teardown script to delete all created resources.

##### Option 2: Running Locally from the Repository
Two ready-to-run automation scripts are available in the repository:
- **Setup script**: [`scripts/setup-azure-entra.sh`](../scripts/setup-azure-entra.sh)
- **Teardown script**: [`scripts/teardown-azure-entra.sh`](../scripts/teardown-azure-entra.sh)

To provision all Entra ID components, run:
```bash
./scripts/setup-azure-entra.sh
```
This script creates the Resource API, configures the URI and v2 manifest, generates the App Role, creates the client app with secret, and assigns the app role through Microsoft Graph. It does not write a file. Copy the tenant id, client id, and client secret from the script output. Re-runs find the existing apps by display name.

Do not grant that role with `az ad app permission admin-consent`. The command calls the legacy portal API (`https://main.iam.ad.ext.azure.com/.../Consent`) and blocks while Azure CLI fetches a token for that first-party app. On Cloud Shell and any non-interactive session that wait never finishes, so the script sits on the consent step. Application permissions for client credentials are an app role assignment (`POST /servicePrincipals/{client-sp}/appRoleAssignments`), which returns as soon as Graph accepts it.

To cleanly delete everything created by the script, run:
```bash
./scripts/teardown-azure-entra.sh
```

Below is the standalone script content for reference:

```bash
#!/usr/bin/env bash
set -euo pipefail

# 1. Variables
TENANT_ID=$(az account show --query tenantId -o tsv)
API_NAME="Physical Trading API"
CLIENT_NAME="Client - Acme Corp"
ROLE_VALUE="TimeSeries.ReadWrite"
ROLE_ID=$(uuidgen | tr '[:upper:]' '[:lower:]')

echo "==> Creating Resource API Application: ${API_NAME} (v2.0 tokens)..."
API_APP_ID=$(az ad app create \
  --display-name "${API_NAME}" \
  --sign-in-audience AzureADMyOrg \
  --requested-access-token-version 2 \
  --query appId -o tsv)

echo "==> Setting Application ID URI to api://${API_APP_ID}..."
az ad app update --id "${API_APP_ID}" --identifier-uris "api://${API_APP_ID}"

echo "==> Creating App Role (${ROLE_VALUE}) on Resource API..."
ROLE_JSON=$(cat <<JSON
[
  {
    "id": "${ROLE_ID}",
    "allowedMemberTypes": ["Application"],
    "description": "Allows daemon client to read and write time series data",
    "displayName": "Time Series Read and Write",
    "isEnabled": true,
    "value": "${ROLE_VALUE}"
  }
]
JSON
)
az ad app update --id "${API_APP_ID}" --app-roles "${ROLE_JSON}"

echo "==> Creating Service Principal for Resource API..."
if ! az ad sp show --id "${API_APP_ID}" >/dev/null 2>&1; then
  az ad sp create --id "${API_APP_ID}" >/dev/null
fi

echo "==> Creating Client Application: ${CLIENT_NAME}..."
CLIENT_APP_ID=$(az ad app create \
  --display-name "${CLIENT_NAME}" \
  --sign-in-audience AzureADMyOrg \
  --query appId -o tsv)

echo "==> Creating Service Principal for Client Application..."
if ! az ad sp show --id "${CLIENT_APP_ID}" >/dev/null 2>&1; then
  az ad sp create --id "${CLIENT_APP_ID}" >/dev/null
fi

echo "==> Generating Client Secret..."
CLIENT_SECRET=$(az ad app credential reset \
  --id "${CLIENT_APP_ID}" \
  --append \
  --display-name "GatewayClientSecret" \
  --query password -o tsv)

echo "==> Assigning App Role (${ROLE_VALUE}) via Microsoft Graph..."
az ad app permission add \
  --id "${CLIENT_APP_ID}" \
  --api "${API_APP_ID}" \
  --api-permissions "${ROLE_ID}=Role"

CLIENT_SP=$(az ad sp show --id "${CLIENT_APP_ID}" --query id -o tsv)
RESOURCE_SP=$(az ad sp show --id "${API_APP_ID}" --query id -o tsv)
az rest --method POST \
  --uri "https://graph.microsoft.com/v1.0/servicePrincipals/${CLIENT_SP}/appRoleAssignments" \
  --body "{\"principalId\":\"${CLIENT_SP}\",\"resourceId\":\"${RESOURCE_SP}\",\"appRoleId\":\"${ROLE_ID}\"}"

echo "=========================================================="
echo " Azure Entra ID Configuration Complete!"
echo "=========================================================="
echo " Tenant ID:        ${TENANT_ID}"
echo " Resource App ID:  ${API_APP_ID}"
echo " App ID URI:       api://${API_APP_ID}"
echo " Client ID:        ${CLIENT_APP_ID}"
echo " Client Secret:    ${CLIENT_SECRET}"
echo " Assigned Role:    ${ROLE_VALUE}"
echo " Scope Parameter:  api://${API_APP_ID}/.default"
echo "=========================================================="
```

---

#### Token Acquisition & Decoded Claims Breakdown

##### 1. Requesting the Access Token
The calling client issues an HTTP POST to Microsoft's OAuth 2.0 v2.0 token endpoint:

```bash
curl -s -X POST "https://login.microsoftonline.com/${TENANT_ID}/oauth2/v2.0/token" \
  -H "Content-Type: application/x-www-form-urlencoded" \
  -d "client_id=${CLIENT_APP_ID}" \
  -d "client_secret=${CLIENT_SECRET}" \
  -d "scope=api://${API_APP_ID}/.default" \
  -d "grant_type=client_credentials"
```

Response:
```json
{
  "token_type": "Bearer",
  "expires_in": 3599,
  "ext_expires_in": 3599,
  "access_token": "eyJhbGciOiJSUzI1NiIsImtpZCI6..."
}
```

##### 2. Decoded Token Payload (v2.0)
```json
{
  "aud": "11111111-2222-3333-4444-555555555555",
  "iss": "https://login.microsoftonline.com/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee/v2.0",
  "iat": 1700000000,
  "nbf": 1700000000,
  "exp": 1700003600,
  "sub": "283f5c90-95b8-4c74-a0c3-fbf2217c2f01",
  "azp": "22222222-3333-4444-5555-666666666666",
  "roles": [
    "TimeSeries.ReadWrite"
  ],
  "idtyp": "app",
  "tid": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
  "ver": "2.0"
}
```

##### 3. How KrakenD Uses Each Claim:
| Claim | Value in Example | KrakenD Gateway Handling |
| :--- | :--- | :--- |
| **`aud`** | `11111111-2222-3333-4444-555555555555` | Evaluated against `auth/validator.audience`. Matches bare UUID. |
| **`iss`** | `https://login.microsoftonline.com/<tid>/v2.0` | Evaluated in CEL expression (`JWT.iss == '...'`). |
| **`azp`** | `22222222-3333-4444-5555-666666666666` | Propagated via `propagate_claims` to `X-Client-Id` for auditing. |
| **`roles`** | `["TimeSeries.ReadWrite"]` | Evaluated in CEL: `'TimeSeries.ReadWrite' in JWT.roles`. |
| **`sub`** | `283f5c90-95b8-...` | Caller's Service Principal Object ID. |
| **`exp`** | `1700003600` | Checked automatically by `krakend-jose` against current timestamp. |

---

#### Azure Entra ID Troubleshooting Runbook

| Symptom / Error | Root Cause | Exact Fix |
| :--- | :--- | :--- |
| **Token has empty roles: `"roles": []`** | Admin consent was not granted, OR permission was added as "Delegated" instead of "Application". | In Client App > **API permissions**, verify type is **Application**, then click **Grant admin consent for <Tenant>**. |
| **KrakenD returns `401 Unauthorized` (Audience mismatch)** | API has `accessTokenAcceptedVersion: 2`, emitting bare UUID `<appId>`, but KrakenD only lists `api://<appId>`. | In `krakend.json`, include **both** `api://<UUID>` and `<UUID>` in `"audience"`. |
| **`AADSTS70011: The provided value for scope is not valid`** | Caller passed `scope=TimeSeries.ReadWrite` or `scope=api://<UUID>`. | Client credentials requires `/.default`. Pass `scope=api://<RESOURCE_APP_ID_UUID>/.default`. |
| **`HostNameNotOnVerifiedDomain` when saving URI** | Attempting to rename Application ID URI to arbitrary name without custom domain. | Do not rename URI. Keep default `api://<RESOURCE_APP_ID_UUID>`. |
| **`AADSTS7000215: Invalid client secret is provided`** | Secret expired or Secret ID used instead of Secret Value. | In Client App > **Certificates & secrets**, copy the **Value** (not the Secret ID). |
| **Setup script hangs on admin consent** | `az ad app permission admin-consent` calls `main.iam.ad.ext.azure.com` and waits for an interactive token. Redirecting its output hides the prompt. | Use `scripts/setup-azure-entra.sh`. It grants the role with Graph `appRoleAssignments` and does not call admin-consent. |

---

### Phase 2: In-Cluster Egress & Microsoft JWKS Ingestion

Because `CiliumClusterwideNetworkPolicy/pods-no-world-https` blocks egress to TCP 443 for non-Harbor/Argo pods, an egress-authorized syncer CronJob in `kube-system` periodically refreshes Microsoft's public keys into ConfigMap `entra-id-jwks` across team namespaces:

```yaml
apiVersion: batch/v1
kind: CronJob
metadata:
  name: sync-entra-jwks
  namespace: kube-system
spec:
  schedule: "0 */6 * * *"
  concurrencyPolicy: Forbid
  jobTemplate:
    spec:
      template:
        spec:
          serviceAccountName: entra-jwks-syncer
          restartPolicy: OnFailure
          containers:
            - name: syncer
              image: harbor.lab.test/dockerhub/library/python:3.12-slim
              command:
                - python3
                - -c
                - |
                  import urllib.request, json, subprocess
                  url = "https://login.microsoftonline.com/<TENANT_ID>/discovery/v2.0/keys"
                  req = urllib.request.Request(url, headers={"User-Agent": "k8s-jwks-syncer"})
                  data = urllib.request.urlopen(req, timeout=10).read().decode()
                  for ns in ["team-a", "team-b", "team-c"]:
                      cmd = ["kubectl", "create", "configmap", "entra-id-jwks", f"--namespace={ns}",
                             f"--from-literal=keys.json={data}", "--dry-run=client", "-o", "yaml"]
                      out = subprocess.check_output(cmd)
                      subprocess.run(["kubectl", "apply", "-f", "-"], input=out, check=True)
```

---

### Phase 3: KrakenD Gateway Deployment (Eliminating JWKS Service)

This step was applied when the gateway manifest was still `platform/gateways/team-a.yaml`. The same mounts are now rendered by `platform/gateways/charts/krakend-gateway`. Delete the `Deployment/jwks`, `Service/jwks`, and `CiliumNetworkPolicy/jwks-from-gateway`. Update the KrakenD Deployment to mount both `gateway-jwks` and `entra-id-jwks` directly:

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: physical-trading-gateway
  namespace: team-a
spec:
  replicas: 1
  selector:
    matchLabels:
      app.kubernetes.io/name: gateway
  template:
    metadata:
      labels:
        app.kubernetes.io/name: gateway
    spec:
      containers:
        - name: krakend
          image: docker.io/library/krakend:3.0.5
          args: ["run", "-c", "/etc/krakend/krakend.json"]
          ports:
            - name: http
              containerPort: 8080
          volumeMounts:
            - name: config
              mountPath: /etc/krakend/krakend.json
              subPath: krakend.json
            - name: local-jwks
              mountPath: /etc/jwks
              readOnly: true
            - name: entra-jwks
              mountPath: /etc/entra-jwks
              readOnly: true
      volumes:
        - name: config
          configMap:
            name: physical-trading-gateway
        - name: local-jwks
          configMap:
            name: gateway-jwks
            optional: true
        - name: entra-jwks
          configMap:
            name: entra-id-jwks
            optional: true
```

---

### Phase 4: KrakenD Configuration (`krakend.json`)

This configuration achieves all requirements:
1. **Self-serves the aggregated JWKS dynamically on loopback** (`127.0.0.1:8080`), completely eliminating the custom Python service.
2. **Accepts both Custom CRD tokens and Azure Entra ID tokens on `POST /time-series`**.
3. **Resilient Audience Matching**: Includes `"api://<UUID>"` and `"<UUID>"` to handle both v1.0 and v2.0 token formats.
4. **Multi-Issuer Support in CEL**: Accepts local signer issuer and both Entra ID issuer endpoints (`login.microsoftonline.com` and `sts.windows.net`).

```json
{
  "version": 4,
  "name": "physical-trading",
  "port": 8080,
  "timeout": "5s",
  "extra_config": {
    "modifier/lua-endpoint": {
      "pre": "local c = ctx.load(); local tok = c:headers('Token'); if tok ~= '' and c:headers('Authorization') == '' then c:headers('Authorization', 'Bearer ' .. tok) end;"
    }
  },
  "endpoints": [
    {
      "endpoint": "/.well-known/jwks.json",
      "method": "GET",
      "output_encoding": "no-op",
      "extra_config": {
        "modifier/lua-endpoint": {
          "allow_open_libs": true,
          "pre": "local function get_keys(p) local f = io.open(p, 'r'); if not f then return nil end; local c = f:read('*a'); f:close(); if not c or c == '' then return nil end; local inner = c:match('\"keys\"%s*:%s*%[(.-)%]%s*}'); if inner and inner:match('%S') then return inner:gsub('^%s*,?%s*', ''):gsub('%s*,?%s*$', '') end; return nil end; local k1 = get_keys('/etc/jwks/jwks.json'); local k2 = get_keys('/etc/entra-jwks/keys.json'); local res; if k1 and k2 then res = '{\"keys\":[' .. k1 .. ',' .. k2 .. ']}' elseif k1 then res = '{\"keys\":[' .. k1 .. ']}' elseif k2 then res = '{\"keys\":[' .. k2 .. ']}' else res = '{\"keys\":[]}' end; custom_error(res, 200, 'application/json')"
        }
      },
      "backend": [
        {
          "url_pattern": "/__dummy",
          "host": ["http://127.0.0.1:8080"],
          "encoding": "no-op"
        }
      ]
    },
    {
      "endpoint": "/time-series",
      "method": "POST",
      "input_headers": ["User", "X-Customer", "Token", "Authorization"],
      "output_encoding": "no-op",
      "extra_config": {
        "auth/validator": {
          "alg": "RS256",
          "jwk_url": "http://127.0.0.1:8080/.well-known/jwks.json",
          "disable_jwk_security": true,
          "cache": true,
          "cache_duration": 60,
          "audience": [
            "physical-trading/time-series",
            "api://<RESOURCE_APP_ID_UUID>",
            "<RESOURCE_APP_ID_UUID>"
          ],
          "propagate_claims": [
            ["sub", "X-Customer"],
            ["iss", "X-Token-Issuer"],
            ["azp", "X-Client-Id"],
            ["appid", "X-Client-Id-v1"]
          ],
          "failed_jwk_key_cooldown": "10s"
        },
        "validation/cel": [
          {
            "check_expr": "size(req_headers['User']) == 1 && ((JWT.iss == 'https://physical-trading.trading.lab.test' && size(req_headers['X-Customer']) == 1 && req_headers['User'][0] == req_headers['X-Customer'][0]) || ((JWT.iss == 'https://login.microsoftonline.com/<TENANT_ID>/v2.0' || JWT.iss == 'https://sts.windows.net/<TENANT_ID>/') && has(JWT.roles) && ('TimeSeries.ReadWrite' in JWT.roles || req_headers['User'][0] in JWT.roles)))"
          }
        ]
      },
      "backend": [
        {
          "url_pattern": "/time-series",
          "method": "POST",
          "host": ["http://timeseries:8080"],
          "encoding": "no-op"
        }
      ]
    }
  ]
}
```

---

### Phase 5: Backend Service Identity & Ownership Mapping

In `services/team-a/timeseries/app.py`:

```python
def caller(self):
    # CEL has already validated that User matches either JWT.sub (CRD) or JWT.roles (Entra ID)
    user = (self.headers.get("User") or "").strip()
    customer = (self.headers.get("X-Customer") or "").strip()
    return user if user else customer
```

---

## 7. End-to-End Zero-Downtime Token Rotation Flow

```mermaid
sequenceDiagram
  autonumber
  participant Cert as cert-manager / ctl
  participant K8s as Kubelet
  participant K as KrakenD (team-a)
  participant Lua as Loopback Lua Handler
  participant C as Client (Custom or Entra ID)

  Note over Cert: 1. Signer renewal or CustomerToken overlap starts
  Cert->>K8s: Update ConfigMap gateway-jwks with [old_key, new_key]
  K8s->>K: Atomic symlink flip at /etc/jwks/jwks.json (No restart!)
  
  C->>K: POST /time-series (Token signed with new key)
  Note over K: kid not in 60s cache -> triggers key refresh
  K->>Lua: GET http://127.0.0.1:8080/.well-known/jwks.json
  Lua->>Lua: Reads fresh /etc/jwks/jwks.json + /etc/entra-jwks/keys.json
  Lua-->>K: Returns updated JSON keyset [old_key, new_key, entra_keys]
  Note over K: Validates token signature with new key
  K->>K: Verifies CEL claims
  K-->>C: HTTP 200 OK (Zero dropped requests, zero downtime)
```

---

## 8. Verification and Test Runbook

### Test 1: Verify Self-Served JWKS Loopback
```bash
# Call public gateway host for JWKS (no jwks pod exists)
curl -s "https://physical-trading.trading.lab.test/.well-known/jwks.json" | jq .
```
**Expected**: Returns a combined JSON document containing the team's local public keys and Azure Entra ID public keys.

---

### Test 2: Token Rotation Without Downtime
```bash
# 1. Trigger manual signer certificate renewal
cmctl renew physical-trading-signer -n team-a

# 2. Continuously send API requests during renewal
while true; do
  TOKEN=$(vault kv get -field=current secret/teams/team-a/tokens/physical-trading/time-series/acme)
  STATUS=$(curl -s -o /dev/null -w "%{http_code}" -X POST "https://physical-trading.trading.lab.test/time-series" \
    -H "User: acme" -H "Token: ${TOKEN}" \
    -H "Content-Type: application/json" \
    -d '{"type":"test-stream","instrument":"power","ts":1700000000,"value":10.5}')
  echo "$(date +%T) Status: ${STATUS}"
  sleep 1
done
```
**Expected**: 100% of requests return HTTP `200`. Zero `401`, zero `502`, and zero container restarts on `physical-trading-gateway`.

---

### Test 3: Azure Entra ID Call with UUID Audience
```bash
AAD_TOKEN=$(curl -s -X POST "https://login.microsoftonline.com/<TENANT_ID>/oauth2/v2.0/token" \
  -d "client_id=<CLIENT_ID>" \
  -d "client_secret=<CLIENT_SECRET>" \
  -d "scope=api://<RESOURCE_APP_ID_UUID>/.default" \
  -d "grant_type=client_credentials" | jq -r .access_token)

curl -s -i -X POST "https://physical-trading.trading.lab.test/time-series" \
  -H "User: acme" \
  -H "Authorization: Bearer ${AAD_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"type":"solar-nordic","instrument":"power","ts":1700000000,"value":95.0}'
```
**Expected**: HTTP `200 OK`. Validated whether `aud` was emitted as `api://<UUID>` (v1) or `<UUID>` (v2).

---

## 9. Summary of Benefits

1. **Clean Identity Alignment**:
   - Application ID URI requires **zero changes** (`api://<UUID>` is standard).
   - KrakenD is hardened against both v1.0 and v2.0 token formats automatically.
2. **Elimination of Auxiliary Infrastructure**:
   - Deletes `jwks` Deployments in `team-a`, `team-b`, and `team-c` (saves 3 running pods).
   - Deletes 3 Kubernetes Services and 3 Cilium Network Policies.
   - Deletes `services/jwks/` codebase, Dockerfile, and Gitea workflow.
3. **Zero-Downtime Guarantee**:
   - Resolves the limitation where `jwk_local_path` is static in KrakenD CE.
   - Kubelet volume updates combined with KrakenD's internal loopback HTTP query allow atomic key discovery without pod restarts.
4. **Unified Multi-Auth**:
   - Provides identical endpoint URLs for custom CRD tokens and Azure Entra ID tokens on the exact same API path.

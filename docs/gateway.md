# Team API Gateways & Routing Architecture

This document is the comprehensive engineering guide and authoritative reference for the API Gateway layer in the local Kubernetes platform (`local-kubenrtetes`). It details the multi-tenant KrakenD architecture, automated GitOps route management, token authentication mechanisms, Azure Entra ID integration, HashiCorp Vault backing store, zero-downtime key rotation, and GDPR-compliant dual-stream logging.

---

## 1. Requirements Fulfilled

The API Gateway layer implements an enterprise-grade, multi-tenant perimeter architecture designed to satisfy strict operational, functional, and security constraints.

### 1.1 Functional & Operational Requirements

1. **Independent Team Gateway Multi-Tenancy**:
   - Each delivery team (`team-a`, `team-b`, `team-c`) operates an isolated KrakenD Community Edition instance running in its own namespace.
   - Eliminates blast-radius coupling: a configuration error, syntax bug, or crash in Team A's gateway cannot disrupt Team B or Team C.
   - Distinct hostnames and TLS certificates per team domain (`physical-trading.trading.lab.test`, `energy-prices.trading.lab.test`, `customers.customer.lab.test`).

2. **Declarative GitOps Route Creation (Minimal YAML)**:
   - Reusable platform Helm chart (`platform/gateways/charts/krakend-gateway`) abstracts all KrakenD JSON syntax, Lua modifiers, and CEL expressions.
   - Developers declare new routes in **4 to 6 lines of clean YAML** in `platform/gateways/<team>/values.yaml` without touching JSON, escaping rules, or internal plumbing.
   - In-memory data structure construction via Helm helpers (`_helpers.tpl`) prevents trailing commas and formatting defects.

3. **Automated Zero-Downtime Rolling Restarts**:
   - KrakenD compiles its routing graph at startup and lacks runtime config reload (`SIGHUP`).
   - The Helm deployment computes a SHA-256 hash of the generated ConfigMap (`checksum/config`). Any route change in Git automatically triggers a native Kubernetes rolling update (`RollingUpdate`, `maxSurge: 1`, `maxUnavailable: 0`).
   - Kubernetes readiness probes (`/__health`) verify new pods before terminating old pods, ensuring **zero dropped requests**.

4. **Elimination of Auxiliary JWKS Services (In-Process Loopback)**:
   - KrakenD Community Edition 3.0.5 loads `jwk_local_path` once at process startup and never re-reads the file from disk, which historically forced teams to run auxiliary Python microservices to serve JWKS over HTTP.
   - Eliminated all auxiliary JWKS deployments, services, and network policies by serving dynamic JWKS directly from KrakenD using an in-pod Lua loopback endpoint (`GET 127.0.0.1:8080/.well-known/jwks.json`).
   - Saves running pods, eliminates pod-to-pod network hops, and reduces resource consumption while supporting dynamic file reloading via Kubelet volume updates.

5. **Multi-Authentication & Flexible Route Modes**:
   - Native support for four distinct authentication modes per route:
     - `auth: dual` (Default): Simultaneously accepts either a custom platform CRD token or an Azure Entra ID OAuth 2.0 Bearer token on the exact same endpoint.
     - `auth: token`: Accepts only internal custom `CustomerToken` JWTs (with custom header `Token: <raw_jwt>`).
     - `auth: entra`: Accepts only Azure Entra ID OAuth 2.0 access tokens (`Authorization: Bearer <jwt>`).
     - `auth: none`: Exposes public, unauthenticated routes.

6. **Continuous Overlap & Zero-Downtime Token Rotation**:
   - Dual-token overlap lifecycle (`expiresAt - overlap`): during the rotation window, both previous and replacement tokens verify successfully.
   - Cert-manager RSA signing key renewal maintains both current and previous public keys in JWKS until all issued tokens expire.

7. **Instant Real-Time Customer Revocation**:
   - Customer revocation is performed declaratively by setting `spec.revoked: true` on the `CustomerToken` custom resource.
   - The token controller updates ConfigMap `gateway-revoked` and clears Vault secrets without destroying signing keys or affecting other customers.
   - Backend APIs verify the forwarded token's `jti` in real time, immediately rejecting revoked clients with HTTP 401.

8. **Shift-Left CI Linting & Validation**:
   - Automated Gitea Actions workflow (`.gitea/workflows/gateway-lint.yaml`) executes `helm lint` and renders full KrakenD JSON configurations on every pull request to catch syntax errors before deployment.

---

### 1.2 Security Requirements (Dedicated Security Specification)

1. **100% Perimeter Forensic Attribution & Auditability**:
   - Every incoming connection across the ingress perimeter is logged with high-resolution forensic attributes: unmasked client IP (`%ci`), client source port (`%cp`), TLS version (`%sslv`), HTTP method, request path, status code (`%ST`), and latency.
   - Enables SecOps / SOC to investigate DDoS attempts, credential brute-forcing, and protocol exploits.

2. **GDPR Data Minimization & Storage Limitation Compliance (Articles 5(1)(c) & 5(1)(e))**:
   - Static and dynamic IP addresses are classified as personal data under GDPR (Recital 30, CJEU *Breyer* Case C-582/14).
   - Multi-tenant logging architecture isolates perimeter logs containing raw client IPs to a restricted Loki tenant (`infra-security`) governed by a **strict 7-day (168h)** compactor retention policy.
   - General application and workload logs are stored in tenant `workloads` with **90-day (2160h)** retention, where client IPs are omitted or masked.

3. **RBAC & Segregation of Duties (GDPR Article 5(1)(f) & Article 32)**:
   - General developers and application teams do not have access to raw client IP logs.
   - Grafana datasources are split: `Loki` (`uid: loki`, tenant `workloads`, read-only for developers) and `Loki (Infra & Security)` (`uid: loki-infra`, tenant `infra-security`, restricted to SecOps).

4. **Distributed Request Correlation & Non-Repudiation**:
   - HAProxy ingress generates a cryptographically random UUID (`%[uuid()]`) for `X-Request-ID` on every incoming request (or preserves caller-provided headers).
   - Injected into request context, whitelisted in KrakenD `input_headers`, and logged across all downstream microservices (`workload_access`). SecOps can trace incidents end-to-end without logging PII in application tiers.

5. **Credential Hygiene (CWE-532 Prevention)**:
   - Grafana Alloy ingestion pipeline applies mandatory regex sanitization (`loki.process.security_pipeline`) stripping JWTs and credentials matching `Bearer <token>` and `Token: <token>` prior to storage in Loki.

6. **Cryptographic Key Separation of Concerns**:
   - Ingress TLS certificates (`physical-trading-tls`, etc.) are strictly isolated from Token Signing certificates (`physical-trading-signer`, etc.).
   - Reusing TLS certificates for JWT signing is prohibited: TLS renewals must not invalidate tokens, and possessing TLS private keys must not allow minting API authorization tokens.

7. **Least-Privilege Secret Storage (HashiCorp Vault)**:
   - Active JWT token strings are never committed to Git, stored in Kubernetes ConfigMaps, or written to CRD status.
   - Stored exclusively in HashiCorp Vault KV-v2 (`secret/teams/<team>/tokens/<api>/<customer>`).
   - Controllers authenticate to Vault using ephemeral projected Kubernetes ServiceAccount tokens; team policies forbid cross-namespace token access.

8. **Strict Cluster Egress Lockdown**:
   - Cilium cluster-wide network policy (`pods-no-world-https`) denies all workload pods direct egress to TCP 443 on the internet.
   - Prevents KrakenD pods from making external HTTP calls or exfiltrating tokens.
   - Azure Entra ID public keys are ingested into the cluster via a dedicated, egress-authorized CronJob (`sync-entra-jwks`) and distributed locally via ConfigMaps.

9. **Cryptographic Header-Claim Binding & Anti-Impersonation**:
   - External callers supply client identity in header `User: <customer_id>`.
   - KrakenD JOSE validator extracts token claim `sub` into internal header `X-Customer`.
   - Common Expression Language (CEL) rules enforce that `User` must strictly match `X-Customer` for internal tokens, or match authorized App Roles for Azure Entra ID tokens, preventing client spoofing.

10. **Elimination of 401/403 Audit Blind Spots**:
    - In KrakenD Community Edition, unauthorized requests aborted by `auth/validator` do not execute Lua post-modifier hooks.
    - Capturing perimeter access logs at HAProxy guarantees 100% audit coverage, capturing failed authentication attempts, brute-force probes, and expired tokens that KrakenD aborts early.

---

## 2. Gateway Topology & High-Level Architecture

The cluster routes all incoming external traffic through HAProxy Ingress, which dispatches requests based on Host headers to the appropriate team-specific KrakenD gateway instance.

```mermaid
flowchart TD
  subgraph External["External clients"]
    C1["Internal client or trading partner"]
    C2["Azure Entra ID enterprise client"]
  end

  subgraph Perimeter["Perimeter layer, ingress namespace"]
    HAP["HAProxy: TLS, JSON access logs with raw client IP, X-Request-ID"]
  end

  subgraph TeamA["Team A namespace team-a"]
    GWA["KrakenD physical-trading-gateway port 8080"]
    APIA["Timeseries API timeseries port 8080"]
    CTLA["token-controller"]
    CMA["ConfigMap gateway-jwks"]
    REVA["ConfigMap gateway-revoked"]
  end

  subgraph TeamB["Team B namespace team-b"]
    GWB["KrakenD energy-prices-gateway port 8080"]
    APIB["Prices API prices port 8080"]
    CTLB["Token controller"]
  end

  subgraph TeamC["Team C namespace team-c"]
    GWC["KrakenD customers-gateway port 8080"]
    APIC["Customers API customers-api port 8080"]
    CTLC["Token controller"]
  end

  subgraph PlatformInfra["Platform infrastructure"]
    VAULT["Vault secret/teams/TEAM/tokens"]
    CERT["cert-manager ClusterIssuer platform-ca"]
    CRON["CronJob sync-entra-jwks in kube-system"]
    LOKI["Loki tenants infra-security and workloads"]
  end

  C1 -->|"HTTPS physical-trading.trading.lab.test"| HAP
  C2 -->|"HTTPS physical-trading.trading.lab.test"| HAP
  HAP -->|"Host physical-trading"| GWA
  HAP -->|"Host energy-prices"| GWB
  HAP -->|"Host customers"| GWC

  GWA -->|"Validates token via loopback"| CMA
  GWA -->|"Forwards valid request"| APIA
  CTLA -->|"Stores minted tokens"| VAULT
  CTLA -->|"Updates public JWKS"| CMA
  CTLA -->|"Updates revocation list"| REVA
  CRON -->|"Syncs Microsoft JWKS"| GWA
  HAP -.->|"Raw IP logs, 7 day TTL"| LOKI
```

### Team Routing Directory

| Team | Hostname | Domain Suffix | Service API ID | Gateway Service | Upstream Service | Ingress TLS Secret |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Team A** | `physical-trading.trading.lab.test` | `trading.lab.test` | `physical-trading/time-series` | `physical-trading-gateway:8080` | `timeseries:8080` | `physical-trading-tls` |
| **Team B** | `energy-prices.trading.lab.test` | `trading.lab.test` | `energy-prices` | `energy-prices-gateway:8080` | `prices:8080` | `energy-prices-tls` |
| **Team C** | `customers.customer.lab.test` | `customer.lab.test` | `customers` | `customers-gateway:8080` | `customers-api:8080` | `customers-tls` |

---

## 3. Under the Hood: What is Behind the Gateway

To understand how requests are authorized, how keys rotate, and how identities are validated, we examine the seven core components operating behind KrakenD.

```mermaid
sequenceDiagram
  autonumber
  participant C as External Client
  participant H as HAProxy Ingress
  participant K as KrakenD Gateway
  participant L as Lua Loopback JWKS
  participant B as Backend API
  participant R as Revoked ConfigMap

  C->>H: POST /time-series with User acme and Token
  Note over H: Log raw client IP to infra-security and mint X-Request-ID
  H->>K: Forward with X-Request-ID
  Note over K: Normalize Token header to Bearer
  K->>L: GET loopback /.well-known/jwks.json when cache expired
  L-->>K: Return merged keyset, local RSA plus Entra ID
  Note over K: Validate RS256, aud, and exp. Set X-Customer from sub. Require User equals X-Customer
  K->>B: Forward POST /time-series with X-Customer acme and X-Request-ID
  B->>R: Verify jti is not in /etc/revoked
  Note over B: Run business logic and check data ownership
  B-->>K: HTTP 200
  K-->>H: HTTP 200
  H-->>C: HTTP 200
```

---

### 3.1 HashiCorp Vault Backing Store

HashiCorp Vault (`vault.vault.svc:8200`) provides centralized, secure storage for active JWT token strings, guaranteeing that long-lived credentials never reside in Git or Kubernetes manifests.

1. **Path Hierarchy**:
   Token strings are stored under KV-v2 mounts:
   ```text
   secret/data/teams/<team>/tokens/<api>/<customer>
   ```
   *Example*: For Team A's customer `acme` accessing `physical-trading/time-series`, the path is:
   `secret/data/teams/team-a/tokens/physical-trading/time-series/acme`.
   The secret payload contains two fields:
   - `current`: The currently active, freshly minted JWT token string.
   - `previous`: The prior token string kept during the overlap period (`overlap`).

2. **Authentication via Projected ServiceAccount Tokens**:
   The token controller (`services/controller/controller.py`) does not use static API tokens. It authenticates dynamically using Kubernetes ServiceAccount tokens:
   - The pod mounts a projected volume containing a short-lived ServiceAccount token with audience `https://kubernetes.default.svc.cluster.local`.
   - The controller sends `POST /v1/auth/kubernetes/login` with role `<team>-issuer` (e.g. `team-a-issuer`).
   - Vault verifies the token against the Kubernetes TokenReview API and returns an ephemeral `client_token`.

3. **Session Management & Token Leases (`VaultSession`)**:
   - The controller caches `client_token` in memory and tracks `lease_duration`.
   - Re-authentication occurs automatically at `lease_duration - skew` (where skew is 10% of the lease, between 1s and 60s).
   - If Vault returns HTTP 401 or 403, the session token is dropped and re-acquired immediately on the next retry.

4. **Multi-Tenant Policy Isolation**:
   Vault ACL policies (`platform/vault/manifests/auth-config.yaml`) enforce strict boundaries:
   ```hcl
   path "secret/data/teams/team-a/tokens/*" {
     capabilities = ["create", "read", "update", "delete", "list"]
   }
   ```
   Team A's controller cannot read or write Team B's or Team C's secrets.

---

### 3.2 Microsoft Azure Entra ID (OAuth 2.0 Client Credentials)

Azure Entra ID provides enterprise identity for machine-to-machine (M2M) API consumers.

```mermaid
flowchart LR
  subgraph Azure["Microsoft Entra ID cloud"]
    RES["Resource API Physical Trading API, role TimeSeries.ReadWrite"]
    CLI["Client app Acme Corp, holds client secret"]
    TOKEN_EP["v2.0 token endpoint login.microsoftonline.com"]
  end

  subgraph K8sCluster["Local Kubernetes cluster"]
    CRON["CronJob sync-entra-jwks in kube-system"]
    CM["ConfigMap entra-id-jwks mounted at /etc/entra-jwks"]
    KRD["KrakenD gateway team-a"]
  end

  CLI -->|"1. POST oauth2/v2.0/token, scope api://APP/.default"| TOKEN_EP
  TOKEN_EP -->|"2. Bearer JWT with role TimeSeries.ReadWrite"| CLI
  CLI -->|"3. HTTPS request, Authorization Bearer"| KRD
  CRON -->|"Periodic GET discovery/v2.0/keys"| TOKEN_EP
  CRON -->|"Writes keys.json"| CM
  CM -.->|"Kubelet volume mount"| KRD
```

1. **Dual App Registration Model**:
   - **Resource API App**: Represents the backend service (e.g., `Physical Trading API`). Declares the **Application ID URI** and defines **App Roles**.
   - **Client App**: Represents the calling partner/daemon (e.g., `Client - Acme Corp`). Authenticates via Client Secret or Certificate and is granted App Roles.

2. **The Application ID URI with UUID (Why No Changes Are Needed)**:
   - When registering the Resource API, Entra ID assigns an Application ID URI formatted as `api://<app-id-uuid>`.
   - **No custom domain or text should be appended**: Azure strictly enforces that any custom URI without a UUID requires domain ownership verification (`HostNameNotOnVerifiedDomain`). The default `api://<app-id-uuid>` is Microsoft's supported and recommended standard.

3. **Manifest Token Versions & The Audience Pitfall**:
   - How Entra ID populates the `aud` (audience) claim depends on `requestedAccessTokenVersion` in the Resource App manifest:
     - **v1.0** (`requestedAccessTokenVersion: 1` or `null`): Emits `aud: "api://<app-id-uuid>"` (includes `api://` prefix). Issuer is `https://sts.windows.net/<tenant-id>/`.
     - **v2.0** (`requestedAccessTokenVersion: 2`): Emits `aud: "<app-id-uuid>"` (**bare UUID**, `api://` prefix is stripped!). Issuer is `https://login.microsoftonline.com/<tenant-id>/v2.0`.
   - **KrakenD Multi-Audience Defense**: KrakenD is configured with both values in its `audience` array:
     ```json
     "audience": ["physical-trading/time-series", "api://859328fd-...", "859328fd-..."]
     ```
     This guarantees tokens pass validation regardless of whether the client requests v1.0 or v2.0 tokens.

4. **App Roles vs. Delegated Scopes**:
   - In M2M daemon communication (Client Credentials flow, RFC 6749 §4.4), **delegated permissions (scopes) are ignored**.
   - App permissions **must be created as App Roles** (`allowedMemberTypes: ["Application"]`).
   - The token request scope parameter **must be `/.default`**: `scope=api://<RESOURCE_APP_ID_UUID>/.default`.

5. **Admin Consent**:
   - After adding the App Role permission to the Client App, **Admin Consent is mandatory**.
   - Without admin consent, Entra ID issues tokens with an empty `roles: []` array, causing KrakenD's CEL rule (`'TimeSeries.ReadWrite' in JWT.roles`) to reject the request.

6. **In-Cluster Egress Sync (`sync-entra-jwks`)**:
   - Workload pods are blocked from world TCP 443 by Cilium (`pods-no-world-https`).
   - `CronJob/sync-entra-jwks` in `kube-system` has an authorized egress exception, fetches `https://login.microsoftonline.com/<tenant>/discovery/v2.0/keys`, and writes ConfigMap `entra-id-jwks` in `team-a`, `team-b`, and `team-c`.

7. **Automated Setup & Teardown**:
   - Automated scripts in `scripts/`:
     - Setup: `scripts/setup-azure-entra.sh`
     - Teardown: `scripts/teardown-azure-entra.sh`

---

### 3.3 Cert-Manager & Local RSA Signers

Each team maintains an independent cryptographic signing identity issued by the internal platform CA.

1. **Certificate Separation**:
   - **Ingress TLS Certificate** (`physical-trading-tls`): Secures HTTPS termination at HAProxy.
   - **Signer Certificate** (`physical-trading-signer`): Used exclusively by `token-controller` to sign JWTs. RSA 2048, usage `digital signature`, validity 1 year (`8760h`), renews 30 days before expiry (`renewBefore: 720h`).

2. **Key ID (`kid`) Generation**:
   - The `kid` claim in the JWT header is computed deterministically from the certificate's Subject Public Key Info (SPKI):
     ```python
     der = cert.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
     kid = base64.urlsafe_b64encode(hashlib.sha256(der).digest()).decode().rstrip("=")
     ```

3. **Key Rotation Lifecycle (`signer-observed` & `signer-previous`)**:
   - The controller caches the currently observed certificate in Secret `signer-observed` (containing `tls.crt` only; no private key).
   - When cert-manager renews the signer certificate, the controller detects the change, moves the old certificate to `signer-previous`, and saves the new certificate in `signer-observed`.
   - The controller publishes both public keys in ConfigMap `gateway-jwks`.
   - `signer-previous` is automatically cleaned up once no active `CustomerToken` in the namespace references the old `kid`.

---

### 3.4 Custom Token Controller (`services/controller/controller.py`)

The token controller is a Kubernetes-native reconciliation daemon running in each team namespace.

```mermaid
flowchart TD
  subgraph Kubernetes["Kubernetes API"]
    CRD["CustomerToken custom resource"]
    W["Watch customertokens"]
    CM["ConfigMap gateway-jwks"]
    REV["ConfigMap gateway-revoked"]
  end

  subgraph Controller["token-controller"]
    Q["Priority work queue"]
    RECON["reconcile_token"]
    SIGN["sign_token RSA 2048 RS256"]
    CACHE["In-process read cache"]
  end

  subgraph Storage["Secure backing stores"]
    VAULT["Vault KV-v2 secret/teams/TEAM"]
    CERT["cert-manager signer secret"]
  end

  CRD -->|"Watch event"| W
  W -->|"Enqueue name"| Q
  Q -->|"Wake at expiresAt minus overlap"| RECON
  RECON -->|"Read signer cert"| CACHE
  CACHE -.->|"Cache miss"| CERT
  RECON -->|"Check active token"| VAULT
  RECON -->|"Mint new token"| SIGN
  SIGN -->|"Write current and previous"| VAULT
  SIGN -->|"Update status jti, kid, exp"| CRD
  SIGN -->|"Publish public keys"| CM
  RECON -->|"If spec.revoked is true"| REV
```

1. **Event-Driven Watch Loop**:
   - Connects to the Kubernetes API with a streaming watch: `GET /apis/lab.test/v1/namespaces/<ns>/customertokens?watch=true`.
   - Objects are queued for immediate evaluation upon creation or modification.
   - Live tokens are scheduled for wake-up exactly at `expiresAt - overlap`, avoiding unnecessary polling loops.

2. **Reconciliation Logic (`reconcile_token`)**:
   - **Active Issuance**: If the current token in Vault is missing or within the overlap window, signs a new RS256 JWT, sets `jti` (UUID), `kid`, and writes `current` and `previous` to Vault.
   - **Revocation**: If `spec.revoked: true`, removes secrets from Vault, writes `jti` to ConfigMap `gateway-revoked`, and flags `status.revoked: true`.
   - **Periodic Resync**: Environment variable `RESYNC_SECONDS` (default 600s, clamped between 300s and 900s) triggers a namespace sweep to discover external changes or cert-manager renewals.

---

### 3.5 Dynamic Loopback JWKS in KrakenD Community Edition

KrakenD Community Edition 3.0.5 possesses two critical limitations:
- `jwk_local_path` is parsed once via `os.ReadFile` during startup in `krakend-jose` and is **never reloaded dynamically**.
- Dynamic filesystem serving (`backend/static-filesystem`) and JWKS aggregation (`jwk-aggregator`) are Enterprise-only features.

#### The In-Process Loopback Solution
We resolve this without auxiliary microservices or pod restarts:
1. ConfigMaps `gateway-jwks` (local RSA keys) and `entra-id-jwks` (Microsoft public keys) are mounted as directories at `/etc/jwks` and `/etc/entra-jwks`.
2. KrakenD defines an internal loopback endpoint:
   ```json
   {
     "endpoint": "/.well-known/jwks.json",
     "method": "GET",
     "output_encoding": "no-op",
     "extra_config": {
       "modifier/lua-proxy": {
         "sources": ["/etc/krakend/jwks.lua"],
         "allow_open_libs": true,
         "post": "local r = response.load(); local body = merged_jwks(); r:body(body); r:statusCode(200); r:headers('Content-Type', 'application/json'); r:headers('Content-Length', tostring(#body)); r:isComplete(true)"
       }
     },
     "backend": [{"url_pattern": "/__health", "host": ["http://127.0.0.1:8080"], "encoding": "no-op"}]
   }
   ```
3. When `auth/validator` checks signatures, it queries its own loopback URL:
   `http://127.0.0.1:8080/.well-known/jwks.json`.
4. `jwks.lua` reads the files dynamically on disk:
   ```lua
   function merged_jwks()
     local local_keys = read_keys("/etc/jwks/jwks.json")
     local entra_keys = read_keys("/etc/entra-jwks/keys.json")
     if local_keys and entra_keys then
       return '{"keys":[' .. local_keys .. "," .. entra_keys .. "]}"
     elseif local_keys then
       return '{"keys":[' .. local_keys .. "]}"
     elseif entra_keys then
       return '{"keys":[' .. entra_keys .. "]}"
     end
     return '{"keys":[]}'
   end
   ```
5. **Zero Downtime on Rotation**: Kubelet updates mounted files via atomic symlink replacement. KrakenD's JOSE validator re-queries loopback when the 60-second cache expires or when a new `kid` arrives, discovering fresh keys immediately.

---

### 3.6 Real-Time Customer Revocation

```mermaid
sequenceDiagram
  autonumber
  participant O as Platform Operator
  participant CRD as CustomerToken acme
  participant CTL as token-controller
  participant V as Vault
  participant CM as gateway-revoked
  participant API as Backend Service
  participant C as Revoked Client

  O->>CRD: Set spec.revoked true
  CRD->>CTL: Watch event, update
  CTL->>V: Delete current and previous token strings
  CTL->>CM: Add jti to gateway-revoked
  CTL->>CRD: Set status.revoked true
  Note over CM,API: Kubelet syncs /etc/revoked into the API pod within about 60s
  C->>API: POST /time-series with the revoked JWT
  Note over API: Read jti from the forwarded Token header and check /etc/revoked
  API-->>C: HTTP 401 revoked
```

1. **Declarative Trigger**: Set `spec.revoked: true` on `CustomerToken`.
2. **Controller Reaction**: Controller reads current `jti` and `previous.jti`, writes them to ConfigMap `gateway-revoked`, and purges Vault keys.
3. **Upstream Service Enforcement**:
   - Backend APIs mount `gateway-revoked` at `/etc/revoked`.
   - KrakenD forwards the raw JWT in header `Token`.
   - The backend `revoked()` function unpacks the unverified JWT payload, extracts `jti`, and checks if it matches any entry in `/etc/revoked`.
   - If present, returns HTTP 401 `{"error": "revoked"}` immediately.

---

### 3.7 HAProxy Ingress & GDPR Dual-Stream Logging

Perimeter logging balances forensic attribution with GDPR Article 5 compliance:

```text
[ External Client ]
        │
        ▼
┌────────────────────────────────────────────────────────┐
│ HAProxy Ingress Controller (HostPorts 80/443)          │
│ • Captures Raw Client IP (%ci) and Client Port (%cp)  │
│ • Injects X-Request-ID: %[uuid()]                      │
│ • Emits single-line JSON log to stdout                 │
└───────────────────────────┬────────────────────────────┘
                            │
                            ▼
┌────────────────────────────────────────────────────────┐
│ Grafana Alloy (Pipeline Router)                        │
│ • Scrubs credentials: Bearer [REDACTED_JWT]            │
│ • Namespace routing:                                   │
│   - namespace="ingress"   --> tenant: infra-security   │
│   - namespace!="ingress"  --> tenant: workloads        │
└─────────────┬────────────────────────────┬─────────────┘
              │                            │
              ▼                            ▼
┌──────────────────────────┐  ┌──────────────────────────┐
│ Loki: infra-security     │  │ Loki: workloads          │
│ • Raw Client IP & Port   │  │ • Masked / Sanitized     │
│ • Retention: 7 DAYS      │  │ • Retention: 90 DAYS     │
│ • Target: SecOps / SOC   │  │ • Target: Developers     │
└──────────────────────────┘  └──────────────────────────┘
```

1. **HAProxy Configuration**:
   - `platform/haproxy/manifests/defaults.yaml` defines a single-quoted JSON format string emitting:
     `log_type: "ingress_access"`, `client_ip: "%ci"`, `client_port: "%cp"`, `http_status: %ST`, `request_id: "%[var(txn.rid)]"`.
   - `platform/haproxy/manifests/frontend.yaml` assigns `X-Request-ID: %[uuid()]` if not already present.
2. **Alloy Security Pipeline (`platform/alloy/values.yaml`)**:
   - Redacts authentication tokens using regex stages (`stage.replace`).
   - Routes ingress logs to Loki tenant `infra-security` and application logs to `workloads`.
3. **Loki Retention Compactor (`platform/observability/loki.yaml`)**:
   - `infra-security`: `retention_period: 168h` (7 days).
   - `workloads`: `retention_period: 2160h` (90 days).

---

## 4. Developer Guide: How to Create New API Gateway Routes

Adding routes in this platform is completely declarative. Developers do not write KrakenD JSON, Lua scripts, or CEL expressions directly. Everything is configured in `platform/gateways/<team>/values.yaml`.

```mermaid
flowchart TD
  subgraph DevWorkflow["Developer workflow"]
    E["1. Edit platform/gateways/TEAM/values.yaml, add a route"]
    L["2. Run helm lint"]
    C["3. Commit and push"]
  end

  subgraph Automation["Automated GitOps pipeline"]
    CI["Gitea Actions gateway-lint.yaml lints the chart and rendered JSON"]
    ARGO["Argo CD apps gateway-team-a, b, and c"]
    HASH["Pod annotation checksum/config changes"]
    ROLL["RollingUpdate, maxSurge 1, maxUnavailable 0"]
  end

  E --> L --> C --> CI --> ARGO --> HASH --> ROLL
```

---

### 4.1 Route Parameter Reference

A route is one list item under `routes:` in `platform/gateways/<team>/values.yaml`. The `gateway:` block above that list is the shared default. A short route only names the public path, the verb, and who may call it:

```yaml
gateway:
  host: physical-trading.trading.lab.test
  apiId: physical-trading/time-series
  defaultBackend: http://timeseries:8080
  entra:
    defaultRole: TimeSeries.ReadWrite

routes:
  - endpoint: /time-series/{type}
    method: GET
    auth: dual
```

That entry publishes `GET https://physical-trading.trading.lab.test/time-series/{type}`. KrakenD forwards it to `http://timeseries:8080/time-series/{type}`. `{type}` stays in the path and is filled in by the caller (`/time-series/power`). The token audience is `physical-trading/time-series`. Entra callers must have the role `TimeSeries.ReadWrite`.

Leave a field out to keep the gateway default. Set it on the route only when this path differs from the other routes on the same host.

| Field | Required | If you leave it out | What it controls |
| :--- | :--- | :--- | :--- |
| `endpoint` | Yes | Helm has no path to publish. | Public path on `gateway.host`. Write path parameters as `{name}`. |
| `method` | No | The route accepts `GET` only. | One HTTP verb for this path. |
| `methods` | No | Helm uses `method`. | Several verbs for the same path, for example `[GET, POST]`. When this list is present, `method` is ignored. Each verb is a separate KrakenD endpoint with the same auth and backend. |
| `auth` | No | Callers may use a customer token or an Entra token (`dual`). | Who may call the path. Allowed values are `dual`, `token`, `entra`, and `none`. Any other value fails the Helm render. |
| `backendHost` | No | Traffic goes to `gateway.defaultBackend`. | Service URL, including scheme and port, such as `http://orders:8080`. Set this when the path is served by a different service than the rest of the gateway. |
| `backendUrl` | No | The upstream path is the same string as `endpoint`, including `{name}` parameters. | Path on `backendHost` when the public path and the service path differ. |
| `apiId` | No | Customer tokens must be issued for `gateway.apiId`. | Audience checked on customer tokens. A token for another audience is rejected. Used by `auth: token` and `auth: dual`. Set this when a second API shares the hostname. |
| `role` | No | Entra tokens must include `gateway.entra.defaultRole`. | App role required on an Entra access token. Used by `auth: entra` and `auth: dual`. Ignored for `auth: token` and `auth: none`. |

`auth` decides the headers the caller sends:

| `auth` | Caller sends | Gateway checks |
| :--- | :--- | :--- |
| `dual` | Header `User` with the customer id, plus either header `Token` (platform customer token) or `Authorization: Bearer` (Entra access token). | Customer token: audience is `apiId`, issuer is `https://<gateway.host>`, and `User` equals the token subject. Entra token: issuer is this tenant, and the token's `roles` include `role`. `gateway.entra.appId`, `gateway.entra.tenantId`, and a role are required or Helm fails. |
| `token` | Header `User` and header `Token` with the platform customer token. | Audience is `apiId`, issuer is `https://<gateway.host>`, and `User` equals the token subject. Entra settings are not required. |
| `entra` | Header `User` and `Authorization: Bearer` with an Entra access token. | Issuer is this tenant, and `roles` includes `role`. The same Entra settings as `dual` are required. A platform customer token is rejected. |
| `none` | No token and no `User` header. | Nothing. The path is public. |

Team B and Team C use `auth: token` only, so their values files have no `gateway.entra` block. Adding `auth: dual` or `auth: entra` there requires that block as well as a role.

---

### 4.2 Route Implementation Scenarios (Code Examples)

All route definitions below are added to `platform/gateways/<team>/values.yaml`.

#### Scenario 1: Dual Authentication (Custom Token OR Azure Entra ID)
Accepts either internal customer tokens or enterprise Entra ID access tokens on the same path.
```yaml
routes:
  - endpoint: /time-series/{type}/latest
    method: GET
    auth: dual
```
*(4 lines. Automatically maps path parameter `{type}`, checks signatures against local and Microsoft JWKS, validates CEL claims, and routes to `http://timeseries:8080/time-series/{type}/latest`).*

#### Scenario 2: Multi-Method Route (GET and POST on Same Path)
```yaml
routes:
  - endpoint: /time-series
    methods: [GET, POST]
    auth: dual
```
*(4 lines. Generates both GET and POST endpoint blocks in `krakend.json` with identical security policies).*

#### Scenario 3: Azure Entra ID Authentication Only
Requires callers to present an Azure Entra ID token issued for this API.
```yaml
routes:
  - endpoint: /time-series/export
    method: POST
    auth: entra
    role: TimeSeries.ReadWrite
```

#### Scenario 4: Custom CustomerToken Only
Requires callers to present a token minted by the platform's `token-controller`.
```yaml
routes:
  - endpoint: /time-series/batch
    method: POST
    auth: token
```

#### Scenario 5: Public Route (No Token Required)
Exposes an unauthenticated endpoint.
```yaml
routes:
  - endpoint: /ping
    method: GET
    auth: none
```

#### Scenario 6: Secondary API on Same Gateway Host (Audience Isolation)
Exposes a distinct business domain on an existing host with an isolated token audience:
```yaml
routes:
  - endpoint: /orders
    method: POST
    auth: dual
    apiId: physical-trading/orders
    backendHost: http://orders:8080
    backendUrl: /orders
```
*(A customer token issued for `physical-trading/time-series` will be rejected on `/orders` with HTTP 401 because the audience does not match).*

---

### 4.3 What Happens Behind the Scenes When You Add a Route

When you commit a change to `platform/gateways/<team>/values.yaml`:

1. **Helm Engine Data Structure Construction (`_helpers.tpl`)**:
   - The helper `krakend.configDict` constructs an in-memory dictionary tree.
   - For authenticated routes, it automatically injects:
     - `auth/validator` with the loopback `jwk_url` (`http://127.0.0.1:8080/.well-known/jwks.json`).
     - Allowed audiences (`apiId`, `api://<appId>`, `<appId>`).
     - Claim propagation rules (`sub` -> `X-Customer`, `iss` -> `X-Token-Issuer`, `azp` -> `X-Client-Id`).
     - Lua pre-modifier normalizing incoming `Token: <raw_jwt>` into `Authorization: Bearer <raw_jwt>`.
     - Lua endpoint modifier setting `X-Customer` from `User` when the issuer is Microsoft.
     - Common Expression Language (CEL) check:
       ```cel
       size(req_headers['User']) == 1 && size(req_headers['X-Customer']) == 1 && req_headers['User'][0] == req_headers['X-Customer'][0]
       ```
   - Formats clean JSON using `| toYaml | fromYaml | toPrettyJson`.

2. **ConfigMap & Deployment Generation**:
   - ConfigMap `<gateway-name>` receives the updated `krakend.json`.
   - The Deployment template computes:
     ```yaml
     checksum/config: {{ include "krakend.config" . | sha256sum }}
     ```

3. **Gitea Actions CI Validation**:
   - Workflow `.gitea/workflows/gateway-lint.yaml` runs `helm lint` and renders templates for `team-a`, `team-b`, and `team-c`, asserting that `version: 4` and valid endpoints exist.

4. **Argo CD Multi-Source Deployment**:
   - Application `gateway-<team>` detects the Git commit and applies the changes.
   - Because `checksum/config` changed, Kubernetes initiates a zero-downtime rolling update.
   - Traffic continues flowing to old pods until new pods pass `GET /__health`.

---

### 4.4 Backend Microservice Integration Guidelines

Upstream business applications (e.g., `services/team-a/timeseries/app.py`) follow standard integration rules:

1. **Identity & Ownership (`X-Customer`)**:
   - Do not trust customer identifiers in HTTP JSON bodies.
   - Read caller identity exclusively from the `X-Customer` header injected by KrakenD:
     ```python
     def caller(self):
         user = (self.headers.get("User") or "").strip()
         customer = (self.headers.get("X-Customer") or "").strip()
         return user if user else customer
     ```
   - First caller to write a record claims ownership. Subsequent writes by other callers return HTTP 409 Conflict; unauthorized GET requests return HTTP 404 Not Found.

2. **Revocation Check**:
   - Inspect `/etc/revoked` mounted from ConfigMap `gateway-revoked`:
     ```python
     def revoked(self):
         token = (self.headers.get("Token") or "").strip()
         if not token and "Authorization" in self.headers:
             auth = self.headers.get("Authorization", "")
             if auth.startswith("Bearer "):
                 token = auth[7:].strip()
         if not token:
             return False
         jti = extract_jti(token)
         if os.path.exists("/etc/revoked/revoked.json"):
             revoked_list = json.load(open("/etc/revoked/revoked.json"))
             return jti in revoked_list
         return False
     ```

3. **GDPR-Compliant Workload Logging**:
   - Business services must **never** log raw client IP addresses or JWT token strings.
   - Log structured JSON access records referencing `X-Request-ID`:
     ```python
     log_entry = {
         "log_type": "workload_access",
         "request_id": self.headers.get("X-Request-ID", "unknown"),
         "method": self.command,
         "path": self.path.split("?")[0],
         "status": code
     }
     sys.stdout.write(json.dumps(log_entry) + "\n")
     ```

---

## 5. Verification Runbooks & Operational Testing

### 5.1 Test 1: Verify Self-Served Loopback JWKS
Query the public gateway host. Verify that local public keys and Azure Entra ID public keys are returned:
```bash
curl -s "https://physical-trading.trading.lab.test/.well-known/jwks.json" | jq .
```
*Expected*: Returns a JSON object with `"keys": [...]` containing RSA keys for the team signer and Microsoft Entra ID.

---

### 5.2 Test 2: Custom CustomerToken End-to-End Call
Retrieve active token from Vault and test API access:
```bash
TOKEN=$(vault kv get -field=current secret/teams/team-a/tokens/physical-trading/time-series/acme)

curl -s -i -X POST "https://physical-trading.trading.lab.test/time-series" \
  -H "User: acme" \
  -H "Token: ${TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"type":"solar-nordic","instrument":"power","ts":1700000000,"value":124.5}'
```
*Expected*: HTTP `200 OK`. Ingress logs `log_type: "ingress_access"` with client IP, and backend logs `workload_access` with the matching `request_id`.

---

### 5.3 Test 3: Azure Entra ID Token Call
Acquire an access token from Entra ID and invoke the same endpoint:
```bash
AAD_TOKEN=$(curl -s -X POST "https://login.microsoftonline.com/${TENANT_ID}/oauth2/v2.0/token" \
  -d "client_id=${CLIENT_APP_ID}" \
  -d "client_secret=${CLIENT_SECRET}" \
  -d "scope=api://${API_APP_ID}/.default" \
  -d "grant_type=client_credentials" | jq -r .access_token)

curl -s -i -X POST "https://physical-trading.trading.lab.test/time-series" \
  -H "User: acme" \
  -H "Authorization: Bearer ${AAD_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"type":"wind-offshore","instrument":"power","ts":1700000001,"value":88.2}'
```
*Expected*: HTTP `200 OK`. Validates token against loopback JWKS, maps `User` via CEL, and stores data under owner `acme`.

---

### 5.4 Test 4: Real-Time Customer Revocation
Mark customer revoked and observe immediate denial:
```bash
# 1. Revoke acme in team-a
kubectl -n team-a patch customertoken acme-physical-trading-time-series --type=merge -p '{"spec":{"revoked":true}}'

# 2. Re-attempt call with prior token
curl -s -i -X POST "https://physical-trading.trading.lab.test/time-series" \
  -H "User: acme" \
  -H "Token: ${TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"type":"solar-nordic","instrument":"power","ts":1700000002,"value":125.0}'
```
*Expected*: HTTP `401 Unauthorized` with `{"error": "revoked"}`. Other customers (e.g. `globex`) continue to receive HTTP 200.

---

### 5.5 Test 5: Zero-Downtime Rolling Reload
Add a route to `platform/gateways/team-a/values.yaml`, push to Git, and observe pod rollout:
```bash
kubectl -n team-a get pods -w -l app.kubernetes.io/name=physical-trading-gateway
```
*Expected*: A new pod starts, completes readiness probe on `/__health`, enters `Running`, and only then does the old pod terminate. Zero dropped connections.

---

## 6. Summary of Architectural Decisions & Deliberate Exclusions

| Decision | Approach Adopted | Rationale |
| :--- | :--- | :--- |
| **Gateway Topology** | One KrakenD per team | Strict blast-radius isolation; eliminates shared key-leak risk. |
| **Route Management** | Reusable Helm Chart (`krakend-gateway`) | 4–6 lines of YAML per route; avoids operator runtime bugs and JSON escaping issues. |
| **Hot Reloads** | SHA-256 ConfigMap Pod Checksum | Native Kubernetes RollingUpdate with readiness probes; avoids manual restarts. |
| **JWKS Resolution** | In-pod Lua loopback endpoint | Eliminates auxiliary Python pods while overcoming KrakenD CE static `jwk_local_path` limitation. |
| **Audit Logging** | HAProxy edge logging + Dual-Stream Loki | Overcomes KrakenD CE 401/403 Lua blind spot; satisfies GDPR 7-day retention for raw IPs. |
| **Token Secrets** | HashiCorp Vault KV-v2 | Secrets never touch Git or K8s status; ephemeral ServiceAccount auth. |
| **Entra Egress** | Dedicated CronJob syncer | Respects Cilium world-443 egress deny while keeping Microsoft JWKS up to date. |

### Deliberate Non-Goals & Invariant Boundaries
- **No Shared Gateway Process**: Teams never share a KrakenD pod or signing certificate.
- **No Ingress per Upstream Service**: Upstream business microservices are only reachable via their team gateway (enforced by Cilium network policy `api-from-gateway`).
- **No JWKS on Business APIs**: Business microservices do not serve public keys or validate RSA signatures directly; identity enforcement occurs at KrakenD.
- **No Raw IPs in Workload Logs**: Microservices only log `workload_access` with `request_id`, never raw client IPs.
- **No Enterprise KrakenD Features**: The platform runs purely on KrakenD Community Edition 3.0.5 without requiring commercial licenses.

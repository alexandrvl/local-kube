# Implementation Design Plan: GitOps Helm Architecture for KrakenD Gateways

- **Status**: Implemented on `main` (2026-11-30)
- **Date**: 2026-11-30
- **Context**: Local Kubernetes Platform (`local-kubenrtetes`)
- **Applies to**: `platform/gateways/`, `gitops/apps/`, delivery teams (`team-a`, `team-b`, `team-c`)
- **Related Docs**: [Team API gateways (`docs/gateway.md`)](gateway.md), [ADR: Azure Entra ID Client Auth (`docs/adr-azure-entra-id-client-auth.md`)](adr-azure-entra-id-client-auth.md), [Platform Overview (`docs/k3s-platform-overview.md`)](k3s-platform-overview.md)

---

## 1. Executive Summary & Problem Framing

Currently, each delivery team (`team-a`, `team-b`, `team-c`) manages its API gateway using a monolithic ~500-line YAML file (e.g., `platform/gateways/team-a.yaml`). Within these files:
- The entire KrakenD configuration is embedded as an **unvalidated raw JSON string** (`krakend.json`) inside a ConfigMap.
- Adding a single route requires writing **40–50 lines of delicate JSON**, duplicating complex `auth/validator` structures, Lua modifiers, and CEL validation expressions.
- Gateway configuration, cert-manager signers, customer tokens, and backend business APIs (`timeseries`, `prices`, `customers-api`) are coupled into the same file.
- Because KrakenD compiles its routing graph at startup and does not support runtime config reloads, and because `subPath` volume mounts do not update live files in pods, developers must manually restart or delete gateway pods to apply changes.

### The Objective
Create a **declarative, Kubernetes-native GitOps Helm architecture** that allows developers to add new routes with authentication (Azure Entra ID, custom tokens, or dual authentication) in **4 to 6 lines of clean YAML**, while completely abstracting JSON escaping, Lua scripting, and CEL logic.

---

## 2. Critical Evaluation & Architectural Decisions

Before finalizing this design, we critically analyzed four key architectural dimensions:

### 2.1 Critical Decision 1: GitOps Helm vs. Custom Kubernetes Operator
We evaluated whether to build a custom Kubernetes Operator (reconciling a `GatewayRoute` CRD) versus a declarative GitOps Helm chart.

| Dimension | Custom Kubernetes Operator (`GatewayRoute` CRD) | Declarative GitOps Helm Component (Selected) |
| :--- | :--- | :--- |
| **Lines of code to add a route** | ~8 lines of CRD YAML | **4–6 lines of clean values YAML** |
| **Cluster runtime components** | Requires a new controller daemon running 24/7 with cluster/namespace RBAC | **Zero new pods or daemons**; uses existing Argo CD engine |
| **Failure modes** | Controller crashes, watch desyncs, partial reconciliations, desynced CRD status | **Zero runtime failure domain**; rendered and applied statically |
| **Validation timing** | Runtime discovery (invalid route causes operator errors after deployment) | **Shift-left validation** (syntax errors fail in CI/PR before hitting the cluster) |
| **Zero-downtime rolling restart** | Operator must issue Deployment patches at runtime | **Native via Helm pod template config-checksum annotation** |
| **Maintenance burden** | High (must maintain controller code, tests, webhook, image builds) | **Near zero** (standard Helm templates, tested via `helm lint`) |

**Critical Verdict**: **Do NOT build an operator.** An operator is only justified when routing state is created dynamically at runtime by ephemeral workloads. In this platform, routing is declarative infrastructure managed via GitOps. A standardized Helm chart provides identical (or better) developer ergonomics without introducing controller bugs, RBAC sprawl, or runtime failure domains.

---

### 2.2 Critical Decision 2: Why Not Replace KrakenD with Kubernetes Gateway API?
We evaluated replacing KrakenD with the upstream Kubernetes Gateway API (`gateway.networking.k8s.io`) using Cilium 1.20 or Envoy Gateway.

- **Multi-Issuer JWKS Aggregation**: The platform aggregates local cert-manager RSA keys and Microsoft Entra ID public keys behind a single loopback endpoint. Upstream Gateway API does not support local JWKS aggregation out of the box.
- **Custom Header Normalization**: External callers send `Token: <jwt>` (raw JWT without `Bearer` prefix) or standard `Authorization: Bearer <jwt>`.
- **CEL Cross-Header Enforcement**: Every request enforces `req_headers['User'] == req_headers['X-Customer']`, cross-referencing caller identity with the extracted token `sub` or `roles`.
- **Local Revocation Checking**: Real-time revocation checking against ConfigMap `gateway-revoked` requires forwarding the raw JWT token with its `jti`.

To achieve these in Envoy Gateway or Cilium would require complex custom `CiliumEnvoyConfig` filters, external authentication daemons (GEP-1494), or custom WebAssembly (Wasm) filters, resulting in **significantly higher complexity** than KrakenD. KrakenD Community Edition 3.0.5 natively excels at this pipeline.

---

### 2.3 Critical Decision 3: Eliminating JSON Escaping Bugs via Data Structure Construction
A common failure mode in Helm charts managing JSON configurations is raw string interpolation:
```text
{{/* ANTI-PATTERN: Prone to missing commas, escaping bugs, and JSON syntax errors */}}
"endpoints": [
  {{- range $i, $r := .Values.routes }}
  {{- if $i }},{{- end }}
  { "endpoint": "{{ $r.endpoint }}" }
  {{- end }}
]
```
**The Solution**: In our design, the Helm helper template (`_helpers.tpl`) constructs complete **Go dictionary and list structures in memory**, serializes them to YAML using `toYaml`, and converts to formatted JSON via `fromYaml | toPrettyJson`.
- In Go templates, raw `dict` evaluation prints the Go internal representation `map[...]`, which fails `fromYaml`. Piping `dict ... | toYaml` produces standard YAML text, allowing `fromYaml | toPrettyJson` to serialize it cleanly into JSON.
- Eliminates 100% of trailing comma bugs.
- Automatically escapes all special characters in strings, regexes, and Lua scripts.
- Guarantees that the generated `krakend.json` is always valid JSON.

---

### 2.4 Critical Decision 4: Automated Zero-Downtime Rolling Restarts
KrakenD compiles its routing graph at startup and does not support runtime hot-reloads (`SIGHUP` is not implemented). Furthermore, Kubernetes `subPath` volume mounts do not update files when ConfigMaps change.

**The Solution**:
The gateway `Deployment` template includes a SHA-256 hash of the generated ConfigMap in its pod template annotations:
```yaml
spec:
  template:
    metadata:
      annotations:
        checksum/config: {{ include "krakend.config" . | sha256sum }}
```
When any route or authentication setting changes in Git:
1. Argo CD syncs the updated ConfigMap and Deployment.
2. The pod template annotation changes, triggering a native Kubernetes `RollingUpdate`.
3. Kubernetes launches a new KrakenD pod with the updated configuration.
4. The readiness probe (`/__health`) ensures the new instance is serving traffic before HAProxy routes requests to it.
5. The old pod is terminated. **Zero requests are dropped, zero downtime is incurred, and no manual pod deletions are required.**

---

## 3. Architecture & Repository Layout

### 3.1 Separation of Concerns
Currently, `team-a.yaml` mixes four distinct layers. We decouple them into dedicated, single-responsibility files:

```
platform/gateways/
├── charts/
│   └── krakend-gateway/                # Reusable Platform Helm Chart (Gateway only)
│       ├── Chart.yaml
│       ├── values.yaml                 # Defaults & documentation
│       └── templates/
│           ├── _helpers.tpl            # JSON data structure builders & CEL rules
│           ├── configmap.yaml          # Renders krakend.json & jwks.lua
│           ├── deployment.yaml         # KrakenD 3.0.5 with rolling restart hash
│           ├── service.yaml            # Port 8080 Service
│           └── ingress.yaml            # HAProxy Ingress with cert-manager TLS
│
├── team-a/
│   ├── values.yaml                     # Team A gateway configuration & routes (CLEAN)
│   └── manifests/                      # Non-gateway team-a resources
│       ├── signer.yaml                 # Certificate/physical-trading-signer
│       ├── controller.yaml             # Deployment/token-controller & RBAC
│       ├── service.yaml                # Deployment & Service for timeseries API
│       └── tokens.yaml                 # CustomerToken resources (acme, globex)
│
├── team-b/                             # Same structure for team-b (prices)
└── team-c/                             # Same structure for team-c (customers-api)
```

**Resource Boundaries**:
- The reusable chart **only** manages the Gateway runtime (`ConfigMap`, `Deployment`, `Service`, `Ingress`).
- Business services (`timeseries`, etc.), signers, token controllers, and `CustomerToken` instances are decoupled into `manifests/` and remain standard plain Kubernetes manifests.

---

### 3.2 Argo CD GitOps Integration (Multi-Source Pattern)
Rather than relying on local Helm subchart `file://` dependencies (which require running `helm dependency build` and committing `.tgz` archives to Git), we leverage the **Argo CD Multi-Source Pattern** already proven in this cluster for HAProxy (`gitops/apps/haproxy.yaml`):

```yaml
# gitops/apps/gateway-team-a.yaml
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata:
  name: gateway-team-a
  namespace: argocd
spec:
  project: default
  sources:
    - repoURL: http://gitea.gitea.svc.cluster.local:3000/labadmin/local-kubenrtetes.git
      targetRevision: main
      path: platform/gateways/charts/krakend-gateway
      helm:
        valueFiles:
          - $values/platform/gateways/team-a/values.yaml
        releaseName: physical-trading-gateway
    - repoURL: http://gitea.gitea.svc.cluster.local:3000/labadmin/local-kubenrtetes.git
      targetRevision: main
      ref: values
  destination:
    server: https://kubernetes.default.svc
    namespace: team-a
  syncPolicy:
    automated:
      prune: true
      selfHeal: true
    syncOptions:
      - CreateNamespace=true
      - ServerSideApply=true
```

**Benefits**:
- **Zero Build Steps**: No `helm dependency build` or `.tgz` binary packages committed to git.
- **Blast Radius Containment**: A configuration error by Team A cannot block or desynchronize Team B or Team C.
- **Independent Team Lifecycle**: Teams deploy and sync their gateways independently.

---

## 4. Developer Experience: Adding Routes in Minimum Lines of Code

### 4.1 Base Team Gateway Configuration (`team-a/values.yaml`)
Configured once per team:

```yaml
gateway:
  name: physical-trading-gateway
  host: physical-trading.trading.lab.test
  apiId: physical-trading/time-series
  defaultBackend: http://timeseries:8080
  entra:
    tenantId: "96018357-a530-41bf-9249-6ef99e0c0e96"
    appId: "859328fd-204a-49e5-8ff4-0a952b1b4222"
    defaultRole: "TimeSeries.ReadWrite"

ingress:
  name: physical-trading          # Matches existing Ingress name to avoid collisions
  tlsSecretName: physical-trading-tls
```

*(Note: For teams using only Custom Tokens like Team B and Team C, `gateway.entra` is completely omitted without causing errors).*

---

### 4.2 Adding Routes (Declarative Route Matrix)

#### Case 1: Dual Authentication (Accepts Custom Tokens OR Azure Entra ID)
**Lines of code: 4 lines**
```yaml
routes:
  - endpoint: /time-series/{type}/latest
    method: GET
    auth: dual
```
*(Backend URL and host automatically default to `defaultBackend` and `endpoint`).*

#### Case 2: Multi-Method Route (Accepts Both GET and POST on the Same Path)
**Lines of code: 4 lines**
```yaml
routes:
  - endpoint: /time-series
    methods: [GET, POST]
    auth: dual
```
*(The chart automatically creates both KrakenD endpoint entries without code duplication).*

#### Case 3: Azure Entra ID Authentication Only
**Lines of code: 4 lines**
```yaml
routes:
  - endpoint: /time-series/export
    method: POST
    auth: entra
```

#### Case 4: Custom Lab Token Authentication Only
**Lines of code: 4 lines**
```yaml
routes:
  - endpoint: /time-series/batch
    method: POST
    auth: token
```

#### Case 5: Public Route (No Token Required)
**Lines of code: 4 lines**
```yaml
routes:
  - endpoint: /health-public
    method: GET
    auth: none
```

#### Case 6: Adding a New Secondary API on the Same Gateway
Per `docs/gateway.md`, multiple APIs can share a single gateway while enforcing distinct token audiences:
**Lines of code: 6 lines**
```yaml
routes:
  - endpoint: /orders
    method: POST
    apiId: physical-trading/orders   # Overrides default gateway.apiId
    backendHost: http://orders:8080
    auth: token
```

---

## 5. Detailed Specification of the Reusable Helm Chart

### 5.1 `Chart.yaml`
```yaml
apiVersion: v2
name: krakend-gateway
description: Reusable declarative KrakenD API Gateway with native Token and Entra ID auth
type: application
version: 1.0.0
appVersion: "3.0.5"
```

---

### 5.2 `templates/_helpers.tpl` (The Core Engine)
This template constructs the dictionary tree in memory, serializes to YAML, and renders formatted JSON safely.

```yaml
{{/*
Construct the complete KrakenD root configuration map and serialize to valid YAML
*/}}
{{- define "krakend.configDict" -}}
{{- $gw := .Values.gateway -}}
{{- $entra := default dict $gw.entra -}}
{{- $endpoints := list -}}

{{/* 1. Dynamic JWKS loopback endpoint */}}
{{- $jwksEndpoint := dict
  "endpoint" "/.well-known/jwks.json"
  "method" "GET"
  "output_encoding" "no-op"
  "extra_config" (dict
    "modifier/lua-proxy" (dict
      "sources" (list "/etc/krakend/jwks.lua")
      "allow_open_libs" true
      "post" "local r = response.load(); local body = merged_jwks(); r:body(body); r:statusCode(200); r:headers('Content-Type', 'application/json'); r:headers('Content-Length', tostring(#body)); r:isComplete(true)"
    )
  )
  "backend" (list (dict
    "url_pattern" "/__health"
    "host" (list "http://127.0.0.1:8080")
    "encoding" "no-op"
  ))
-}}
{{- $endpoints = append $endpoints $jwksEndpoint -}}

{{/* 2. User-declared routes */}}
{{- range .Values.routes -}}
  {{- $r := . -}}
  {{- $authMode := default "dual" $r.auth -}}
  {{- $backendHost := default $gw.defaultBackend $r.backendHost -}}
  {{- $backendUrl := default $r.endpoint $r.backendUrl -}}
  {{- $apiId := default $gw.apiId $r.apiId -}}
  {{- $role := default (default "" $entra.defaultRole) $r.role -}}

  {{/* Normalize methods to a list (supports 'method: GET' or 'methods: [GET, POST]') */}}
  {{- $methods := list (default "GET" $r.method) -}}
  {{- if $r.methods -}}
    {{- $methods = $r.methods -}}
  {{- end -}}

  {{- range $method := $methods -}}
    {{- $endpointDict := dict
      "endpoint" $r.endpoint
      "method" $method
      "input_headers" (list "User" "X-Customer" "Token" "Authorization")
      "output_encoding" "no-op"
      "backend" (list (dict
        "url_pattern" $backendUrl
        "method" $method
        "host" (list $backendHost)
        "encoding" "no-op"
      ))
    -}}

    {{/* Inject Authentication when not 'none' */}}
    {{- if ne $authMode "none" -}}
      {{- $extraConfig := dict -}}
      {{- $audiences := list -}}

      {{- if or (eq $authMode "token") (eq $authMode "dual") -}}
        {{- $audiences = append $audiences $apiId -}}
      {{- end -}}
      {{- if or (eq $authMode "entra") (eq $authMode "dual") -}}
        {{- if not $entra.appId -}}
          {{- fail (printf "gateway.entra.appId must be set for route %s with auth mode %s" $r.endpoint $authMode) -}}
        {{- end -}}
        {{- $audiences = append $audiences (printf "api://%s" $entra.appId) -}}
        {{- $audiences = append $audiences $entra.appId -}}
      {{- end -}}

      {{- $_ := set $extraConfig "auth/validator" (dict
        "alg" "RS256"
        "jwk_url" "http://127.0.0.1:8080/.well-known/jwks.json"
        "disable_jwk_security" true
        "cache" true
        "cache_duration" 60
        "failed_jwk_key_cooldown" "10s"
        "audience" $audiences
        "propagate_claims" (list
          (list "sub" "X-Customer")
          (list "iss" "X-Token-Issuer")
          (list "azp" "X-Client-Id")
          (list "appid" "X-Client-Id-v1")
        )
      ) -}}

      {{/* Lua modifier for Entra ID caller mapping */}}
      {{- if or (eq $authMode "entra") (eq $authMode "dual") -}}
        {{- $_ := set $extraConfig "modifier/lua-endpoint" (dict
          "pre" (printf "local c = ctx.load(); local iss = c:headers('X-Token-Issuer'); if iss == 'https://login.microsoftonline.com/%s/v2.0' or iss == 'https://sts.windows.net/%s/' then local user = c:headers('User'); if user ~= nil and user ~= '' then c:headers('X-Customer', user) end end;" $entra.tenantId $entra.tenantId)
        ) -}}
      {{- end -}}

      {{/* CEL Validation Expressions */}}
      {{- $celChecks := list -}}
      {{/* Rule 1: User header must match validated X-Customer */}}
      {{- $celChecks = append $celChecks (dict "check_expr" "size(req_headers['User']) == 1 && size(req_headers['X-Customer']) == 1 && req_headers['User'][0] == req_headers['X-Customer'][0]") -}}

      {{/* Rule 2: Issuer and Role checks */}}
      {{- if eq $authMode "token" -}}
        {{- $celChecks = append $celChecks (dict "check_expr" (printf "JWT.iss == 'https://%s'" $gw.host)) -}}
      {{- else if eq $authMode "entra" -}}
        {{- $celChecks = append $celChecks (dict "check_expr" (printf "(JWT.iss == 'https://login.microsoftonline.com/%s/v2.0' || JWT.iss == 'https://sts.windows.net/%s/') && has(JWT.roles) && '%s' in JWT.roles" $entra.tenantId $entra.tenantId $role)) -}}
      {{- else if eq $authMode "dual" -}}
        {{- $celChecks = append $celChecks (dict "check_expr" (printf "JWT.iss == 'https://%s' || ((JWT.iss == 'https://login.microsoftonline.com/%s/v2.0' || JWT.iss == 'https://sts.windows.net/%s/') && has(JWT.roles) && '%s' in JWT.roles)" $gw.host $entra.tenantId $entra.tenantId $role)) -}}
      {{- end -}}

      {{- $_ := set $extraConfig "validation/cel" $celChecks -}}
      {{- $_ := set $endpointDict "extra_config" $extraConfig -}}
    {{- end -}}

    {{- $endpoints = append $endpoints $endpointDict -}}
  {{- end -}}
{{- end -}}

{{/* Serialize root object to YAML string */}}
{{- dict
  "version" 4
  "name" $gw.name
  "port" 8080
  "timeout" "5s"
  "extra_config" (dict
    "modifier/lua-endpoint" (dict
      "pre" "local c = ctx.load(); local tok = c:headers('Token'); local auth = c:headers('Authorization'); if tok ~= nil and tok ~= '' and (auth == nil or auth == '') then c:headers('Authorization', 'Bearer ' .. tok) end;"
    )
  )
  "endpoints" $endpoints
| toYaml -}}
{{- end -}}

{{/* Parse YAML into Go structure and serialize cleanly to formatted JSON */}}
{{- define "krakend.config" -}}
{{- include "krakend.configDict" . | fromYaml | toPrettyJson -}}
{{- end -}}
```

---

### 5.3 `templates/configmap.yaml`
```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: {{ .Values.gateway.name }}
  namespace: {{ .Release.Namespace }}
data:
  jwks.lua: |
    local function read_keys(path)
      local f = io.open(path, "r")
      if not f then
        return nil
      end
      local content = f:read("*a")
      f:close()
      if not content or content == "" then
        return nil
      end
      content = content:gsub("%s+", "")
      local inner = content:match('"keys":%[(.*)%]')
      if inner and inner:match("%S") then
        return inner
      end
      return nil
    end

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
  krakend.json: |
{{ include "krakend.config" . | indent 4 }}
```

---

### 5.4 `templates/deployment.yaml`
```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: {{ .Values.gateway.name }}
  namespace: {{ .Release.Namespace }}
spec:
  replicas: {{ default 1 .Values.replicaCount }}
  strategy:
    type: RollingUpdate
    rollingUpdate:
      maxSurge: 1
      maxUnavailable: 0
  selector:
    matchLabels:
      app.kubernetes.io/name: {{ .Values.gateway.name }}
  template:
    metadata:
      labels:
        app.kubernetes.io/name: {{ .Values.gateway.name }}
        app.kubernetes.io/component: gateway
      annotations:
        checksum/config: {{ include "krakend.config" . | sha256sum }}
    spec:
      nodeSelector:
        kubernetes.io/hostname: k3s-agent
      containers:
        - name: krakend
          image: docker.io/library/krakend:3.0.5
          args: ["run", "-c", "/etc/krakend/krakend.json"]
          env:
            - name: USAGE_DISABLE
              value: "1"
          ports:
            - name: http
              containerPort: 8080
          readinessProbe:
            httpGet:
              path: /__health
              port: http
            initialDelaySeconds: 3
            periodSeconds: 2
          resources:
            requests:
              cpu: 20m
              memory: 48Mi
            limits:
              memory: 128Mi
          securityContext:
            runAsNonRoot: true
            runAsUser: 1000
            allowPrivilegeEscalation: false
            capabilities:
              drop: ["ALL"]
          volumeMounts:
            - name: config
              mountPath: /etc/krakend/krakend.json
              subPath: krakend.json
              readOnly: true
            - name: config
              mountPath: /etc/krakend/jwks.lua
              subPath: jwks.lua
              readOnly: true
            - name: local-jwks
              mountPath: /etc/jwks
              readOnly: true
            - name: entra-jwks
              mountPath: /etc/entra-jwks
              readOnly: true
      volumes:
        - name: config
          configMap:
            name: {{ .Values.gateway.name }}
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

### 5.5 `templates/service.yaml` & `templates/ingress.yaml`
```yaml
apiVersion: v1
kind: Service
metadata:
  name: {{ .Values.gateway.name }}
  namespace: {{ .Release.Namespace }}
spec:
  selector:
    app.kubernetes.io/name: {{ .Values.gateway.name }}
  ports:
    - name: http
      port: 8080
      targetPort: http
---
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: {{ default .Values.gateway.name (index .Values "ingress" "name") }}
  namespace: {{ .Release.Namespace }}
  annotations:
    cert-manager.io/cluster-issuer: platform-ca
spec:
  ingressClassName: haproxy
  tls:
    - hosts:
        - {{ .Values.gateway.host }}
      secretName: {{ default (printf "%s-tls" .Values.gateway.name) (index .Values "ingress" "tlsSecretName") }}
  rules:
    - host: {{ .Values.gateway.host }}
      http:
        paths:
          - path: /
            pathType: Prefix
            backend:
              service:
                name: {{ .Values.gateway.name }}
                port:
                  number: 8080
```

---

## 6. Shift-Left Validation & Testing Strategy

To ensure broken configurations never reach the cluster, we implement automated validation:

### 6.1 Gitea Actions Workflow (`.gitea/workflows/gateway-lint.yaml`)
On every pull request modifying `platform/gateways/**`:

```yaml
name: Gateway Lint & Config Validation
on:
  pull_request:
    paths:
      - "platform/gateways/**"

jobs:
  validate:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4

      - name: Install Helm & Python YAML
        run: |
          which helm || (curl -s https://raw.githubusercontent.com/helm/helm/main/scripts/get-helm-3 | bash)
          python3 -m pip install --quiet pyyaml

      - name: Lint Helm Chart
        run: |
          helm lint platform/gateways/charts/krakend-gateway

      - name: Validate Generated KrakenD JSON for All Teams
        run: |
          for team in team-a team-b team-c; do
            echo "==> Rendering and checking ${team}..."
            helm template test platform/gateways/charts/krakend-gateway -f platform/gateways/${team}/values.yaml > /tmp/${team}.yaml
            
            # Extract JSON and validate syntax
            python3 -c '
          import yaml, json, sys
          docs = list(yaml.safe_load_all(open("/tmp/'${team}'.yaml")))
          for d in docs:
              if d and d.get("kind") == "ConfigMap" and "krakend.json" in d.get("data", {}):
                  cfg = json.loads(d["data"]["krakend.json"])
                  assert cfg["version"] == 4, "Invalid version"
                  assert len(cfg["endpoints"]) >= 1, "Missing endpoints"
                  print("SUCCESS: Valid KrakenD JSON rendered for '${team}'")
          '
          done
```

---

## 7. Migration Plan & Rollout Strategy

To execute this transition safely with zero platform downtime:

```mermaid
flowchart TD
  p1[Phase 1: Build & Lint Reusable Helm Chart in platform/gateways/charts/krakend-gateway]
  p2[Phase 2: Decouple team manifests into values.yaml + separated manifests/]
  p3[Phase 3: Verify dry-run parity between old and new generated krakend.json]
  p4[Phase 4: Create independent Argo CD applications using Multi-Source pattern]
  p5[Phase 5: Deploy Team A via Argo CD; verify live API traffic & zero-downtime rolling reload]
  p6[Phase 6: Roll out to Team B and Team C; delete legacy monolithic YAMLs]

  p1 --> p2 --> p3 --> p4 --> p5 --> p6
```

### Phase 1: Reusable Chart Implementation
Create `platform/gateways/charts/krakend-gateway/` with the templates and helpers specified above. Validate with `helm lint`.

### Phase 2: Decouple Team Manifests
For each team (`team-a`, `team-b`, `team-c`):
- Move non-gateway resources (`signer.yaml`, `controller.yaml`, `service.yaml`, `tokens.yaml`) into `platform/gateways/<team>/manifests/`.
- Create `values.yaml` containing the team's gateway parameters and route list.

### Phase 3: Parity Verification
Render the Helm chart against `team-a/values.yaml` and compare the resulting `krakend.json` with the existing ConfigMap in `platform/gateways/team-a.yaml`:
- Verify exact match of CEL expressions.
- Verify exact match of audiences (`physical-trading/time-series`, `api://859328fd...`, `859328fd...`).
- Verify exact match of Lua modifiers.

### Phase 4: Argo CD Multi-Source Deployment
Create `gitops/apps/gateway-team-a.yaml` using the multi-source pattern. Argo CD syncs without needing subchart builds or packaging steps.

### Phase 5: Production Verification & Zero-Downtime Rollout
1. Sync `gateway-team-a`. Kubernetes executes a rolling update of `physical-trading-gateway`.
2. Execute the verification test runbook:
   - Call `GET /.well-known/jwks.json` -> 200 OK.
   - Call `POST /time-series` with Custom Token -> 200 OK.
   - Call `POST /time-series` with Azure Entra ID token -> 200 OK.
   - Add a test route to `values.yaml`, push to Git, observe automated zero-downtime rolling reload.

### Phase 6: Team B & Team C Rollout
Apply the same decoupled values structure to `team-b` (prices) and `team-c` (customers-api). Delete legacy monolithic files (`platform/gateways/team-*.yaml`).

---

## 8. Summary of Benefits

1. **Massive Code Reduction**:
   - Adding a new route with authentication drops from **~50 lines of delicate JSON to 4–6 lines of clean YAML**.
2. **Zero Maintenance Burden**:
   - No custom operators, no daemon pods, and no control-loop failure domains.
3. **100% Elimination of Syntax Bugs**:
   - Safe in-memory data structure construction using `| toYaml` and `toPrettyJson` prevents trailing commas and escaping errors.
4. **Automated Zero-Downtime Reloads**:
   - ConfigMap SHA-256 hash automatically triggers rolling updates with zero dropped connections.
5. **Decoupled Architecture**:
   - Business services, signers, and token controllers are cleanly separated from API gateway routing.

---

## 9. Implementation notes (2026-11-30)

The chart, team values, and Argo CD Applications in this repository follow the layout above. Three details differ from the template sketches in sections 5 and 6, because the rendered `krakend.json` was required to match the configs that were already serving traffic:

- `auth: token` keeps `auth_header_name: Token`, `issuer`, and a single `propagate_claims` pair. The sketch's CEL issuer check would turn an issuer mismatch into KrakenD's CEL abort instead of the validator's 401. `auth: entra` and `auth: dual` follow the sketch, including the service-level `Token` to `Authorization` copy. That block is omitted when every route is `token`.
- `gateway.krakendName` is the `name` field inside `krakend.json` (`physical-trading`, `energy-prices`, `customers`). `gateway.name` remains the Deployment, Service, and ConfigMap name.
- Non-gateway objects are Applications `team-a-workloads`, `team-b-workloads`, and `team-c-workloads`. Application `gateways` syncs only the top-level file `platform/gateways/crd.yaml`. Argo CD does not recurse into that directory unless `directory.recurse` is set, and setting `recurse: false` does not round-trip through the Application API. The Application does not prune.
- `.gitea/workflows/gateway-lint.yaml` runs on the lab runner image `docker:27-cli`. It installs Python from Alpine and Helm 3.16.4 in that container. It does not run Helm through the host Docker socket: that socket would mount the job path on the host, where the checkout is not present. It does not use `actions/checkout`. The job runs on pull requests and on pushes to `main`.

`helm template` output for team-a, team-b, and team-c was compared to the previous ConfigMaps. The `krakend.json` documents match, and `jwks.lua` matches.

# ADR: API Gateway Security & GDPR Compliance: Dedicated Infrastructure Logging Architecture

- **Status**: Accepted (implemented 2026-11-30)
- **Date**: 2026-11-30
- **Context**: Local Kubernetes Platform (`local-kubenrtetes`)
- **Applies to**: `platform/haproxy/`, `platform/gateways/`, `platform/alloy/`, `platform/observability/`, `services/team-*`
- **Related Docs**: [Team API gateways (`docs/gateway.md`)](gateway.md), [Azure Entra ID Client Auth (`docs/adr-azure-entra-id-client-auth.md`)](adr-azure-entra-id-client-auth.md), [Platform Overview (`docs/k3s-platform-overview.md`)](k3s-platform-overview.md)

---

## 1. Context and Problem Statement

In enterprise environments, security operations (SecOps / SOC) and compliance/privacy officers (DPO / Legal) impose seemingly conflicting requirements on the API Gateway and Ingress layers:

1. **Enterprise Security Requirements**:
   - **100% Request Auditability**: Every incoming request across perimeter ingress and API gateways must be logged (method, path, status code, latency, caller identity).
   - **Perimeter Forensic Attribution**: Real, unmasked client IP addresses, ports, and TLS handshake parameters must be logged to detect, trace, and mitigate DDoS, credential stuffing, protocol exploits, and unauthorized API probing.
   - **Request Correlation & Non-Repudiation**: A distributed correlation identifier (`X-Request-ID` or W3C `traceparent`) must be injected at the edge and propagated end-to-end across all microservices.
   - **Credential Hygiene**: Authorization credentials (`Bearer <JWT>`, `Token: <token>`, passwords) must never leak into log aggregators (CWE-532).

2. **GDPR / Privacy Constraints (Regulation (EU) 2016/679)**:
   - **IP Addresses as Personal Data**: Under Recital 30 and the CJEU *Breyer* ruling (Case C-582/14), static and dynamic IP addresses are classified as personal data whenever they can be linked to an individual.
   - **Data Minimization (Art. 5(1)(c))**: Processing must be limited to what is strictly necessary. Broad retention of full IPs for general analytics or development is unlawful.
   - **Storage Limitation (Art. 5(1)(e))**: Personal data cannot be retained indefinitely. High-resolution security logs with raw IPs require a justifiable, time-bounded retention period (e.g. 7–14 days).
   - **Integrity and Confidentiality (Art. 5(1)(f)) & Security of Processing (Art. 32)**: Access to raw IP logs must be strictly controlled through Role-Based Access Control (RBAC). General developers and non-security staff must not have unrestricted access to perimeter traffic logs.

### The Objective
Design and document an enterprise-ready, GDPR-compliant architecture that satisfies both security forensic requirements and privacy laws, specifically detailing how to capture **raw IP addresses in a dedicated infrastructure logging store** while maintaining privacy-preserving workload logging for application teams.

---

## 2. Codebase Audit & Critical Review of Current Architecture

A comprehensive analysis of the existing repository revealed five critical gaps:

```
[ External Client ]
        │ (HostPort 80/443)
        ▼
┌────────────────────────────────────────────────────────────────────────┐
│ HAProxy Ingress (DaemonSet)                                            │
│ • GAP 1: Access logs are completely DISABLED by default               │
│ • GAP 2: Omits X-Request-ID correlation headers                        │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │ (ClusterIP HTTP)
                                    ▼
┌────────────────────────────────────────────────────────────────────────┐
│ KrakenD CE 3.0.5 Gateways (team-a, team-b, team-c)                     │
│ • GAP 3: 401/403 Blind Spot in Lua; access_log_format is EE-only       │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │ (ClusterIP HTTP)
                                    ▼
┌────────────────────────────────────────────────────────────────────────┐
│ Backend Python Microservices (timeseries, prices, customers)           │
│ • GAP 4: Suppress all HTTP logging via def log_message(): return       │
└────────────────────────────────────────────────────────────────────────┘

Logging Infrastructure:
┌────────────────────────────────────────────────────────────────────────┐
│ Grafana Alloy & Loki 3.7.10                                            │
│ • GAP 5: Alloy lacks sanitization; Loki lacks compactor retention &   │
│          runs single-tenant (auth_enabled: false)                      │
└────────────────────────────────────────────────────────────────────────┘
```

### Gap 1: Ingress Access Logging is Disabled (`platform/haproxy/values.yaml`)
In `platform/haproxy/values.yaml`, HAProxy runs as a DaemonSet with `hostPort: true`, but `controller.config` only contains `ssl-redirect: "false"`. The `syslog-server` directive is omitted. Consequently, **HAProxy drops 100% of perimeter access logs**. There is zero edge visibility into traffic volume, TLS ciphers, or ingress rejections.

### Gap 2: The KrakenD CE 401/403 Audit Blind Spot
KrakenD Community Edition 3.0.5 does not support custom JSON access log formatting (`access_log_format` is an Enterprise-only feature). Attempting to use KrakenD's Lua post-modifier (`modifier/lua-endpoint` `post`) to generate audit logs creates a major security vulnerability:
- In KrakenD's Gin pipeline, `auth/validator` (`krakend-jose`) and `validation/cel` execute *before* proxy and post-modifiers.
- When a client sends an invalid, expired, or unauthorized token, `krakend-jose` aborts the request immediately with `401 Unauthorized`.
- **The post-endpoint Lua hook never executes.**
- Therefore, relying on KrakenD Lua for audit logs creates a complete blind spot for unauthorized probes, brute-force attacks, and token tampering. Edge logging at HAProxy is required to capture every transaction.

### Gap 3: Backend Microservice Log Suppression
All three backend microservices (`services/team-a/timeseries/app.py`, `team-b/prices/app.py`, `team-c/customers/app.py`) explicitly suppress HTTP access logs:
```python
def log_message(self, fmt, *args):
    return
```
No audit records or request IDs are logged by upstream business applications.

### Gap 4: Alloy Ingestion Pipeline Passthrough (`platform/alloy/values.yaml`)
Alloy scrapes Kubernetes pod stdout/stderr via `loki.source.kubernetes "pods"` and forwards directly to `loki.write`. There are no `loki.process` stages. If an application logs a `Bearer <token>` header or stack trace with credentials, it is stored in plaintext in Loki without redaction.

### Gap 5: Single-Tenant Loki with Indefinite Retention (`platform/observability/loki.yaml`)
Loki operates in single-tenant mode (`auth_enabled: false`). Furthermore, `compactor.retention_enabled` is absent. Logs remain on disk indefinitely until storage is exhausted, violating GDPR Article 5(1)(e). Any user with Grafana access can query all logs across the cluster, violating Article 5(1)(f).

### Cloudflare Tunnel Evaluation
Introducing Cloudflare Tunnel (`cloudflared`) allows closing inbound host ports 80/443 on Kubernetes nodes:
- **Advantage**: Zero inbound open ports; Cloudflare handles DDoS and perimeter WAF.
- **Security Prerequisite**: HAProxy must not blindly trust `CF-Connecting-IP` without restricting access strictly to the `cloudflared` pod (enforced via CiliumNetworkPolicy).
- **Environment Context**: In a local Multipass/k3s lab resolving `*.lab.test`, routing local traffic through Cloudflare introduces an external Internet dependency, WAN latency, and breaks offline setups. Thus, in-cluster HAProxy logging must function natively regardless of whether traffic arrives via host ports or a tunnel.

---

## 3. Decision: Dual-Stream Multi-Tenant Architecture

To satisfy both SecOps attribution requirements and GDPR privacy limits, we adopt a **Dual-Stream, Multi-Tenant Logging Architecture**:

1. **Capture Raw Client IPs at HAProxy (Edge)**:
   - HAProxy emits structured JSON access logs containing the unmasked client IP (`%ci`), client port (`%cp`), TLS version (`%sslv`), HTTP status (`%ST`), and generates a unique `X-Request-ID` (`uuid()`).
2. **Segregate Logs into an Isolated Infrastructure Store ("Separate Infra Loki Place")**:
   - Enable Loki multi-tenancy (`auth_enabled: true`).
   - Define two distinct logical tenants in Loki:
     - **Tenant 1: `infra-security`**: Receives HAProxy perimeter access logs containing raw client IPs and network telemetry. Governed by a **strict 7-day (168h)** compactor retention TTL. Access is restricted to SOC/SecOps via Grafana RBAC.
     - **Tenant 2: `workloads`**: Receives team microservice and application logs. Governed by standard **90-day (2160h)** retention. Open to development teams.
3. **Route and Redact via Grafana Alloy**:
   - Alloy acts as the security router:
     - Directs logs matching `namespace="ingress"` to tenant `infra-security`.
     - Directs all other logs to tenant `workloads`.
     - Applies a mandatory `loki.process` stage to scrub JWTs and Bearer tokens matching regex patterns.
4. **End-to-End Correlation**:
   - HAProxy injects `X-Request-ID` into every HTTP request. KrakenD and backend microservices propagate this header. If an incident is detected, SecOps correlates the short-lived raw IP log with application logs using the `request_id` without requiring raw IPs in application logs.

```
                   [ External Client ]
                            │
                            ▼
              ┌───────────────────────────┐
              │      HAProxy Ingress      │
              │  • Logs RAW Client IP     │
              │  • Injects X-Request-ID   │
              └─────────────┬─────────────┘
                            │ Container stdout (JSON)
                            ▼
              ┌───────────────────────────┐
              │       Grafana Alloy       │
              │  Pipeline Router:         │
              │  Matches namespace=ingress│
              └──────┬─────────────┬──────┘
                     │             │
   Tenant: infra-security          │ Tenant: workloads
   (Raw IPs, TLS, Perim)           │ (Masked IPs, App Logs)
                     │             │
                     ▼             ▼
   ┌───────────────────────┐   ┌───────────────────────┐
   │   LOKI INFRA STREAM   │   │   LOKI APP STREAM     │
   │  • Retention: 7 DAYS  │   │  • Retention: 90 DAYS │
   │  • Raw Client IP      │   │  • Masked IP (/24)    │
   │  • Access: SOC / Sec  │   │  • Access: Devs / Ops │
   └───────────────────────┘   └───────────────────────┘
```

---

## 4. Implementation Specifications

### Phase 1: HAProxy Ingress (`platform/haproxy/`)

Controller 3.4.1 (chart 1.57.1) removed `frontend-config-snippet` (`version_max: 3.2`). A ConfigMap `log-format` is wrapped in single quotes, and a backslash in that string is copied into the log, so the JSON format is not expressed that way. `http-request` is not a ConfigMap key. The Defaults custom resource does accept `log_format` and does not push `http_request_rule_list`. The rules go on a Frontend custom resource, referenced by `cr-frontend-http` and `cr-frontend-https`.

`platform/haproxy/values.yaml` sets `syslog-server` to stdout, raw framing, facility daemon, length 8192, and points the controller at:

- `cr-defaults: ingress/edge-defaults`
- `cr-frontend-http: ingress/edge-frontend`
- `cr-frontend-https: ingress/edge-frontend`

`platform/haproxy/manifests/defaults.yaml` sets the log format. The value is a single-quoted HAProxy string whose double quotes are literal, so stdout is one JSON object. `request_id` is `%[var(txn.rid)]`. `http_path` is `%[var(txn.path)]`, which the controller already fills with the path.

`platform/haproxy/manifests/frontend.yaml` keeps a caller-supplied `X-Request-ID` and otherwise mints `%[uuid()]`, then sets the header to that value. The Argo CD Application `haproxy` syncs `platform/haproxy/manifests` beside the Helm release.

KrakenD `input_headers` is an allowlist. `X-Request-ID` is on that list, including the Entra routes that also allow `Authorization`. The three business services log `workload_access` JSON (request id, method, path without query, status) and still suppress the stdlib log line, which would have included the client address.

*(Cloudflare Tunnel: if `cloudflared` is deployed, change `%ci` to `%[req.hdr(CF-Connecting-IP)]` and deny direct pod access to HAProxy. It is not deployed in this lab.)*

Grafana's PVC is ReadWriteOnce. `platform/grafana/values.yaml` sets `deploymentStrategy.type: Recreate` so a config roll does not start a second pod against that volume.

---

### Phase 2: Multi-Tenant Loki & GDPR Retention (`platform/observability/loki.yaml`)

Update Loki deployment to enable multi-tenancy and configure compactor retention with per-tenant overrides:

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: loki-config
  namespace: observability
data:
  overrides.yaml: |
    overrides:
      # STRICT GDPR STORAGE LIMITATION FOR RAW IP ACCESS LOGS (7 DAYS)
      infra-security:
        retention_period: 168h
        max_query_length: 168h
      # APPLICATION RETENTION (90 DAYS)
      workloads:
        retention_period: 2160h
        max_query_length: 720h

  loki.yaml: |
    # Enable tenant isolation via HTTP header X-Scope-OrgID
    auth_enabled: true
    server:
      http_listen_port: 3100
      grpc_listen_port: 9096
      log_level: warn
    common:
      instance_addr: 127.0.0.1
      path_prefix: /loki
      storage:
        filesystem:
          chunks_directory: /loki/chunks
          rules_directory: /loki/rules
      replication_factor: 1
      ring:
        kvstore:
          store: inmemory
    query_range:
      results_cache:
        cache:
          embedded_cache:
            enabled: true
            max_size_mb: 50
    schema_config:
      configs:
        - from: 2020-10-24
          store: tsdb
          object_store: filesystem
          schema: v13
          index:
            prefix: index_
            period: 24h
    analytics:
      reporting_enabled: false
      
    # Compactor enforces automated retention deletions.
    # Loki 3 requires delete_request_store when retention is on.
    # Worker count is 4 because the pod memory limit is 384Mi.
    compactor:
      working_directory: /loki/compactor
      compaction_interval: 10m
      retention_enabled: true
      delete_request_store: filesystem
      retention_delete_delay: 2h
      retention_delete_worker_count: 4
      
    limits_config:
      reject_old_samples: true
      reject_old_samples_max_age: 168h
      allow_structured_metadata: true
      volume_enabled: true
      retention_period: 2160h
      per_tenant_override_config: /etc/loki/overrides.yaml
```

`loki-data` is a ReadWriteOnce volume. The Deployment uses `strategy: Recreate`. A rolling update starts a second pod on the same volume, the compactor cannot open the filesystem delete store (`failed to init delete store: timeout`), and the new pod never becomes ready.

`Deployment/loki` already mounts ConfigMap `loki-config` at `/etc/loki`, so the `overrides.yaml` key is `/etc/loki/overrides.yaml` without a second volume.

---

### Phase 3: Grafana Alloy Tenant Routing & Redaction (`platform/alloy/values.yaml`)

Configure Alloy to route logs dynamically based on the source namespace and sanitize authentication tokens:

```alloy
crds:
  create: false
alloy:
  resources:
    requests:
      cpu: 20m
      memory: 64Mi
    limits:
      memory: 256Mi
  configMap:
    content: |
      discovery.kubernetes "pods" {
        role = "pod"
      }

      discovery.relabel "pod_logs" {
        targets = discovery.kubernetes.pods.targets
        rule {
          source_labels = ["__meta_kubernetes_namespace"]
          target_label  = "namespace"
        }
        rule {
          source_labels = ["__meta_kubernetes_pod_name"]
          target_label  = "pod"
        }
        rule {
          source_labels = ["__meta_kubernetes_pod_container_name"]
          target_label  = "container"
        }
      }

      loki.source.kubernetes "pods" {
        targets    = discovery.relabel.pod_logs.output
        forward_to = [loki.process.security_pipeline.receiver]
      }

      // ------------------------------------------------------------------------
      // SECURITY & GDPR ROUTING PIPELINE
      // ------------------------------------------------------------------------
      loki.process "security_pipeline" {
        // 1. Scrub credentials: Redact JWTs and Bearer tokens (CWE-532)
        stage.replace {
          expression = "(?i)(bearer\\s+[A-Za-z0-9-_=]+\\.[A-Za-z0-9-_=]+\\.?[A-Za-z0-9-_.+/=]*)"
          replace    = "Bearer [REDACTED_JWT]"
        }
        stage.replace {
          expression = "(?i)(token:\\s*[A-Za-z0-9-_=]+\\.[A-Za-z0-9-_=]+\\.?[A-Za-z0-9-_.+/=]*)"
          replace    = "Token: [REDACTED_JWT]"
        }

        // 2. Direct HAProxy perimeter logs (raw IPs) to infra-security tenant
        stage.match {
          selector = '{namespace="ingress"}'
          stage.tenant {
            value = "infra-security"
          }
        }

        // 3. Direct application and other workload logs to workloads tenant
        stage.match {
          selector = '{namespace!="ingress"}'
          stage.tenant {
            value = "workloads"
          }
        }

        forward_to = [loki.write.multitenant.receiver]
      }

      loki.write "multitenant" {
        endpoint {
          url = "http://loki.observability.svc.cluster.local:3100/loki/api/v1/push"
        }
      }

      // (Prometheus scrape configs unchanged ...)
```

---

### Phase 4: Grafana Segregation & Access Control

To enforce confidentiality (GDPR Art. 5(1)(f)), configure Grafana Data Sources to reflect the tenant split:

1. **`Loki`** (`uid: loki`, the workloads tenant):
   - URL: `http://loki.observability.svc.cluster.local:3100`
   - Custom HTTP Headers: `X-Scope-OrgID: workloads`
   - Default log datasource for existing dashboards. Mimir stays `isDefault` for the org, because Grafana allows one default datasource.
   - Target Audience: Developers, Platform Engineers, General DevOps.

2. **`Loki (Infra & Security)`** (`uid: loki-infra`):
   - URL: `http://loki.observability.svc.cluster.local:3100`
   - Custom HTTP Headers: `X-Scope-OrgID: infra-security`
   - Target audience: SecOps / SOC. Grafana 12.3.1 from chart 10.5.15 is OSS and does not include datasource RBAC (that is an Enterprise feature). Both datasources are visible to the lab admin. `editable: false` stops a UI edit from dropping the tenant header. Isolation that this build can enforce is the `X-Scope-OrgID` header on each datasource plus Loki rejecting a query with no tenant.

Mimir remains the only datasource with `isDefault: true`. The workloads Loki source keeps `uid: loki` so dashboard `lab-falco` continues to query tenant `workloads`.

---

## 5. Security & GDPR Compliance Verification Plan

When implementing this ADR, verify each compliance control empirically:

| Requirement | Test Scenario | Expected Outcome |
| :--- | :--- | :--- |
| **Edge Log Emission** | Send HTTP GET to `https://physical-trading.trading.lab.test/.well-known/jwks.json` | HAProxy container stdout emits JSON access log containing `log_type: "ingress_access"`, `request_id`, and raw client IP. |
| **401/403 Edge Capture** | Send request with invalid JWT to `POST /time-series` | HAProxy logs `http_status: 401`. Overcomes the KrakenD CE Lua post-hook limitation. |
| **Tenant Routing** | Query Loki for `{namespace="ingress"}` without `X-Scope-OrgID` header | Query rejected with HTTP 401/tenant missing. Query with `X-Scope-OrgID: infra-security` returns the HAProxy logs. |
| **Credential Redaction** | Send `Authorization: Bearer eyJhbGciOi...` on a failing request | Loki log entry shows `Bearer [REDACTED_JWT]`. Plaintext token string is not present in storage chunks. |
| **Automated Purge** | Verify compactor logs after retention window (`retention_period: 168h`) | Compactor logs `retention: deleted chunks older than 168h for tenant infra-security`. |
| **Request Correlation** | Check log trace across HAProxy and downstream backend services | Injected `X-Request-ID` UUID matches across ingress access logs and gateway audit events. |

### Results (2026-11-30)

Checked from the sandbox against `https://physical-trading.trading.lab.test` and Loki in `observability`.

| Requirement | Result |
| :--- | :--- |
| **Edge Log Emission** | `edge-1796065719` is JSON `ingress_access`, status 200, path `/.well-known/jwks.json`, client `10.114.66.250`. |
| **401/403 Edge Capture** | `unauth-1796065719` is `ingress_access` with `http_status` 401 on `POST /time-series`. The same id is in tenant `infra-security`. |
| **Tenant Routing** | A query with no `X-Scope-OrgID` returns HTTP 401 `no org id`. `infra-security` returns the ingress line. The same line is absent from tenant `workloads`. The redaction pod line is absent from `infra-security`. |
| **Credential Redaction** | Pod `jwt-redact-check` printed a Bearer JWT. Tenant `workloads` stored `Authorization: Bearer [REDACTED_JWT]`. The signature `redactsig` is not in that line. |
| **Automated Purge** | `GET /config` shows `auth_enabled`, `retention_enabled`, `delete_request_store`, and `per_tenant_override_config`. A 168h deletion was not waited out, so the compactor has not yet logged a chunk delete. |
| **Request Correlation** | `corr-1796065719` is the `request_id` on the HAProxy JSON line and on the timeseries `workload_access` line (`POST /time-series`, status 200). The workload line has no client IP. |

Gitea Actions run 32 (`gateway-lint` on `0a764da`) completed successfully. The earlier host-socket Helm lint failure was run 28.

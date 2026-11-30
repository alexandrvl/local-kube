# Local k3s Platform: Architecture, Infrastructure & Operations Guide

This document is the unified, aggregated platform architecture and operations guide for the local Kubernetes platform (`local-kubenrtetes`). It consolidates VM lifecycle provisioning, infrastructure automation, network security policies, enterprise secrets management, container supply chain, observability, and GDPR-compliant audit logging.

For the dedicated API Gateway and team routing manual, see **[Team API Gateways & Routing Architecture](gateway.md)**.

---

## 1. System Architecture & Topology

The platform runs as a resilient two-node k3s cluster hosted on Ubuntu 24.04 VMs using Multipass (KVM-backed) on Linux. The hypervisor host runs nested virtualization inside a private lab network (`10.114.66.0/24`).

```text
Host Machine (Multipass on KVM / QEMU)
├── OpenTofu (tofu/) declares VM specifications
├── Ansible (ansible/) configures OS baseline, k3s, and container proxy
└── Argo CD (gitops/) syncs platform addons from in-cluster Gitea
      │
      ├── k3s-server (10.114.66.211)
      │     ├── Control Plane & Embedded etcd (--cluster-init)
      │     └── HashiCorp Vault (PVC file storage, postStart unseal)
      │
      └── k3s-agent (10.114.66.179)
            ├── Ingress: HAProxy DaemonSet (HostPorts 80/443)
            ├── CNI: Cilium eBPF (VXLAN mode, Hubble, L7 Envoy proxy)
            ├── Identity & Security: cert-manager CA, Kyverno, Falco
            ├── Supply Chain: Harbor Registry Mirror, Gitea Git Server
            ├── Observability: Grafana Alloy, Mimir, Loki (Multi-Tenant), Grafana, OpenCost
            └── Team Workloads: Gateways (team-a, team-b, team-c) & Business APIs
```

### Node Specifications & Contract

The cluster nodes conform to a strict declaration defined in `tofu/variables.tf`:

| Node Name | Kubernetes Role | vCPU | RAM | Disk | Primary IPv4 | Placement Zone | Workload Allocation |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`k3s-server`** | `control-plane`, `etcd` | 2 | 5G | 30G | `10.114.66.211` | `zone1` | API Server, etcd, CoreDNS, Vault server |
| **`k3s-agent`** | `agent` (worker) | 2 | 5G | 30G | `10.114.66.179` | `zone1` | Argo CD, Harbor, Observability, Gateways, Apps |

- **Subnet Allocations**: Pod CIDR: `10.42.0.0/16`, Service CIDR: `10.43.0.0/16`.
- **API Endpoint**: `https://10.114.66.211:6443`.
- **Sandbox Isolation**: The host also runs `agent-sandbox` (`10.114.66.250`, 6 vCPU, 12 GiB RAM). It is completely outside the OpenTofu state and cluster boundary. OpenTofu guard scripts (`scripts/plan-guard.py`) refuse any execution that references `agent-sandbox`.
- **Memory Safety**: The physical host provides 4 physical CPUs and ~20 GiB RAM. Each VM is assigned 5G RAM, guaranteeing at least 2–4 GiB remains available for the host operating system.

---

## 2. Infrastructure Automation & VM Lifecycle (OpenTofu & Ansible)

Infrastructure provisioning follows a strict separation of concerns:
1. **OpenTofu** (`tofu/`): Declares and provisions the VMs.
2. **Ansible** (`ansible/`): Configures OS baseline, kernel parameters, container runtime proxy, and k3s installation.
3. **Argo CD** (`gitops/`): Manages 100% of Kubernetes addons and applications. Ansible never executes `helm install`.

```mermaid
flowchart TD
  subgraph Provisioning[1. VM Provisioning - OpenTofu]
    TOFU[tofu apply]
    VM1[(k3s-server VM)]
    VM2[(k3s-agent VM)]
    OUT[tofu output nodes]
  end

  subgraph Config[2. Configuration - Ansible]
    SSH[scripts/ensure-ssh-access.sh]
    INV[scripts/render-inventory.py]
    PB[ansible-playbook ansible/site.yml]
    ROLES[Roles:<br/>os_baseline<br/>k3s_server<br/>k3s_agent<br/>registry_proxy<br/>kubeconfig]
  end

  subgraph GitOps[3. Addon Bootstrap - Argo CD]
    ROOT[gitops/root.yaml]
    APPS[Argo CD App-of-Apps]
  end

  TOFU --> VM1 & VM2
  TOFU --> OUT
  OUT --> INV
  SSH --> PB
  INV --> PB
  PB --> ROLES
  ROLES -->|Deploys gitops/root.yaml| ROOT
  ROOT --> APPS
```

### 2.1 Tool Versions & Lockfiles

Pinned in `versions/pins.env` and `tofu/.terraform.lock.hcl`:
- **OpenTofu**: `1.13.10` (located at `~/.local/bin/tofu`)
- **ansible-core**: `2.22.0` (virtualenv at `~/.local/share/ansible-venv`)
- **Multipass Provider** (`todoroff/multipass`): `2.3.1`
- **VMware vSphere Provider** (`vmware/vsphere`): `2.18.0`
- **Proxmox Provider** (`bpg/proxmox`): `0.124.0`

### 2.2 Core Operational Commands

From the repository root:
```bash
make plan      # Runs OpenTofu plan; exit code 0 indicates no infrastructure drift
make apply     # Runs tofu apply, injects SSH keys, renders inventory, and runs Ansible
make adopt     # Adopts pre-existing running Multipass VMs into OpenTofu state
make destroy   # Safely destroys k3s-server and k3s-agent with plan guarding
```

- **Bootstrap Wrapper**: `bootstrap/bootstrap.sh` executes `make apply`.
- **Destruction Safety**: `bootstrap/destroy.sh` executes `make destroy`, which invokes `scripts/plan-guard.py` to prevent accidental deletion of `agent-sandbox`.
- **Post-Install Bootstrap**: `bootstrap/legacy-bootstrap.sh` contains the initial sequence to bootstrap Cilium, cert-manager, HAProxy, Gitea, and Argo CD onto a freshly initialized k3s node before GitOps takes over.

### 2.3 Ansible Configuration Roles

Ansible tasks execute sequentially via `ansible/site.yml`:
1. **`os_baseline`**: Applies required sysctl parameters (`net.ipv4.ip_forward=1`, inotify limits), loads kernel modules (`overlay`, `br_netfilter`), and disables Ubuntu unattended upgrades to prevent kernel drift.
2. **`k3s_server`**: Installs pinned k3s server (`v1.36.6+k3s1`) using `--cluster-init` with flannel, Traefik, ServiceLB, and kube-proxy disabled.
3. **`k3s_agent`**: Installs pinned k3s agent, joining `k3s-server` using the token in `credentials/state.env`.
4. **`registry_proxy`**: Configures Harbor pull-through mirrors in `/etc/rancher/k3s/registries.yaml`, installs the platform CA, and writes host firewall rules.
5. **`kubeconfig`**: Extracts the generated kubeconfig, sanitizes the API endpoint IP, saves to `credentials/kubeconfig`, and applies `gitops/root.yaml`.

### 2.4 SSH Access & State Credentials

Multipass manages its own internal SSH daemon key. `scripts/ensure-ssh-access.sh` generates a dedicated lab key (`credentials/lab-ssh`), authorizing it inside the guest via `multipass exec`. Ansible connects over standard SSH as user `ubuntu`.

State and credentials directory layout (`credentials/`, gitignored, mode 700):
- `credentials/lab-ssh`: Private key for Ansible automation.
- `credentials/kubeconfig`: Cluster administrative kubeconfig.
- `credentials/state.env`: Node IPs and k3s join token.
- `credentials/lab-secrets.env`: Passwords for Gitea, Harbor, Grafana, and Vault root token.
- `tofu/terraform.tfstate`: OpenTofu state for Multipass VMs.

### 2.5 Hypervisor Portability (Switching to VMware or Proxmox)

The repository provides pre-configured, validated modules to transition from local Multipass to enterprise virtualization platforms without changing Ansible roles or GitOps manifests:

#### Option A: VMware vSphere
Workspace: `tofu/platforms/vmware` (Module: `tofu/modules/vmware`)
```bash
cd tofu/platforms/vmware
cp terraform.tfvars.example terraform.tfvars
# Configure: vmware_datacenter, vmware_datastore, vmware_network, vmware_resource_pool, vmware_template, and nodes map
export VSPHERE_USER="administrator@vsphere.local" VSPHERE_PASSWORD="..." VSPHERE_SERVER="vcenter.corp"
tofu init && tofu apply
python3 ../../../scripts/render-inventory.py tofu/platforms/vmware
```

#### Option B: Proxmox VE
Workspace: `tofu/platforms/proxmox` (Module: `tofu/modules/proxmox`)
```bash
cd tofu/platforms/proxmox
cp terraform.tfvars.example terraform.tfvars
# Configure: proxmox_endpoint, proxmox_node_name, proxmox_datastore, proxmox_bridge, proxmox_template_id, and nodes map
export PROXMOX_VE_API_TOKEN="user@pve!tokenid=secret"
tofu init && tofu apply
python3 ../../../scripts/render-inventory.py tofu/platforms/proxmox
```

`scripts/render-inventory.py` reads the node contract and writes `ansible/inventory/hosts.yml` with each node's IP, SSH user, and role. `ansible/ansible.cfg` points the playbook at that file. The hypervisor implementation remains transparent to Ansible.

---

## 3. Network Architecture, Ingress & Security Policies (Cilium & HAProxy)

Networking is powered by **Cilium 1.20.5** in VXLAN mode, replacing both `kube-proxy` and `flannel` with eBPF-based packet routing, stateful connection tracking, and L3-L7 policy enforcement.

```mermaid
flowchart TD
  subgraph Internet[External World / Host Network]
    CLIENT[External Client]
    DNS_RESOLV[Local DNS 127.0.0.1:5354]
  end

  subgraph IngressLayer[Ingress Perimeter - HAProxy]
    HAP[HAProxy DaemonSet<br/>HostPort 80/443<br/>SSL Termination via cert-manager]
  end

  subgraph PolicyEnforcement[Cilium eBPF Host Firewall & Network Policies]
    POL_BASE[Policy: restricted-baseline<br/>Default Deny Inter-Namespace]
    POL_WORLD[Policy: pods-no-world-https<br/>Denies TCP 443 to Internet]
    POL_HARBOR[Exception: harbor-proxy-upstream<br/>Harbor Allowed World TCP 443]
    POL_ARGO[Exception: argocd-git-and-charts<br/>Argo CD Allowed Git/Helm Repos]
  end

  subgraph ClusterServices[Internal Kubernetes Services]
    KRD[Team KrakenD Gateways]
    API[Backend Business Workloads]
    HARBOR_SVC[Harbor Registry]
    VAULT_SVC[HashiCorp Vault]
  end

  CLIENT -->|HTTPS *.lab.test| HAP
  HAP --> POL_BASE
  POL_BASE --> KRD
  KRD --> API
  API -.->|Blocked World HTTPS| POL_WORLD
  HARBOR_SVC -->|Allowed Upstream Pulls| POL_HARBOR
  POL_HARBOR -->|Pulls from DockerHub/GHCR| Internet
```

### 3.1 Cilium Network Policies Matrix

Policy definitions reside in `platform/network/policies.yaml` and are synced by Argo CD application `network` (`gitops/apps/network.yaml`).

| Policy Name | Scope / Target | Traffic Allowed | Security Objective |
| :--- | :--- | :--- | :--- |
| **`restricted-baseline`** | All pods in all namespaces | Ingress from `host`, `remote-node`, `health`, `kube-apiserver`, `ingress`, and `observability`. Intra-namespace traffic allowed. | Implements zero-trust default deny across team namespaces. |
| **`pods-no-world-https`** | Cluster-wide (all pods) | **DENIES** TCP 443 egress to the world. (Exceptions: Harbor, Argo CD). | Prevents container token exfiltration, unauthorized package downloads, or direct internet calls. |
| **`node-no-world-https`** | Node root network namespace | **DENIES** host TCP 443 egress. | Ensures even the underlying Linux host respects proxy egress boundaries. |
| **`ingress-controller`** | `ingress/haproxy` | Ingress from world/host on ports 80, 443, 8080, 8443, 1042. Egress to all cluster pods. | Allows HAProxy to route inbound traffic to any service. |
| **`harbor-proxy-upstream`**| `harbor` namespace | Egress to world TCP 443. | Designates Harbor as the **only** authorized outbound registry cache. |
| **`argocd-git-and-charts`**| `argocd` namespace | Egress to Gitea (TCP 3000) and approved Helm/Git hosts on ports 80/443. | Allows Argo CD to fetch manifests and Helm charts via external Envoy proxy. |
| **`vault-from-teams`** | `vault` namespace | TCP 8200 ingress from `team-a`, `team-b`, `team-c`. | Restricts Vault access strictly to authenticated team workloads. |
| **`registry-pulls`** | Cluster-wide | Egress to Harbor on ports 80, 443, 5000. | Allows all pods to pull cached images from Harbor. |
| **`kube-dns-from-cluster`**| Cluster-wide | UDP/TCP 53 to CoreDNS. CoreDNS egress to host resolver. | Provides isolated, controlled cluster DNS resolution. |

### 3.2 Ingress & DNS Configuration

- **Ingress Controller**: HAProxy Ingress controller (chart `1.57.1`, app `3.4.1`) deployed as a DaemonSet with `hostPort: true` on ports 80 and 443.
- **Local Lab Domain**: All platform services use domain suffix `*.lab.test`.
- **CoreDNS**: Custom template plugin in `platform/coredns/custom.yaml` resolves all `*.lab.test` queries to the server IP (`10.114.66.211`).
- **Host Resolution**: A local dnsmasq container (`lab-dns`) listens on `127.0.0.1:5354`. `/etc/systemd/resolved.conf.d/lab-test.conf` directs `~lab.test` queries to this container, ensuring seamless host-to-cluster connectivity.
- **TLS CA Hierarchy**: `cert-manager` (v1.21.3) uses `ClusterIssuer/selfsigned-bootstrap` to mint the root certificate `platform-ca` (secret `platform-ca-secret`). `ClusterIssuer/platform-ca` issues all platform and workload certificates. The public root CA is exported to `credentials/platform-ca.crt` and trusted across host and containers.

---

## 4. Container Supply Chain & Registry Proxy

The cluster enforces supply chain security through a mandatory pull-through caching proxy and strict egress controls.

```mermaid
flowchart LR
  POD[Pod on k3s-agent]
  CRI[containerd Runtime]
  MIRROR[registries.yaml Mirror]
  HARBOR[Harbor Registry Mirror<br/>harbor.lab.test]
  CILIUM[Cilium Egress Firewall]
  UPSTREAM[Public Upstream Registries<br/>DockerHub, GHCR, Quay, MCR]

  POD -->|crictl pull docker.io/library/nginx| CRI
  CRI -->|Rewrites to mirror| MIRROR
  MIRROR -->|Fetches from cache| HARBOR
  HARBOR -->|Cache Miss: Egress TCP 443| CILIUM
  CILIUM -->|Allowed via harbor-proxy-upstream| UPSTREAM
```

1. **Transparent containerd Mirroring**:
   Ansible role `registry_proxy` configures `/etc/rancher/k3s/registries.yaml` on all nodes, intercepting public registry pulls:
   - `docker.io`, `registry.hub.docker.com` -> `harbor.lab.test/dockerhub`
   - `ghcr.io` -> `harbor.lab.test/ghcr`
   - `quay.io` -> `harbor.lab.test/quay`
   - `registry.k8s.io`, `k8s.gcr.io`, `gcr.io` -> `harbor.lab.test/k8s`, `k8s-gcr`, `gcr`
   - `mcr.microsoft.com` -> `harbor.lab.test/mcr`
   - `ecr-public.aws.com`, `public.ecr.aws` -> `harbor.lab.test/ecr-public`
2. **Egress Enforcement**:
   Cilium network policy `pods-no-world-https` blocks pods from directly connecting to external registries. Harbor is the sole authorized egress path (`harbor-proxy-upstream`).
3. **Internal Gitea Actions CI**:
   Internal application images are built via Gitea Actions (`gitea/act_runner:0.2.12`) executing on the host with the Docker socket mounted, pushing to private Harbor projects (`team-a`, `team-b`, `team-c`, and `lab`).

---

## 5. Enterprise Secrets Management (HashiCorp Vault)

HashiCorp Vault (server 2.2.2, chart 0.34.1) runs as an in-cluster stateful service managing dynamic tokens and microservice credentials.

```mermaid
flowchart TD
  subgraph VaultArchitecture[Vault Architecture]
    V0[Vault Server: vault-0<br/>k3s-server / PVC 1Gi]
    POST[postStart Hook: vault-unseal Secret]
    KV[KV-v2 Engine: secret/]
    AUTH[Kubernetes Auth Engine]
  end

  subgraph Workloads[Workload Consumers]
    CTL[token-controller<br/>Projected SA Token]
    SIDECAR[Vault Agent Sidecar Injector<br/>vault.hashicorp.com/agent-inject]
  end

  POST -->|Automated Unseal| V0
  AUTH -->|Validates ServiceAccount Tokens| V0
  CTL -->|POST /v1/auth/kubernetes/login| AUTH
  CTL -->|Manages Tokens: secret/teams/<team>/tokens/...| KV
  SIDECAR -->|Renders Secrets to /vault/secrets/...| KV
```

- **Deployment & High Availability**: Runs as `vault-0` pinned to `k3s-server` using local-path PVC `data-vault-0` (1Gi).
- **Automated Lifecycle & Unsealing**: A Kubernetes `postStart` lifecycle hook reads unseal keys from Secret `vault-unseal` (keys `unseal-key` and `root-token`), automatically unsealing Vault upon container startup and executing `platform/vault/manifests/auth-config.yaml`.
- **Kubernetes Auth Engine**: Vault authenticates workloads via their projected Kubernetes ServiceAccount tokens (`aud: https://kubernetes.default.svc.cluster.local`).
- **Team Boundary Isolation**: ACL policies isolate namespaces. ServiceAccount `team-a` in namespace `team-a` can only access `secret/data/teams/team-a/*`.
- **Sidecar Injection Pattern**: Applications leverage Vault Agent Injector:
  ```yaml
  vault.hashicorp.com/agent-inject: "true"
  vault.hashicorp.com/role: "team-a"
  vault.hashicorp.com/agent-inject-secret-demo: "secret/data/teams/team-a/demo"
  ```
  The sidecar renders credentials into `/vault/secrets/demo`, refreshing static secrets automatically every 30 seconds without application restarts.

---

## 6. Observability, GDPR Compliance & Dual-Stream Logging Architecture

The platform observability stack implements a specialized **Dual-Stream, Multi-Tenant Logging Architecture** designed to reconcile SecOps forensic attribution requirements with GDPR Regulation (EU) 2016/679 compliance.

```mermaid
flowchart TD
  subgraph Ingestion[1. Ingress & Perimeter Capture]
    CLIENT[External Client Request]
    HAP[HAProxy Ingress DaemonSet<br/>• Captures Raw Client IP %ci & Port %cp<br/>• Generates X-Request-ID %[uuid()]<br/>• Emits JSON to stdout]
  end

  subgraph Routing[2. Alloy Pipeline & Redaction Engine]
    ALLOY[Grafana Alloy Pipeline]
    RED[stage.replace:<br/>Redacts Bearer & Token JWTs CWE-532]
    MATCH_ING[stage.match namespace='ingress'<br/>Tenant: infra-security]
    MATCH_APP[stage.match namespace!='ingress'<br/>Tenant: workloads]
  end

  subgraph Storage[3. Multi-Tenant Loki Storage & Retention]
    LOKI_INFRA[(Loki Tenant: infra-security<br/>• Raw Client IPs & TLS Telemetry<br/>• Retention: 7 DAYS / 168h Compactor Purge<br/>• Restricted to SecOps / SOC)]
    LOKI_WORK[(Loki Tenant: workloads<br/>• Application Logs & workload_access<br/>• Masked IPs / No PII<br/>• Retention: 90 DAYS / 2160h<br/>• Accessible to Developers)]
  end

  subgraph Consumption[4. Segregated Grafana Visualization]
    GRAF_INFRA[Datasource: Loki Infra & Security<br/>uid: loki-infra]
    GRAF_WORK[Datasource: Loki Default<br/>uid: loki]
  end

  CLIENT --> HAP
  HAP --> ALLOY
  ALLOY --> RED
  RED --> MATCH_ING & MATCH_APP
  MATCH_ING --> LOKI_INFRA
  MATCH_APP --> LOKI_WORK
  LOKI_INFRA --> GRAF_INFRA
  LOKI_WORK --> GRAF_WORK
```

### 6.1 SecOps Requirements vs. GDPR Constraints

1. **Enterprise SecOps Demands**:
   - 100% request auditability across the perimeter.
   - Forensic client attribution: unmasked client IP, port, and TLS handshake parameters to investigate DDoS, credential stuffing, and unauthorized probing.
   - End-to-end request correlation via `X-Request-ID`.
2. **GDPR Privacy Constraints (Articles 5(1)(c), 5(1)(e), 5(1)(f), 32)**:
   - IP addresses are classified as personal data (CJEU *Breyer* Case C-582/14).
   - **Data Minimization & Storage Limitation**: Indefinite retention of raw IP logs in general storage is unlawful. Raw IP access logs require a justifiable, time-bounded retention window (7 days).
   - **Confidentiality & Access Control**: General developers must not have unrestricted access to perimeter traffic logs containing personal data.

### 6.2 Dual-Stream Implementation Specifications

1. **HAProxy Structured Edge Logging (`platform/haproxy/`)**:
   - Configured via `Defaults` and `Frontend` custom resources (`ingress/edge-defaults` and `ingress/edge-frontend`).
   - `syslog-server` writes structured single-line JSON directly to stdout:
     `log_type: "ingress_access"`, `client_ip: "%ci"`, `client_port: "%cp"`, `tls_version: "%sslv"`, `http_status: %ST`, `request_id: "%[var(txn.rid)]"`.
   - Injects `X-Request-ID: %[uuid()]` into request headers.
2. **Grafana Alloy Pipeline Routing & Redaction (`platform/alloy/values.yaml`)**:
   - **Credential Redaction (CWE-532)**: Mandatory `stage.replace` regex strips authentication tokens:
     `Bearer eyJ...` -> `Bearer [REDACTED_JWT]`, `Token: eyJ...` -> `Token: [REDACTED_JWT]`.
   - **Tenant Routing**: Logs matching `namespace="ingress"` are assigned to Loki tenant `infra-security`. All other logs route to tenant `workloads`.
3. **Multi-Tenant Loki & Compactor Retention (`platform/observability/loki.yaml`)**:
   - Loki operates with `auth_enabled: true` (tenant isolation enforced via `X-Scope-OrgID`).
   - Automated retention enforced by Loki Compactor (`overrides.yaml`):
     - **Tenant `infra-security`**: `retention_period: 168h` (7 days strict).
     - **Tenant `workloads`**: `retention_period: 2160h` (90 days).
   - Single-pod Recreate strategy protects local filesystem chunk stores.
4. **Grafana Segregation of Duties**:
   - `Loki` (`uid: loki`): Queries tenant `workloads`. Default for developer dashboards.
   - `Loki (Infra & Security)` (`uid: loki-infra`): Queries tenant `infra-security`. Restricted to SecOps.
5. **Metrics Architecture**:
   - Alloy scrapes pods, kube-state-metrics, and node-exporter, remote-writing to Grafana Mimir (PVC 2Gi). Grafana dashboard suite includes `Cluster`, `Hubble`, `Sample app`, and `Falco`.

### 6.3 Compliance Verification Matrix (Empirical Test Results)

| Control Requirement | Verification Method | Empirical Result |
| :--- | :--- | :--- |
| **Edge Log Emission** | `GET /time-series` through HAProxy | Emitted JSON log with `log_type: "ingress_access"`, client IP `10.114.66.250`. |
| **401/403 Edge Capture** | Invalid token sent to KrakenD | HAProxy logs `http_status: 401`. Overcomes KrakenD CE Lua blind spot. |
| **Tenant Isolation** | Query Loki without `X-Scope-OrgID` | HTTP 401 `no org id`. Ingress logs exist only in `infra-security`. |
| **Credential Redaction** | Application logged `Bearer eyJ...` | Loki stored sanitized string: `Authorization: Bearer [REDACTED_JWT]`. |
| **Request Correlation** | Trace `request_id` across layers | UUID matched between HAProxy ingress access log and service `workload_access` log. |

---

## 7. Platform Governance, Policy & Runtime Security

1. **Kyverno Admission Control** (v1.20.0, chart 3.10.0):
   - Enforces cluster hygiene with `validationActions: [Deny]` in team namespaces.
   - Policies (`platform/kyverno/policies/policies.yaml`):
     - `require-team-app-label`: Requires `app.kubernetes.io/name` on all workloads.
     - `disallow-privileged-teams`: Prohibits privileged containers, root escalation, and host namespaces in team pods.
   - Argo CD applies Kyverno policies using Server-Side Apply to avoid 256KiB annotation limits.
2. **Falco Runtime Security** (v0.45.2, chart 9.2.2):
   - Deployed as a DaemonSet using the **modern eBPF probe driver** (`modern_ebpf`).
   - Monitors kernel system calls for unexpected shell spawns, namespace modifications, and sensitive directory access. Events stream to Grafana dashboard `Falco`.
3. **OpenCost Resource Optimization** (v1.121.5):
   - Ingests node allocation metrics and queries Mimir to track real-time CPU, RAM, and storage allocation costs across namespaces.

---

## 8. Service Directory, URLs & Administrative Credentials

### 8.1 Platform Service Directory

All services are accessible from the host network resolving against the local `lab.test` DNS:

| Component | Public Ingress URL | Internal Cluster Endpoint | Administrative Credentials |
| :--- | :--- | :--- | :--- |
| **Kubernetes API** | `https://10.114.66.211:6443` | `https://kubernetes.default.svc:443` | Kubeconfig `credentials/kubeconfig`, context `default` |
| **Argo CD UI** | `https://argocd.lab.test` | `http://argocd-server.argocd.svc:80` | User `admin`, password in `credentials/argocd-admin-password` |
| **Gitea Git Server** | `https://gitea.lab.test` | `http://gitea.gitea.svc:3000` | User `labadmin`, password in `credentials/lab-secrets.env` |
| **Harbor Registry** | `https://harbor.lab.test` | `http://harbor.harbor.svc:80` | User `admin`, password in `credentials/lab-secrets.env` |
| **HashiCorp Vault** | `https://vault.lab.test` | `http://vault.vault.svc:8200` | Token `VAULT_ROOT_TOKEN` in `credentials/lab-secrets.env` |
| **Grafana** | `https://grafana.lab.test` | `http://grafana.observability.svc:80`| User `admin`, password in `credentials/lab-secrets.env` |
| **Hubble UI** | `https://hubble.lab.test` | `http://hubble-ui.kube-system.svc:80`| Unauthenticated cluster network visualization |
| **OpenCost UI** | `https://opencost.lab.test` | `http://opencost.opencost.svc:9003` | Unauthenticated resource cost analytics |
| **Team A Gateway** | `https://physical-trading.trading.lab.test` | `http://physical-trading-gateway.team-a.svc:8080` | See [Team Gateways Guide](gateway.md) |
| **Team B Gateway** | `https://energy-prices.trading.lab.test` | `http://energy-prices-gateway.team-b.svc:8080` | See [Team Gateways Guide](gateway.md) |
| **Team C Gateway** | `https://customers.customer.lab.test` | `http://customers-gateway.team-c.svc:8080` | See [Team Gateways Guide](gateway.md) |

---

### 8.2 Disaster Recovery & Recreate Procedures

In the event of VM corruption or full lab teardown:

1. **Destroy Infrastructure**:
   ```bash
   make destroy
   ```
2. **Re-provision VMs & Re-apply Baseline**:
   ```bash
   make apply
   ```
3. **Handle Dynamic DHCP Updates**:
   If VMs receive new DHCP addresses, update the server IP in:
   - `platform/cilium/values.yaml` (`k8sServiceHost`)
   - `platform/coredns/custom.yaml` (wildcard A record)
   - `platform/dns/lab-test.conf`
   - `/etc/hosts` on the host machine
4. **Re-initialize Secrets**:
   - Unseal Vault and re-initialize keys: `vault operator init`.
   - Re-create cluster Secrets (`vault-unseal`, `harbor-admin`, `grafana-admin`) from `credentials/lab-secrets.env`.
5. **Trigger GitOps Re-sync**:
   Apply the root application:
   ```bash
   kubectl apply -f gitops/root.yaml
   ```
   Argo CD reconciles all platform Helm charts, namespaces, and gateways to their target Git state.

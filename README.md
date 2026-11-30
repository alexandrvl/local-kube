# Local Kubernetes Platform (`local-kubenrtetes`)

A production-grade, two-node local Kubernetes platform running on Ubuntu 24.04 (Multipass / KVM). Infrastructure is provisioned via OpenTofu, configured via Ansible, and continuously synchronized from in-cluster Git via Argo CD.

---

## Documentation Directory

The platform documentation is organized into two primary manuals:

1. **[Platform Architecture, Infrastructure & Operations Guide](docs/k3s-platform-overview.md)**:
   - System topology, node contracts, and sizing.
   - OpenTofu VM declaration, state management, and hypervisor switching (VMware vSphere & Proxmox VE).
   - Ansible automation: OS baseline, k3s cluster setup, and container registry proxy.
   - Networking & Security: Cilium eBPF, network policy matrix, and HAProxy ingress.
   - Enterprise Secrets Management: HashiCorp Vault KV-v2 and Agent sidecar injection.
   - Observability & GDPR Compliance: Dual-stream multi-tenant logging (Alloy & Loki), compactor retention, and Prometheus/Mimir metrics.
   - Disaster recovery and administrative credentials directory.

2. **[Team API Gateways & Routing Architecture](docs/gateway.md)**:
   - Dedicated multi-tenant KrakenD Community Edition architecture.
   - Fulfilled requirements (operational and security requirements separated).
   - Core backing systems: HashiCorp Vault, Azure Entra ID, cert-manager signers, token controllers.
   - In-pod dynamic loopback JWKS resolution and real-time customer revocation.
   - Step-by-step developer guide: adding new API gateway routes in 4–6 lines of YAML.
   - Automated zero-downtime rolling updates via ConfigMap SHA-256 checksums.
   - Architecture and request lifecycle Mermaid diagrams.

---

## Quick Start

### Provision & Bootstrap
```bash
make apply
```
*Executes OpenTofu VM provisioning, authorizes lab SSH keys, renders dynamic inventory, and runs Ansible to configure the OS, k3s, and base networking.*

### Plan Drift Check
```bash
make plan
```

### Clean Teardown
```bash
make destroy
```
*Safely deletes the `k3s-server` and `k3s-agent` VMs. Execution is protected by `scripts/plan-guard.py` to prevent affecting `agent-sandbox`.*

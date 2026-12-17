---
title: Amortia Cloud (Private Beta) & Pricing Matrix
description: Compare Amortia Open-Source Core v1.0.0 (Apache-2.0) against Amortia Team Cloud (Private Beta, CHF 299/month indicative pilot) and dedicated Enterprise VPC deployments.
---

# Amortia Cloud — Enterprise Control Plane *(Private Beta)*

> **Release Scope:** **Amortia Core `v1.0.0`** is generally available under the **Apache-2.0** licence. **Amortia Cloud** is currently in **Private Beta** via design-partner pilots. Billing starts only upon signed pilot conversion after technical evaluation.

The open-source **Apache-2.0** runtime (`amortia-proxy`, `amortia.router`, `amortia-audit`, `amortia-settler`) already gives you full self-hosted spend limits, hot-reloaded kill-switches, gateway `/authz` (`ForwardAuth` / `ext_authz`), Valkey/PostgreSQL multi-replica counters, S3/GCS WORM Parquet receipts, and Slack/PagerDuty webhooks with zero lock-in.

**Amortia Cloud (Private Beta)** adds a managed multi-tenant **Control Plane Web UI, 1-click Fleet Kill-Switch, Hosted Hash-Chained WORM Audit Vault, 1-click Compliance Exports, and Stripe Fiat Metering** for teams who prefer not to operate centralized policy and vault infrastructure themselves.

[Schedule 15-Min Pilot Call on Cal.com](https://cal.com/amortia-julius-landes/amortia-demo){ .md-button .md-button--primary }
[Contact Founder via Email](mailto:julius.landes@amortia.cloud){ .md-button }

*Privacy note: The scheduling button opens `cal.com/amortia-julius-landes/amortia-demo` directly with zero personal details in the URL. See [Legal & Privacy](https://amortia.cloud/legal.html).*

---

## Verified Capability Matrix: Open-Source Core `v1.0.0` vs. Amortia Cloud *(Private Beta)*

This matrix is verified directly against the released `amortia v1.0.0` package and the `amortia-cloud` private beta codebase:

| Capability | Open-Source Core `v1.0.0` (`Apache-2.0` · GA) | Team Cloud (`CHF 299/mo` · Private Beta Pilot) | Enterprise (`Custom VPC` · Pilot Agreement) |
| :--- | :--- | :--- | :--- |
| **Self-hosting (Docker, Helm v3, Python ASGI)** | **Included** | Sidecars connect to hosted control plane | Dedicated single-tenant VPC / Kubernetes |
| **Per-agent & global USD/token caps (`amortia.yaml`)** | **Included** (SQLite, Valkey/Redis Lua, or PostgreSQL) | **Included** + centralized Web UI policy CRUD | **Included** + custom org policy governance |
| **Emergency kill-switch (per-agent & global)** | **Included** (hot-reloaded `amortia.yaml`, zero restart) | **Included** + 1-click UI & `POST /api/v1/kill-switch/all` | **Included** + custom incident playbooks |
| **Gateway `ForwardAuth` / `ext_authz` hook** | **Included** (`GET/POST/HEAD /authz` + `/authz/report` for Traefik, NGINX, Envoy, Kong) | **Included** (hosted `/api/v1/ext-authz`) | **Included** (dedicated low-latency VPC hook) |
| **Signed SHA-256 receipts & WORM storage** | **Included** (JSONL, Parquet, S3 Object Lock, GCS Bucket Lock + offline `amortia-audit verify`) | **Hosted multi-tenant hash-chained WORM vault** + live EIP-191 signature verification | Dedicated WORM vault + 7–10 yr retention |
| **Zero-PII hash-only logging (`--audit-hash-only`)** | **Included** (zero raw prompts or source code stored) | **Included** | **Included** + regional Cloud IAM (Zurich / EU) |
| **Observability & alerting** | **Included** (Prometheus `/metrics`, Grafana JSON, OTel/MLflow 3, Slack/PagerDuty/HMAC webhooks) | Managed Slack Block Kit & PagerDuty dispatcher + live web feed | Custom SIEM / SOC alert pipelines |
| **Compliance-supporting exports (EU AI Act / FINMA)** | `amortia-audit verify` & `summary` + DuckDB Parquet queries | **1-click signed JSON bundle & Finance CSV export** | Custom control mappings & auditor evidence packs |
| **Fiat billing & usage metering** | Self-built via Parquet / CLI summary | **Stripe Billing Meter Events** (`1 unit = $0.0001`) | Custom ERP / chargeback integration |
| **Optional Base L2 ETH/USDC settlement & W3C DID** | **Included** (`EscrowBatchSettlement.sol` v2 + `amortia-settler`) | Optional add-on | Optional managed facilitator *(quoted separately)* |
| **Support & availability** | Community GitHub Issues | Private Beta · direct founder engineering support | Scoped pilot SLA & direct engineering channel |

---

## Commercial Terms & Optional Settlement Fee Separation

- **Open-Source Core (`$0 / forever`):** Free under Apache-2.0. Self-hosted on your own infrastructure with zero usage limits and zero telemetry.
- **Team Cloud (`CHF 299 / month` indicative pilot tier — Private Beta):** Available by design-partner pilot onboarding. Exact included monthly request volume, audit vault retention window, overage rates, and support hours are scoped and confirmed in writing before billing starts. Billing begins only upon signed pilot conversion after evaluation.
- **Enterprise & Dedicated VPC (`Custom`):** Fixed deployment and engineering support licence scoped to your VPC, retention, and SLA requirements.
- **Optional Base L2 USDC Settlement Facilitator Fee (`0.25%–0.50%` of settled on-chain USDC volume):** Strictly separate from software licensing and applies *only* if you contract a managed facilitator for on-chain Base L2 USDC batch settlement. Teams running the zero-crypto Spend Firewall, self-hosting Open-Source Core, or using fiat-only Team Cloud pay **0% settlement fees**.

---

## Key Cloud Capabilities

### 1. Centralized Multi-Tenant Spend Firewall & 1-Click Kill-Switch
Evaluate every outbound agent tool or A2A call against centralized organization policies before a request is dispatched:
- **Per-agent daily USD ceilings** (`BLOCK_BUDGET_CAP` → HTTP `402`)
- **Pinned `did:erc8004` allowlists** (`BLOCK_DID_NOT_ALLOWED` → HTTP `403`)
- **Instant per-agent or global emergency kill-switch** (`BLOCK_KILL_SWITCH` → HTTP `429`)

### 2. Connect Any Open-Source Sidecar or Gateway in 30 Seconds

Connect any running `amortia-proxy`, `wrap_fastmcp()` server, or `EconomicMCPClient` to **Amortia Cloud** using a scoped Organization API Key (`amk_live_...`)—zero upstream code changes:

=== "Amortia Sidecar (`amortia-proxy`)"

    ```bash
    export AMORTIA_CLOUD_URL="https://app.amortia.cloud"
    export AMORTIA_CLOUD_API_KEY="amk_live_YOUR_SCOPED_KEY"
    export AMORTIA_CLOUD_AGENT_ID="defi-risk-orchestrator"
    export AMORTIA_CLOUD_FAIL_MODE="closed"   # "closed" (block on outage) or "open"

    amortia-proxy --target http://127.0.0.1:8000 --network anvil --port 8080
    ```

=== "Traefik ForwardAuth (Cloud Endpoint)"

    ```yaml
    http:
      middlewares:
        amortia-firewall:
          forwardAuth:
            address: "https://app.amortia.cloud/api/v1/ext-authz"
            trustForwardHeader: true
            authRequestHeaders:
              - "Authorization"          # Bearer amk_live_...
              - "X-Agent-Id"
              - "X-Provider-Did"
              - "X-Estimated-Cost-Usd"
            authResponseHeaders:
              - "X-Amortia-Decision"
              - "X-Amortia-Remaining-Budget-Usd"
    ```

    *(Prefer self-hosted `ForwardAuth` with zero external calls? Point `forwardAuth.address` directly to your local open-source `amortia-proxy` at `http://amortia-proxy.amortia.svc:8080/authz` — see [Enterprise Rollout](../guides/enterprise-rollout.md).)*

=== "NGINX `auth_request` (Cloud Endpoint)"

    ```nginx
    location /mcp {
        auth_request /_amortia_auth;
        proxy_pass http://upstream_mcp:8000;
    }

    location = /_amortia_auth {
        internal;
        proxy_pass https://app.amortia.cloud/api/v1/ext-authz;
        proxy_pass_request_body off;
        proxy_set_header Content-Length "";
        proxy_set_header Authorization "Bearer amk_live_YOUR_SCOPED_KEY";
        proxy_set_header X-Agent-Id $http_x_agent_id;
        proxy_set_header X-Original-URI $request_uri;
    }
    ```

### 3. Hosted Hash-Chained WORM Audit Vault & Compliance-Supporting Exports
Every verified `X-PAYMENT-RESPONSE` receipt ingested by `POST /api/v1/ingest/audit` is cryptographically verified via EIP-191 and sealed into a tenant-isolated, append-only `SHA-256` hash chain (`prev_vault_hash` → `vault_hash`).
- Inspect full cryptographic proofs (`output_hash`, `provider_address`, `receipt_signature`) in the web console.
- Export structured compliance-supporting bundles (`EU-AI-Act-Art12`, `FINMA-Audit-Trail`, `SOC2-CC7.2`) in **JSON** or **CSV** at any time. *(Note: Amortia provides technical controls that support compliance workflows, not formal regulatory certification.)*

### 4. Zero-Crypto Fiat Billing + Real-Time Alerting
- **Stripe Billing Meter Events:** Convert verified sub-cent agent usage into idempotent Stripe meter events (`1 unit = $0.0001`) so teams can bill internal departments or B2B customers in USD/CHF with zero crypto custody.
- **Slack & PagerDuty v2:** Structured alerts whenever a budget cap, untrusted DID, or emergency kill-switch fires.

---

## Request Private Beta Access or a Scoped Pilot

- **Schedule a 15-minute live walkthrough:** [cal.com/amortia-julius-landes/amortia-demo](https://cal.com/amortia-julius-landes/amortia-demo)
- **Email the founder directly:** [julius.landes@amortia.cloud](mailto:julius.landes@amortia.cloud)

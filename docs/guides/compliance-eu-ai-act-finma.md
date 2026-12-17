---
description: "Map EU AI Act Art. 12/14/15, GDPR/FADP data minimization, and Swiss FINMA 2023/1 operational controls directly to Amortia proxy and WORM audit primitives."
---

# EU AI Act (Art. 12 / 14 / 15) & Swiss FINMA 2023/1 Compliance Guide

Regulated European and Swiss enterprises deploying autonomous LLM agents and MCP tool servers face strict obligations around **record-keeping**, **human oversight / emergency stop**, **data residency / GDPR & FADP privacy**, and **immutable audit trails**. This page maps each regulatory control directly to concrete `amortia-proxy` primitives.

---

## 1. Control-to-Feature Mapping Matrix

| Regulation / Control | Requirement Summary | Amortia Primitive | Verification / Evidence |
|---|---|---|---|
| **EU AI Act Art. 12** *(Record-Keeping)* | Automatic, tamper-evident logging of AI system events throughout its operational lifetime, enabling traceability of model/tool invocations. | `AuditLedger` SHA-256 hash chain (`prev_record_hash` → `record_hash`) + provider EIP-191 ECDSA `MeteredReceipt` + S3 Object Lock (`COMPLIANCE`) / GCS Bucket Lock WORM. | Run `amortia-audit verify s3://bucket/prefix/` offline; exit code `0` confirms zero tampering, intact hash chain, and valid signatures. |
| **EU AI Act Art. 14** *(Human Oversight & Stop Button)* | Ability to monitor agent operation in real time and immediately interrupt / halt autonomous execution when anomalous behavior occurs. | `global_kill_switch: true`, per-agent `kill_switch: true`, hot-reloaded `amortia.yaml`, `mode: shadow` pre-prod verification, Slack / PagerDuty `webhooks:` at `50%`/`80%`/`100%` caps, and Prometheus alerts (`PrometheusRule`). | `403 BLOCK_KILL_SWITCH` / `BLOCK_GLOBAL_KILL_SWITCH` logged in Prometheus + signed audit/webhook alerts. |
| **EU AI Act Art. 15** *(Robustness & Resilience)* | Protection against runaway loops, unauthorized model/tool invocation, and upstream availability disruptions. | Hard hourly/daily USD & token caps, RPM rate limits, `allowed_models` / `denied_tools` allowlists, `VirtualAMMPool` / `LatencyPID` congestion control, and automatic multi-upstream `fallbacks:` + `UpstreamCircuitBreaker`. | `X-Amortia-Failover-From`, `amortia_proxy_failovers_total`, and TN-01 / TN-09 / TN-12 benchmarks (`23.9×–31.2×` retry-storm containment). |
| **GDPR Art. 5(1)(c) & Swiss FADP** *(Data Minimization)* | Avoid retaining sensitive customer prompts/completions in third-party logs or FinOps warehouses while preserving full auditability. | `--audit-hash-only` (or `audit_hash_only: true` in `amortia.yaml`): stores `SHA-256(request)`, `SHA-256(response)`, ECDSA signature, model, tokens, USD cost, `agent_id`, `team`, `cost_center`, `user_id`, `session_id`, `trace_id` — **zero raw prompt or completion PII**. | Inspect Parquet file: zero prompt text stored; `amortia-audit verify` still passes `100%`. |
| **Swiss FINMA Circ. 2023/1** *(Operational Risk, ICT & Data Residency)* | Critical ICT governance, key-segregation, Swiss/EU regional processing, immutable retention (up to 7–10 years), and deterministic cost/access attribution. | Virtual API Keys (`amk_...` / `sha256:<hex>`) with server-side key injection, zero-dependency regional Cloud IAM (**Azure Switzerland North**, **GCP Vertex AI `europe-west6` Zurich**, **AWS Bedrock `eu-central-2` Zurich**), S3/GCS WORM (`retention_days=2555` / `3650`), and `AMORTIA_ADMIN_TOKEN`. | `GET /admin/policy` (authenticated), DuckDB/SQL chargeback on flat Parquet columns, and S3 Object Lock retention headers. |

---

## 2. Reference Swiss/EU Regulated `amortia.yaml` (`apiVersion: amortia/v1`)

```yaml title="amortia.yaml"
apiVersion: amortia/v1
mode: enforce                     # Roll out with 'shadow' for 48h, then hot-reload to 'enforce'
default_action: deny              # Zero-trust: unlisted agents are blocked by default
require_api_key: true             # Cryptographically bind callers via Virtual API Keys
audit_hash_only: true             # GDPR / Swiss FADP: store SHA-256 hashes only, zero raw PII
admin_token_env: AMORTIA_ADMIN_TOKEN

api_keys:
  "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855":
    agent_id: advisory-rag-agent
    team: wealth-advisory
    cost_center: cc-ch-001
    allowed_models: ["gpt-4o*", "claude-sonnet-4*", "gemini-2.5-*"]

webhooks:
  - url: "${PAGERDUTY_FINOPS_WEBHOOK}"
    format: auto
    events: ["budget_warning", "budget_exceeded", "kill_switch", "shadow_would_block"]
    thresholds: [0.5, 0.8, 1.0]
    cooldown_seconds: 300
    secret_env: AMORTIA_WEBHOOK_SECRET

upstreams:
  azure_ch:
    provider: azure_openai
    base_url: "https://bank-prod-ch.openai.azure.com"
    api_key_env: AZURE_OPENAI_API_KEY
    deployment: gpt-4o-switzerland-north
    models: ["gpt-4o*"]
    fallbacks: ["bedrock_zh"]
    circuit_breaker_threshold: 3
    circuit_breaker_cooldown_s: 30

  bedrock_zh:
    provider: bedrock
    region: eu-central-2          # AWS Zurich (stdlib SigV4 + Converse / Converse-Stream)
    model_map:
      gpt-4o: "anthropic.claude-sonnet-4-20250514-v1:0"

  vertex_zh:
    provider: vertex_ai
    region: europe-west6          # GCP Zurich
    project_id: "${GCP_PROJECT_ID}"
    models: ["gemini-*"]

agents:
  advisory-rag-agent:
    max_spend_usd_per_hour: 25.0
    max_spend_usd_per_day: 250.0
    max_tokens_per_hour: 2000000
    max_calls_per_minute: 120
    denied_tools: ["shell_*", "db_drop_*"]
```

---

## 3. External Auditor Verification Runbook (Zero Network Required)

An internal or external auditor (e.g. FINMA / SOC 2 / ISO 27001 / EU AI Act notified body) can verify exported Parquet or S3 WORM ledgers completely offline without running `amortia-proxy` or accessing upstream LLM APIs:

```bash
# 1. Verify hash-chain continuity, EIP-191 provider receipts, and W3C DID syntax
amortia-audit verify "s3://finma-audit-vault/prod/2026/"

# 2. Generate FinOps & regulatory cost/usage attribution by cost center or user
amortia-audit summary "s3://finma-audit-vault/prod/2026/" --by cost_center
amortia-audit summary "s3://finma-audit-vault/prod/2026/" --by user --json
```

---

## 4. Supply-Chain Security & Observability Artifacts

- **CI Security Gate (`.github/workflows/security.yml`):** Automated `bandit` SAST, `pip-audit` CVE scanning, `trivy` container image scanning (`HIGH`/`CRITICAL`), and **CycloneDX 1.5 JSON SBOM** generation (`amortia-sbom.cdx.json`) on every push, release, and weekly schedule.
- **Grafana & Prometheus Operator:** Import [`deploy/grafana/amortia-overview.json`](https://github.com/amortia/amortia/blob/main/deploy/grafana/amortia-overview.json) and enable `observability.serviceMonitor.enabled=true` + `observability.prometheusRule.enabled=true` in the Helm chart for instant spend-burn, shadow-block, failover, and p95 overhead alerting.

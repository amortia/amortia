---
description: "Explore 6 self-contained runnable Amortia blueprints covering GPU RAG MCP, DeFi A2A marketplaces, pay-per-query analytics, Kubernetes AMM, and budget firewalls."
---

# Runnable Examples & Blueprints

The `examples/` directory contains six self-contained, end-to-end blueprints demonstrating Amortia across MCP, A2A, Kubernetes, enterprise zero-crypto firewalls, and MLflow 3 observability.

---

## Blueprint Matrix

| Example | Scenario | Pricing / Network | Deploy Target |
| :--- | :--- | :--- | :--- |
| **`01_gpu_rag_mcp/`** | Congestion-priced GPU / vLLM RAG MCP server with retry-storm budget cutoff | `eip1559` · `base-sepolia` | Docker Compose + CLI |
| **`02_defi_risk_a2a/`** | Competing `Fast-Premium` vs. `Economy-Batch` A2A marketplace (`did:erc8004`, urgency routing, congestion failover, `amortia-audit`) | `eip1559` + `amm` · `base-sepolia` | Docker Compose (2 sidecars) |
| **`03_pay_per_query_data_mcp/`** | Pay-per-query SQL / analytics MCP gateway (SQLite demo + optional `readonly=1` ClickHouse + periodic `/admin/settle`) | `eip1559` · `base-sepolia` | Docker Compose + settler |
| **`04_amm_sandbox_k8s/`** | Bounded-slot compute sandbox protected by a convex Virtual-AMM barrier | `amm` · `base-sepolia` | Docker Compose + **Kubernetes** |
| **`05_enterprise_budget_firewall/`** | Internal enterprise budget firewall & runaway-loop shield (zero crypto / zero on-chain funds) | `eip1559` · `anvil` (offline) | Docker Compose + `docker run` |
| **`06_mlflow_observability/`** | Native MLflow 3 GenAI Tracing (`/v1/traces` OTLP) + structured JSON logs + hash-chained receipt ledger | `eip1559` · `base-sepolia` | Docker Compose + MLflow UI (`:5001`) |

---

## Running the Flagship Multi-Provider A2A Demo (`02_defi_risk_a2a`)

Spins up two unmodified specialist auditors (`Fast-Premium` on `:8080` and `Economy-Batch` on `:8081`) behind separate `amortia-proxy` sidecars, runs 8 alternating high-urgency and low-urgency waves with live congestion pricing, and cryptographically audits every signed receipt:

```bash
git clone https://github.com/amortia/amortia.git
cd amortia

docker compose -f examples/02_defi_risk_a2a/docker-compose.yml up -d --build --wait
python3 examples/02_defi_risk_a2a/client.py
```

Expected output:

```text
Discovered 2 stake-verified A2A specialists:
  - DeFi-Risk-Auditor-Fast    @ http://localhost:8080 | did=did:erc8004:84532:0x502D6EAB...:1
  - DeFi-Risk-Auditor-Economy @ http://localhost:8081 | did=did:erc8004:84532:0x502D6EAB...:2

[Urgency-Driven Routing, Receipt Verification & Live Congestion Waves]
  Wave 1 (HIGH-URGENCY) -> http://localhost:8081 | status=completed | output_hash=0x7e5b09bf...
  Wave 3 (HIGH-URGENCY) -> http://localhost:8080 | status=completed | output_hash=0x21ee47e1...
  ...
[amortia-audit] PASS=True | records=8 | receipts_verified=8 | ledger=/tmp/defi_risk_a2a_audit.jsonl
```

Verify the generated ledger directly with the CLI:

```bash
amortia-audit verify /tmp/defi_risk_a2a_audit.jsonl
```

Tear down when finished:

```bash
docker compose -f examples/02_defi_risk_a2a/docker-compose.yml down
```

---

## Running with Live Prometheus & Grafana

Start the auto-provisioned observability stack alongside any example running on `:8080`:

```bash
docker compose -f deploy/observability/docker-compose.observability.yml up -d
```

Open Grafana at `http://localhost:3000/d/amortia-proxy-overview` and Prometheus at `http://localhost:9090`.

<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/amortia/amortia/main/brand/png/amortia-wordmark-dark.png" />
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/amortia/amortia/main/brand/png/amortia-wordmark-light.png" />
  <img alt="Amortia" src="https://raw.githubusercontent.com/amortia/amortia/main/brand/png/amortia-wordmark-dark.png" width="460" />
</picture>

### Open-Source W3C DID Identity, Dynamic Congestion Pricing, Cryptographic Receipt Auditing & Layer-2 USDC Batch Settlement for Unmodified MCP & A2A Agents

[![PyPI](https://img.shields.io/pypi/v/amortia.svg?color=0052FF)](https://pypi.org/project/amortia/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![CI](https://github.com/amortia/amortia/actions/workflows/ci.yml/badge.svg)](https://github.com/amortia/amortia/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB.svg?logo=python&logoColor=white)](pyproject.toml)
[![Solidity 0.8.26](https://img.shields.io/badge/solidity-0.8.26-363636.svg?logo=solidity)](contracts/src/EscrowBatchSettlement.sol)
[![Base L2](https://img.shields.io/badge/Base-L2%20ETH%20%2B%20USDC-0052FF.svg)](contracts/src/EscrowBatchSettlement.sol)

[**Website**](https://amortia.cloud/) · [**Research (12 Papers)**](https://amortia.cloud/research.html) · [**Docs**](https://amortia.cloud/docs/) · [**Interactive Demos**](https://amortia.cloud/docs/demos/) · [**Brand Kit**](https://amortia.cloud/brand/brand-kit.html) · [**6 Runnable Examples**](examples/README.md) · [**Security Audit Checklist**](contracts/SECURITY_AUDIT_CHECKLIST.md)

</div>

---

<p align="center">
  <img src="https://raw.githubusercontent.com/amortia/amortia/main/docs/assets/hero_architecture.png" alt="Amortia 3-Layer Architecture" width="96%" />
</p>

## Why Amortia?

The **Model Context Protocol (MCP)** standardizes how AI agents call tools, and the **Agent2Agent (A2A)** protocol standardizes how agents collaborate—yet neither answers **who you are paying**, **how congestion is priced**, **how runaway retry loops are stopped**, or **how outputs are cryptographically audited**.

**Amortia** wraps any unmodified **MCP server (`2025-03-26` Streamable HTTP)**, **A2A agent**, or **LLM / RAG / Media API** — **native Anthropic Claude (`/v1/messages` for Claude Code), native Google Gemini (`/v1beta/models/*`), OpenAI-compatible (`/v1/chat/completions`, `/v1/responses`, `/v1/embeddings`, `/v1/images/generations`, `/v1/audio/*` for OpenAI, DeepSeek, Kimi/Moonshot, OpenRouter, `vLLM`, Ollama & LiteLLM), plus Enterprise Cloud IAM (Azure OpenAI, Google Vertex AI & AWS Bedrock SigV4)** — with **zero upstream code changes**: as 1-line Python ASGI middleware, a multi-provider Docker/Kubernetes sidecar (with Virtual API Keys `amk_...`, automatic multi-upstream failover & circuit breakers, Slack/PagerDuty/HMAC budget webhooks, `mode: shadow` dry-run rollout, GDPR `--audit-hash-only` zero-crypto signed WORM audit trails with flat Parquet chargeback columns + `amortia-audit summary`, Redis/Valkey & PostgreSQL distributed `amortia.yaml` spend budgets, and `/authz` for Traefik/NGINX/Envoy), or a local stdio bridge for Claude Desktop & Cursor:

1. **Verifiable Decentralized Identity (`did:erc8004`):** Serves W3C DID Documents (`/.well-known/did.json`) and verifies on-chain ERC-8004 ownership and staked collateral before a single request is sent.
2. **Composable Pricing Engines & Metering (`x402`):** Combines 6 pricing engines (`fixed`, `tiered`, `eip1559`, `amm`, `latency_pid` p95 SLA control, `priority_lanes`) with 6 metering schedules (`per_call`, `per_tool`, 4× `token_asymmetric`, `cost_plus` margin pass-through, `outcome` SLA billing, `legacy_output`) and hard client-side EIP-712 budget caps (`24×–31×` retry-storm cutoff).
3. **Cryptographic Auditability (`amortia-audit`):** Every response returns a provider-signed SHA-256 `output_hash` receipt verified offline across **JSONL, Apache Parquet, S3 Object Lock (WORM), or GCS Bucket Lock (WORM)** (`amortia-audit verify`), alongside native **Prometheus `/metrics`**, **Grafana dashboards**, and **OpenTelemetry / MLflow 3** spans.
4. **Layer-2 ETH & ERC-20 USDC Batch Settlement (`EscrowBatchSettlement.sol` v2):** Off-chain cumulative EIP-712 payment vouchers settle asynchronously on Base L2 with `settleBatch()` / `settleBatchToken()` and fault-isolated `settleBatchSafe()` / `settleBatchTokenSafe()` (`1,130×` L2 gas compression — `78.8` L2 gas/call), supporting both **EOA and gas-bounded ERC-1271 smart wallets** (`staticcall{gas: 50_000}`), **$O(1)$ Pull-Over-Push** payouts, sponsored Paymaster funding (`depositTokenFor()`), refundable challenger-bond SLA slashing (`StakeSlashingAdapter.sol` v2), and an autonomous **Guarded-DP `amortia-settler`** daemon.

<p align="center">
  <img src="https://raw.githubusercontent.com/amortia/amortia/main/docs/assets/demo_walkthrough.gif" alt="Amortia Live Demo Walkthrough" width="92%" />
</p>

---

## 30-Second Quickstarts

### 1. Install from PyPI (or Run Zero-Install via `uvx`)

```bash
pip install amortia
# Optional extras (redis, postgres, parquet, s3, gcs, observability, mlflow, or enterprise):
pip install "amortia[enterprise,observability]"
```

This installs four production CLIs:
- `amortia-proxy` — Non-invasive HTTP/SSE dynamic pricing, W3C DID & receipt-signing sidecar (+ `amortia-proxy init`)
- `amortia-settler` — Autonomous Guarded-DP Layer-2 batch settlement daemon
- `amortia-audit` — Cryptographic offline/on-chain audit ledger verifier
- `amortia-bridge` — Local stdio ↔ paid HTTP MCP bridge for **Claude Desktop, Cursor, Windsurf & Cline**

### 2. Drop-In 1-Line Python Middleware (FastMCP / FastAPI / Starlette)

Zero Docker containers required — wrap any existing ASGI MCP or A2A app in one line:

```python
from amortia.proxy.middleware import wrap_asgi_app

# Wrap your existing FastMCP / FastAPI app directly in-process:
app = wrap_asgi_app(
    mcp_app,
    pricing_mode="eip1559",
    initial_unit_price_wei=10**14,
    storage_url="sqlite:///./econ_vouchers.db",  # survives restarts
)
```

Every call automatically gains `/.well-known/did.json`, `GET /metrics` (Prometheus), `x402` dynamic pricing, SSE token metering, and signed SHA-256 receipts.

### 3. Connect Claude Desktop / Cursor to Paid Remote MCP Servers

Add `amortia-bridge` to your `claude_desktop_config.json` or `.cursor/mcp.json` to cap spend per session and persist verifiable `amortia-audit` receipts locally:

```json
{
  "mcpServers": {
    "paid-risk-mcp": {
      "command": "uvx",
      "args": [
        "--from", "amortia",
        "amortia-bridge",
        "--url", "https://mcp.example.com",
        "--private-key", "${AMORTIA_CLIENT_KEY}",
        "--budget-wei", "5000000000000000",
        "--audit-log", "~/.amortia/audit.jsonl"
      ]
    }
  }
}
```

### 4. Sidecar + Pre-Built Prometheus & Grafana Stack

```bash
# Scaffold a production docker-compose + .env + starter amortia.yaml policy (sqlite | postgres | redis | valkey)
amortia-proxy init --target http://host.docker.internal:8000 --network base-sepolia --storage valkey --pricing amm --policy

# Or launch the live dual-provider A2A marketplace + Prometheus & Grafana (:3000)
docker compose -f examples/02_defi_risk_a2a/docker-compose.yml up -d --build --wait
docker compose -f deploy/observability/docker-compose.observability.yml up -d
python examples/02_defi_risk_a2a/client.py
amortia-audit verify /tmp/defi_risk_a2a_audit.jsonl
```

---

## Repository Structure

| Path | Description |
| :--- | :--- |
| [`packages/amortia/core/`](packages/amortia/core/) | EIP-712 voucher & receipt cryptography, W3C `did:erc8004`, composable `PricingEngine` (`fixed`, `tiered`, `eip1559`, `amm`, `latency_pid`, `priority_lanes`) & `MeteringSchedule` (`per_call`, `per_tool`, `token_asymmetric`, `cost_plus`, `outcome`), SQLite / pooled PostgreSQL (`FOR UPDATE`) / Redis & Valkey (Lua CAS + shared AMM) `VoucherStore`, Parquet / S3 & GCS WORM `audit_sinks`, `amortia-audit` CLI |
| [`packages/amortia/proxy/`](packages/amortia/proxy/) | FastAPI reverse proxy sidecar, 1-line `wrap_asgi_app` / `wrap_fastmcp` middleware, SSE streaming token metering, `GET /metrics` Prometheus exporter, `amortia-settler` Guarded-DP daemon |
| [`packages/amortia/router/`](packages/amortia/router/) | `EconomicMCPClient`, `EconomicA2ARouter` (urgency-aware routing + failover + budget circuit breaker), and `amortia-bridge` stdio CLI |
| [`contracts/`](contracts/) | Solidity `0.8.26` Foundry suite: `EscrowBatchSettlement.sol` v2 (ETH + ERC-20 USDC, gas-bounded ERC-1271, `settleBatchTokenSafe`, `depositTokenFor`, $O(1)$ Pull-Over-Push), `StakeSlashingAdapter.sol` v2 (refundable `challengerBond`), `MockERC8004Registry.sol`, `DeployBaseMainnetUSDC.s.sol` (20/20 unit + 1,000-run fuzz tests) |
| [`charts/amortia-proxy/`](charts/amortia-proxy/) | Production Helm v3 chart (Gateway or Pod Sidecar, HPA, PDB, Ingress, `ServiceMonitor`, `CronJob` settler) |
| [`deploy/`](deploy/) | Docker Compose sidecar, Kubernetes manifests, and auto-provisioned Prometheus + Grafana + Alertmanager stack |
| [`examples/`](examples/) | 6 self-contained runnable blueprints (GPU/vLLM RAG MCP, DeFi Risk A2A marketplace, SQLite/ClickHouse pay-per-query MCP, AMM Kubernetes sandbox, zero-crypto budget firewall, MLflow 3 tracing) |
| [`tests/`](tests/) | 60/60 unit, pricing/metering, in-flight AMM concurrency, storage, streaming, Prometheus, and live Foundry Anvil on-chain settlement integration tests |

---

## Verified Base Sepolia Contracts (`chainId: 84532`)

| Contract | Address | Role |
| :--- | :--- | :--- |
| `EscrowBatchSettlement` | [`0x82120fFb9F3e073Cc34e7829E2a59295313D9417`](https://sepolia.basescan.org/address/0x82120fFb9F3e073Cc34e7829E2a59295313D9417) | Cumulative EIP-712 batch settlement (ETH & ERC-20 USDC) + $O(1)$ Pull-Over-Push claims |
| `MockERC8004Registry` | [`0x502D6EAB5820B347c5421e032b9E4bf62fD51Cca`](https://sepolia.basescan.org/address/0x502D6EAB5820B347c5421e032b9E4bf62fD51Cca) | Decentralized `did:erc8004` identity & collateral registry |
| `StakeSlashingAdapter` | [`0x57b8217e491fE1F2d13d04fb7b56e3e08D5d1e15`](https://sepolia.basescan.org/address/0x57b8217e491fE1F2d13d04fb7b56e3e08D5d1e15) | Closed-loop schema & latency SLA dispute slashing |

---

## Development & Testing

```bash
# Python lint + unit & integration tests
ruff check packages examples tests
pytest -v

# Solidity unit + 256-run fuzz tests (requires Foundry)
cd contracts && forge test -vv
```

## Research & Technical Notes (TN-01 – TN-12)

Amortia originated from M.Sc. thesis research in Artificial Intelligence at the **University of Zurich (BDLT Group)** and is backed by **12 published empirical technical notes (HTML + downloadable LaTeX PDFs)** on **[amortia.cloud/research.html](https://amortia.cloud/research.html)**:

- **TN-01:** [1,130× Layer-2 Gas Amortization & O(1) Pull-Over-Push Solvency](https://amortia.cloud/research/l2-gas-amortization.html)
- **TN-02:** [Strictly Causal Guarded-DP Optimal Stopping Under L2 Fee Surges](https://amortia.cloud/research/guarded-dp-stopping.html)
- **TN-03:** [Runaway LLM Retry-Storm Containment & Sub-1% Proxy Overhead](https://amortia.cloud/research/llm-retry-containment.html)
- **TN-04:** [Stablecoin Denomination & Solvency Under Currency Depeg Shocks](https://amortia.cloud/research/usdc-depeg-solvency.html)
- **TN-05:** [Tail-Latency PID vs. Call-Count EIP-1559 on Heavy-Tailed Reasoning Workloads](https://amortia.cloud/research/latency-pid-vs-eip1559.html)
- **TN-06:** [Priority SLA Lane Isolation & Tip-Spread Equilibrium Under Saturated Fleets](https://amortia.cloud/research/priority-lanes-isolation.html)
- **TN-07:** [Outcome-Conditional Billing & Optimistic Schema Slashing Overhead](https://amortia.cloud/research/outcome-slashing.html)
- **TN-08:** [Base Mainnet USDC Multi-Tenant Settlement & Smart-Wallet Signers](https://amortia.cloud/research/usdc-smart-wallets.html)
- **TN-09:** [Composable Agent Economics: Benchmarking All 6 Pricing Engines & 6 Metering Schedules Against the Oracle](https://amortia.cloud/research/pricing-metering-matrix.html)
- **TN-10:** [Live Multi-Process TCP/HTTP Sidecar Stress, Keep-Alive Pooling & Native C `libsecp256k1`](https://amortia.cloud/research/live-http-sidecar.html)
- **TN-11:** [Live Datacenter GPU Validation: CUDA `vLLM` Continuous Batching, Priority Isolation & AMM Capacity Sizing](https://amortia.cloud/research/live-vllm-gpu.html)
- **TN-12:** [Live 3-Replica Scaling & `SIGKILL` Chaos: Valkey 8, PostgreSQL 16 & S3 Object Lock WORM](https://amortia.cloud/research/multireplica-chaos.html)

For research inquiries or academic collaboration, reach out via [julius.landes@amortia.cloud](mailto:julius.landes@amortia.cloud).

## License & Copyright

Copyright &copy; 2026 **Julius Lhamo Landes** (**Amortia™**).

The open-source software in this repository is licensed under the [Apache License 2.0](LICENSE) (see [NOTICE](NOTICE)). The **Amortia™** name, Amortia Prism logo, brand assets in `brand/`, and the commercial `Amortia Cloud` control plane are proprietary assets of Julius Lhamo Landes (all rights reserved). See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md) for guidelines.

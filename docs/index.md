---
description: "Discover Amortia Core v1.0.0: open-source AI agent spend firewall, per-agent USD budgets, signed SHA-256 receipts, /authz gateway hook, and optional Base L2 settlement."
math: true
---

# What is Amortia?

**Amortia** is an open-source (**Apache-2.0**) spend-firewall, multi-provider LLM gateway, W3C DID identity, and cryptographic audit middleware for unmodified **Anthropic Claude (Claude Code)**, **Google Gemini**, **OpenAI / DeepSeek / Kimi / vLLM**, **Model Context Protocol (MCP)** tool servers, and **Agent2Agent (A2A)** specialist agents.

It runs with **zero upstream code changes** — either as a multi-provider Docker/Kubernetes reverse-proxy sidecar (`amortia-proxy`) or as a 1-line in-process ASGI wrapper (`wrap_fastmcp` / `wrap_asgi_app`) — starting with zero crypto required and optionally scaling to Base L2 USDC batch settlement.

!!! tip "Using Cursor, Claude Code, or Windsurf?"
    Paste **`https://amortia.cloud/llms.txt`** (structured index) or **`https://amortia.cloud/llms-full.txt`** (complete Markdown docs) directly into your AI coding agent for accurate 1-prompt integration.

---

## Problems Amortia Solves

Production multi-agent deployments hit four structural failure modes that neither MCP nor A2A defines at the transport layer:

| Failure Mode | What Breaks Without Middleware | How Amortia Handles It |
| :--- | :--- | :--- |
| **Unbounded Retry Storms** | Malfunctioning LLM loops hammer paid tools or GPU backends until quotas or credit cards drain. | Hard pre-call per-agent USD/token caps (`amortia.yaml`, `BudgetExceededError`), instant global/per-agent kill-switches (`403 BLOCK_KILL_SWITCH`), and retry-storm circuit breakers halt runaway loops (**23.9x–31.2x** spend cutoff). |
| **Zero-Crypto Governance & Congestion Control** | Static rate limits collapse under heavy reasoning bursts and lack per-agent cost/SLA isolation across gateways. | Universal `/authz` hook for Traefik, NGINX, Envoy, Kong, and LiteLLM plus **6 Composable Pricing Engines** (`fixed`, `tiered`, **EIP-1559**, **Virtual-AMM**, **Tail-Latency PID**, **Priority Lanes**) and **6 Metering Schedules** (`per_call`, `per_tool`, `token_asymmetric`, `cost_plus`, `outcome`, `legacy_output`). |
| **Unverified Agent Identity & Audit Blind Spots** | Calling remote LLM/MCP/A2A endpoints leaves no tamper-evident proof of what ran or what it cost—while storing raw prompts creates GDPR/FADP risk. | Hash-only (`--audit-hash-only`) provider-signed **SHA-256 `output_hash`** receipts written to append-only JSONL, Parquet, S3 Object Lock WORM, or GCS Bucket Lock (`amortia-audit verify`), plus W3C DID (`did:erc8004`) identity at `/.well-known/did.json`. |
| **Optional Cross-Org Settlement Overhead** | *(Optional — off by default)* Settling sub-cent inter-organization tool calls on-chain per request incurs prohibitive gas fees. | Cumulative EIP-712 channel vouchers amortize thousands of calls into a single Base Layer-2 `settleBatch()` / `settleBatchToken()` call (**1,130x** L2 gas compression; **78.8 gas/call**). |

---

## Core Components

Amortia ships as a single Python package (`pip install amortia`), a multi-arch container image (`ghcr.io/amortia/amortia/amortia-proxy:1.0.0`), a Helm v3 chart, and Base Sepolia–verified Solidity `0.8.26` contracts (Foundry fuzz + Slither CI; external commercial audit planned prior to mainnet custody):

| Component | Package / Artifact | Role |
| :--- | :--- | :--- |
| **`amortia-proxy`** (`amortia.proxy`) | Sidecar CLI, Docker image, Helm chart, `wrap_fastmcp()` | Non-invasive reverse proxy sitting in front of `/v1/messages` (Anthropic / Claude Code), `/v1beta/models/*` (Gemini), `/v1/chat/completions` & `/v1/responses` (OpenAI, DeepSeek, Kimi/Moonshot, OpenRouter, `vLLM`/Ollama/LiteLLM), `/mcp`, and `/a2a`, plus `/authz` (`ForwardAuth` / Envoy `ext_authz`), Virtual API Keys (`amk_...`), `mode: shadow`, Redis/Valkey distributed `amortia.yaml` spend budgets, GDPR `--audit-hash-only` signed WORM receipts, `/readyz` graceful draining, `/.well-known/did.json`, `x402` quotes, and `/metrics` + OTLP traces. |
| **`amortia.router`** | `EconomicMCPClient`, `MultiProviderA2ARouter`, `amortia-bridge` | Client-side economic router and stdio bridge for Claude Desktop / Cursor. Enforces budget ceilings, verifies `did:erc8004` owners, routes by $J_i(j) = c_j + \alpha_i \hat{\ell}_j + \gamma_i r_j$, verifies `SHA-256` receipts, and writes append-only audit logs. |
| **`amortia.core`** | `amortia-audit`, `PricingEngine`, `MeteringSchedule`, `VoucherStore` | Composable pricing engines (`Fixed`, `Tiered`, `EIP1559`, `VirtualAMM`, `LatencyPID`, `PriorityLanes`), metering schedules (`per_call`, `per_tool`, `token_asymmetric`, `cost_plus`, `outcome`), EIP-712 voucher codecs, W3C DID parser/resolver, and offline/on-chain audit verifier. |
| **`amortia-settler`** | `amortia.proxy.settler` daemon | Strictly causal **Guarded L2 Optimal Stopping** daemon (volatility CV gate + OOD/Page-CUSUM guard + expanding-window Markov DP) that triggers `POST /admin/settle` when Base L2 gas is favorable. |
| **Base L2 Contracts** | `EscrowBatchSettlement.sol`, `StakeSlashingAdapter.sol` | Pull-Over-Push cumulative batch settlement supporting **native ETH** and **ERC-20 USDC** (`settleBatch` / `settleBatchToken`) plus deterministic SLA challenge/slashing. |

---

## 60-Second Install

=== "PyPI (Python 3.12+)"

    ```bash
    pip install amortia
    ```

    Optional extras:

    ```bash
    # Enterprise extras: Redis/Valkey, pooled PostgreSQL, Parquet, S3 & GCS WORM, OpenTelemetry
    pip install "amortia[enterprise,observability]"
    ```

=== "Docker (GHCR Multi-Arch)"

    ```bash
    docker pull ghcr.io/amortia/amortia/amortia-proxy:1.0.0
    ```

=== "Helm (OCI Registry)"

    ```bash
    helm upgrade --install my-mcp-amortia \
      oci://ghcr.io/amortia/amortia/charts/amortia-proxy \
      --version 1.0.0 \
      -f charts/amortia-proxy/values-enterprise-firewall.yaml
    ```

---

## Where to Go Next

- **[Multi-Provider LLM Gateway Guide](guides/multi-provider-gateway.md)** — Route Claude Code, Gemini, OpenAI, DeepSeek, Kimi K3 & vLLM through one gateway with Virtual API Keys (`amk_...`).
- **[Enterprise Rollout Guide](guides/enterprise-rollout.md)** — Roll out safely with `mode: shadow`, Valkey HPA distributed spend caps, GDPR `--audit-hash-only` S3/GCS WORM vaults, and Traefik/NGINX `/authz`.
- **[LangGraph, CrewAI, FastMCP & IDE Integrations](guides/framework-integrations.md)** — Copy-paste 1-line recipes for popular agent frameworks.
- **[`amortia.yaml` Schema](reference/amortia-yaml.md)** · **[Python API Reference](reference/python-api.md)** · **[HTTP Headers & Error Codes](reference/error-codes.md)** — Auto-generated typed API docs, YAML schema, and troubleshooting lookup.
- **[Quickstart (60s)](getting-started/quickstart.md)** & **[Changelog](getting-started/changelog.md)** — Scaffold a sidecar with `amortia-proxy init` or track `v0.4` → `v1.0.0` GA releases.
- **[Research (12 Technical Notes)](research/index.md)** & **[Interactive Wire Walkthrough](demos/wire-walkthrough.html)** — Empirical benchmarks, papers, and interactive wire payload explorer.

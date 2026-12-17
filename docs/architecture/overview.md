---
description: "Explore Amortia's 3-layer architecture connecting AI agents, amortia-proxy policy and pricing enforcement, WORM audit vaults, and optional Base L2 settlement."
---

# System Architecture & Agent Stack

Amortia operates as a **non-invasive economic, identity, and audit control plane** sitting directly on top of standard HTTP-based MCP and A2A transports.

---

## Where Amortia Fits in the Agent Stack

Each layer of the modern agent stack answers a distinct engineering concern:

```text
Layer 4  Amortia      W3C DID (did:erc8004) · HTTP 402 Pricing · EIP-712 Channels · SHA-256 Receipts · Base L2 Batching
Layer 3  A2A          Agent Cards (/.well-known/agent.json + x-econ) · Multi-Provider Task Delegation
Layer 2  MCP          JSON-RPC 2.0 (/mcp) · tools/list · tools/call · Resources, Prompts & Streamable SSE
Layer 1  Runtime      LLMs (vLLM, Claude, GPT, Gemini) · Frameworks (FastMCP, LangGraph, CrewAI, ADK)
```

- **MCP** connects an agent to stateless tools and data sources (`POST /mcp`).
- **A2A** lets autonomous agents discover each other (`/.well-known/agent.json`) and delegate complex tasks (`POST /a2a`).
- **Amortia** wraps both protocols over standard HTTP headers and `.well-known` discovery documents—adding congestion pricing, hard spend firebreaks, cryptographic provenance, and amortized settlement without modifying MCP/A2A schemas or upstream business logic.

---

## End-to-End Component Topology

![Amortia End-to-End System Topology](../assets/amortia-architecture.svg){ .excalidraw-img }

### Key Architectural Boundaries

1. **Zero Upstream Coupling:** Your MCP or A2A container listens only on `127.0.0.1:8000` (Kubernetes Pod sidecar) or an internal Docker bridge network. It never handles wallets, private keys, EIP-712 signatures, or pricing logic.
2. **Free Discovery Passthrough:** Read-only protocol discovery calls (`GET /healthz`, `GET /econ/status`, `GET /.well-known/did.json`, `GET /.well-known/agent.json`, `tools/list`, `resources/list`, `prompts/list`, `initialize`, `ping`) pass through without requiring payment headers.
3. **Off-Chain Fast Path, On-Chain Finality:** Every metered `tools/call` or `tasks/send` executes entirely off-chain over HTTP (~9–10 ms proxy overhead for signature verification and receipt signing). On-chain transactions occur asynchronously via `POST /admin/settle` in batches across all active client channels.
4. **Zero-Crypto Enterprise Mode:** Setting `AMORTIA_NETWORK=anvil` (or omitting RPC settlement) disables on-chain broadcasts while keeping 100% of the EIP-1559 congestion pricing, hard budget caps, retry-storm cutoff, Prometheus `/metrics`, MLflow OTLP traces, and signed `SHA-256` audit receipts active.

---

## Repository Package Layout

```text
amortia/
├── packages/
│   ├── amortia/        # Top-level convenience facade (`import amortia`)
│   ├── amortia.core/      # Pricing, EIP-712 vouchers, W3C DID, SQLite/Postgres storage, audit verifier
│   ├── amortia.proxy/     # FastAPI sidecar app, CLI (`init`), ASGI/FastMCP middleware, metrics, OTLP, settler daemon
│   └── amortia.router/    # EconomicMCPClient, MultiProviderA2ARouter, stdio `amortia-bridge`
├── contracts/
│   ├── src/            # EscrowBatchSettlement.sol, StakeSlashingAdapter.sol, MockERC8004Registry.sol
│   ├── script/         # DeployBase.s.sol (Base Mainnet 8453 & Base Sepolia 84532)
│   └── test/           # Foundry unit + 1,000-run fuzz tests
├── deploy/
│   ├── docker-compose.sidecar.yml
│   ├── k8s-sidecar.yaml
│   └── observability/  # Prometheus, alert rules, auto-provisioned Grafana dashboard
├── charts/amortia-proxy/  # Production Helm v3 chart (Gateway & Sidecar topologies)
└── examples/           # 6 self-contained runnable blueprints (MCP, A2A, K8s, MLflow)
```

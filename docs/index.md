# What is Amortia?

**Amortia** is an open-source (**Apache-2.0**) economic, identity, and cryptographic audit middleware for unmodified **Model Context Protocol (MCP)** tool servers and **Agent2Agent (A2A)** specialist agents.

It wraps existing MCP and A2A HTTP endpoints—either as an out-of-process Docker/Kubernetes reverse-proxy sidecar (`amortia-proxy`) or as a 1-line in-process ASGI wrapper (`wrap_fastmcp` / `wrap_asgi_app`)—without changing a single line of upstream agent code.

---

## Problems Amortia Solves

Production multi-agent deployments hit four structural failure modes that neither MCP nor A2A defines at the transport layer:

| Failure Mode | What Breaks Without Middleware | How Amortia Handles It |
| :--- | :--- | :--- |
| **Unbounded Retry Storms** | Malfunctioning LLM loops hammer paid tools or GPU backends until quotas or credit cards drain. | Client-side hard per-session budget caps (`BudgetExceededError`) and retry-storm circuit breakers halt runaway loops (**23.9x–31.2x** spend cutoff). |
| **Congestion & Naive Pricing** | Static API pricing collapses under burst load; naive per-call on-chain payments incur prohibitive gas and latency. | Composable **6 Pricing Engines** (`fixed`, `tiered`, **EIP-1559** $0 < \delta \le 0.25$, **Virtual-AMM** $V \cdot R = k$, **Tail-Latency PID** $\mathrm{p95}_t \le L^*$, **Priority Lanes**) $\times$ **6 Metering Schedules** (`per_call`, `per_tool`, `token_asymmetric`, `cost_plus`, `outcome`, `legacy_output`), paired with off-chain **EIP-712** cumulative channels. |
| **Unverified Agent Identity & Outputs** | Calling remote A2A/MCP endpoints offers no cryptographic proof of operator identity or response integrity. | W3C DID Core v1.0 (`did:erc8004`) served at `/.well-known/did.json`, plus provider-signed **SHA-256 `output_hash`** receipts verified across JSONL, Parquet, S3 WORM, or GCS WORM ledgers (`amortia-audit verify`). |
| **Settlement Gas Overhead** | Settling every sub-cent tool call on-chain makes micro-payments economically unviable. | Cumulative channel vouchers amortize hundreds of calls into a single Base Layer-2 `settleBatch()` / `settleBatchToken()` call (**1,130x** L2 gas compression; **78.8 gas/call**). |

---

## Core Components

Amortia ships as a single Python package (`pip install amortia`), a multi-arch container image (`ghcr.io/amortia/amortia/amortia-proxy:0.8.0`), a Helm v3 chart, and audited Solidity `0.8.26` contracts:

| Component | Package / Artifact | Role |
| :--- | :--- | :--- |
| **`amortia-proxy`** (`amortia.proxy`) | Sidecar CLI, Docker image, Helm chart, `wrap_fastmcp()` | Non-invasive reverse proxy sitting in front of `/mcp`, `/a2a`, and OpenAI-compatible `/v1/chat/completions` & `/v1/responses` (`vLLM`/Ollama/LiteLLM), plus `/authz` (`ForwardAuth` / Envoy `ext_authz`), declarative `amortia.yaml` spend policies, `/readyz` graceful draining, `/.well-known/did.json`, `x402` quotes, signed receipts, and `/metrics` + OTLP traces. |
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
    docker pull ghcr.io/amortia/amortia/amortia-proxy:0.8.0
    ```

=== "Helm (OCI Registry)"

    ```bash
    helm upgrade --install my-mcp-amortia \
      oci://ghcr.io/amortia/amortia/charts/amortia-proxy \
      --version 0.8.0 \
      -f charts/amortia-proxy/values-enterprise-firewall.yaml
    ```

---

## Where to Go Next

- **[Source & Spec Index](architecture/source-map.md)** & **[Interactive Wire Walkthrough](demos/wire-walkthrough.html)** — Jump straight to every spec, code module, and wire payload.
- **[Quickstart](getting-started/quickstart.md)** — Wrap a local MCP/A2A server, scaffold a sidecar with `amortia-proxy init`, or wire Claude Desktop / Cursor in 2 minutes.
- **[System Architecture](architecture/overview.md)** — Understand how Amortia fits above MCP and A2A across client, proxy, and Base L2 layers.
- **[Docker Images & Compose](deployment/docker.md)** — Production container setup, multi-stage image targets, and internal network isolation.
- **[Kubernetes Sidecars & Helm](deployment/kubernetes.md)** — Standalone gateway vs. co-located Pod sidecar topologies, HPA, Ingress hardening, and `ServiceMonitor`.
- **[Capabilities](capabilities/identity-and-did.md)** — Deep dive into `did:erc8004`, composable pricing engines & metering schedules, `amortia-audit`, and Base L2 USDC settlement.
- **[Amortia Cloud (Enterprise)](cloud/index.md)** — Multi-tenant Spend Firewall, Global Kill-Switch, Traefik/NGINX `ext_authz`, WORM Audit Vault, and EU AI Act / FINMA / SOC2 exports.

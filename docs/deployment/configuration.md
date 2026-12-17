---
description: "Complete reference for Amortia environment variables (AMORTIA_*), CLI flags, network presets, and HTTP proxy endpoints."
math: true
---

# Configuration & Environment Reference

`amortia-proxy` follows 12-factor configuration precedence:

```text
Explicit CLI Flag  >  Environment Variable (AMORTIA_*)  >  Network Preset (AMORTIA_NETWORK)  >  Built-In Default
```

---

## 1. Network Presets (`AMORTIA_NETWORK`)

| Preset | `chain_id` | `rpc_url` | `settlement_contract` | `erc8004_registry` | Canonical USDC (`--asset usdc`) |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`anvil`** *(default)* | `31337` | `http://127.0.0.1:8545` | `0x0000...1234` (override after local deploy) | `0x0000...8004` | *(none)* |
| **`base-sepolia`** | `84532` | `https://sepolia.base.org` | `0x82120fFb9F3e073Cc34e7829E2a59295313D9417` | `0x502D6EAB5820B347c5421e032b9E4bf62fD51Cca` | `0x036CbD53842c5426634e7929541eC2318f3dCF7e` |
| **`base-mainnet`** | `8453` | `https://mainnet.base.org` | *(set `AMORTIA_SETTLEMENT_CONTRACT` after deploy)* | *(set `AMORTIA_ERC8004_REGISTRY`)* | `0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913` |

`base-sepolia` also pre-wires `StakeSlashingAdapter` at `0x57b8217e491fE1F2d13d04fb7b56e3e08D5d1e15`.

---

## 2. Complete `AMORTIA_*` Environment Variable Table

### Core & Pricing
| Environment Variable | CLI Flag | Default | Description |
| :--- | :--- | :--- | :--- |
| `AMORTIA_TARGET` | `--target` | *(required)* | Upstream unmodified MCP/A2A base URL |
| `AMORTIA_NETWORK` | `--network` | `anvil` | Network preset (`anvil`, `base-sepolia`, `base-mainnet`) |
| `AMORTIA_HOST` | `--host` | `127.0.0.1` (`0.0.0.0` in Docker) | Bind interface |
| `AMORTIA_PORT` | `--port` | `8080` | Bind TCP port (also read by Docker `HEALTHCHECK`) |
| `AMORTIA_PRICING` | `--pricing` | `eip1559` | Pricing engine: `fixed`, `tiered`, `eip1559`, `amm`, `latency_pid`, or `priority_lanes` |
| `AMORTIA_PRIORITY_LANES` | `--priority-lanes` | `economy=0,standard=0.25,urgent=1.0` | Priority lane tip multipliers (`priority_lanes`) |
| `AMORTIA_DEFAULT_PRIORITY_LANE` | `--default-priority-lane` | `standard` | Default lane when `X-Amortia-Priority` is omitted |
| `AMORTIA_MAX_CONCURRENT` | `--max-concurrent` | *(unlimited)* | Upstream concurrency limit for priority queue jumping |
| `AMORTIA_TARGET_LATENCY_MS` | `--target-latency-ms` | `250.0` | Target p95 latency SLA in ms (`latency_pid`) |
| `AMORTIA_PID_KP` / `KI` / `KD` | `--pid-kp` / `ki` / `kd` | `0.14` / `0.0` / `0.28` | Velocity-form log-price PI/PID gains (`ki=0` default) |
| `AMORTIA_PID_EPOCH_SECONDS` | `--pid-epoch-seconds` | `1.0` | Fixed-cadence control epoch in seconds (`0` = per-call) |
| `AMORTIA_PID_IDLE_DECAY` | `--pid-idle-decay` | `0.15` | Fractional price decay per empty epoch (prevents zero-traffic freeze) |
| `AMORTIA_PID_HEADROOM` | `--pid-headroom` | `0.75` | Internal SLA headroom ratio $L_{\text{ctrl}} / L^*$ |
| `AMORTIA_TIERS` | `--tiers` | *(default curve)* | Graduated tier brackets for `tiered` pricing (`100:0,1000:500,*:200` or JSON) |
| `AMORTIA_TIER_SCOPE` | `--tier-scope` | `per_client` | Tier counter scope: `per_client` or `global` |
| `AMORTIA_METERING` | `--metering` | `legacy_output` | Metering schedule: `legacy_output`, `per_call`, `per_tool`, `token_asymmetric`, `cost_plus`, or `outcome` |
| `AMORTIA_OUTCOME_DEADLINE_MS` | `--outcome-deadline-ms` | *(none)* | SLA latency deadline in ms (`outcome`) |
| `AMORTIA_OUTCOME_FAILURE_FLOOR_WEI` | `--outcome-failure-floor-wei` | `0` | Charge floor on SLA breach/error (`outcome`) |
| `AMORTIA_OUTCOME_REQUIRED_KEYS` | `--outcome-required-keys` | *(none)* | Comma-separated required `result` keys (`outcome`) |
| `AMORTIA_COST_PLUS_MARGIN` | `--cost-plus-margin` | `0.20` | Markup fraction (`0.20` = +20%) on upstream cost (`cost_plus`) |
| `AMORTIA_USD_TO_WEI_RATE` | `--usd-to-wei-rate` | `1000000.0` | `1 USD` to settlement base units (`1e6` = Base USDC micro-units) |
| `AMORTIA_COST_PLUS_FLOOR_WEI` | `--cost-plus-floor-wei` | `0` | Minimum gateway floor charge in base units (`cost_plus`) |
| `AMORTIA_TOOL_MULTIPLIERS` | `--tool-multipliers` | *(none)* | Per-tool weight multipliers (`search=0.5,deep_audit=10` or JSON) |
| `AMORTIA_TOOL_PRICES` | `--tool-prices` | *(none)* | Explicit per-tool fixed unit prices (`search=500,deep_audit=15000` or JSON) |
| `AMORTIA_INPUT_TOKEN_WEIGHT` | `--input-token-weight` | `1.0` | Input token weight (`token_asymmetric`) |
| `AMORTIA_OUTPUT_TOKEN_WEIGHT` | `--output-token-weight` | `4.0` | Output token weight (`token_asymmetric`) |
| `AMORTIA_CACHED_TOKEN_WEIGHT` | `--cached-token-weight` | `0.25` | Cached input token weight (`token_asymmetric`) |
| `AMORTIA_TOKENS_PER_UNIT` | `--tokens-per-unit` | `1000` | Weighted tokens per billable unit (`token_asymmetric`) |
| `AMORTIA_BASE_FEE_WEI` | `--base-fee-wei` | `100000000000000` | Initial unit price in base units (wei or USDC micro-units) |
| `AMORTIA_MAX_CAPACITY` | `--max-capacity` | `4.0` | Provider utilization capacity per epoch |
| `AMORTIA_EPOCH_CALLS` | `--epoch-calls` | `4` | Paid calls per EIP-1559 adjustment window |

### Identity, Persistence & Settlement
| Environment Variable | CLI Flag | Default | Description |
| :--- | :--- | :--- | :--- |
| `AMORTIA_PROVIDER_KEY` | `--provider-key` | *(Anvil dev key)* | Provider EVM private key (use K8s/Docker Secret in prod) |
| `AMORTIA_AGENT_ID` | `--agent-id` | `1` | Registered ERC-8004 agent ID for `did:erc8004` |
| `AMORTIA_ERC8004_REGISTRY` | `--erc8004-registry` | *(from preset)* | ERC-8004 Identity Registry address |
| `AMORTIA_CHAIN_ID` | `--chain-id` | *(from preset)* | Override EVM chain ID |
| `AMORTIA_SETTLEMENT_CONTRACT` | `--settlement-contract` | *(from preset)* | Override `EscrowBatchSettlement` address |
| `AMORTIA_SETTLEMENT_TOKEN` | `--settlement-token` | `native` | `native` (ETH) or ERC-20 token address (e.g., Circle USDC) |
| `AMORTIA_SLA_CONTRACT` | `--sla-contract` | *(from preset)* | Optional `StakeSlashingAdapter` address (enables `X-SLA-COMMITMENT`) |
| `AMORTIA_RPC_URL` | `--rpc-url` | *(from preset)* | EVM JSON-RPC endpoint for `POST /admin/settle` |
| `AMORTIA_STORAGE_URL` | `--storage-url` | `memory://` | Voucher persistence DSN (`memory://`, `sqlite:///...`, `postgresql://...`) |

### Observability
| Environment Variable | CLI Flag | Default | Description |
| :--- | :--- | :--- | :--- |
| `AMORTIA_LOG_FORMAT` | `--log-format` | `text` | Structured audit log format (`text` or `json`) |
| `AMORTIA_MLFLOW_TRACKING_URI` | `--mlflow-tracking-uri` | *(disabled)* | MLflow 3.6+ URI (also reads `MLFLOW_TRACKING_URI`) |
| `AMORTIA_MLFLOW_EXPERIMENT` | `--mlflow-experiment` | `amortia-proxy` | MLflow experiment name |
| `AMORTIA_OTLP_ENDPOINT` | `--otlp-endpoint` | *(derived)* | Explicit OTLP/HTTP traces URL (also reads `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`) |

### Optional Amortia Cloud Control Plane
| Environment Variable | CLI Flag | Default | Description |
| :--- | :--- | :--- | :--- |
| `AMORTIA_CLOUD_URL` | `--cloud-url` | *(disabled)* | Amortia Cloud base URL (e.g., `https://app.amortia.cloud`) |
| `AMORTIA_CLOUD_API_KEY` | `--cloud-api-key` | *(disabled)* | Scoped organization API key (`amk_live_...`) |
| `AMORTIA_CLOUD_AGENT_ID` | `--cloud-agent-id` | `default-agent` | Policy ID in Amortia Cloud (overridable per call via `X-Agent-Id`) |
| `AMORTIA_CLOUD_FAIL_MODE` | `--cloud-fail-mode` | `closed` | Behavior if control plane is unreachable: `closed` (HTTP `503`) or `open` |
| `AMORTIA_CLOUD_USD_PER_UNIT` | `--cloud-usd-per-unit` | `0.05` | USD per metered unit when reporting non-USDC calls to the Spend Firewall |

---

## 3. Proxy HTTP Endpoints Reference

| Method & Path | Auth / Payment | Purpose |
| :--- | :--- | :--- |
| `GET /healthz` | Free | Liveness & readiness probe (`status`, `pricing_mode`, `provider`, `chain_id`, `unit_price_wei`) |
| `GET /econ/status` | Free | Live quote, active channel count, `total_metered_wei`, `total_settled_wei`, `storage_backend`, `x-econ` metadata |
| `GET /metrics` | Free | Prometheus / OpenMetrics scrape endpoint |
| `GET /.well-known/did.json` | Free | W3C DID Core v1.0 JSON-LD document (`did:erc8004`) |
| `GET /.well-known/agent.json` | Free | Upstream A2A Agent Card enriched with live `x-econ` block |
| `POST /mcp` | Discovery free · `tools/call` metered | MCP JSON-RPC 2.0 & Streamable HTTP SSE proxy |
| `POST /a2a` | Metered | A2A JSON-RPC task execution & SSE streaming proxy |
| `POST /admin/settle` | **Internal only** | Flush all unsettled cumulative channels to Base L2 in one batch transaction |

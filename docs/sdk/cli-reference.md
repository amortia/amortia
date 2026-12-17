---
description: "Command-line reference for amortia-proxy, amortia-audit, amortia-bridge, and amortia-settler flags, subcommands, and exit codes."
math: true
---

# CLI Reference

Installing `amortia` (`pip install amortia`) registers four branded CLI entrypoints alongside backwards-compatible `econ-*` aliases:

| Branded CLI | Alias | Module |
| :--- | :--- | :--- |
| `amortia-proxy` | `amortia-proxy` | `amortia.proxy.cli:main` |
| `amortia-settler` | `amortia-settler` | `amortia.proxy.settler:main` |
| `amortia-audit` | `amortia-audit` | `amortia.core.audit:main` |
| `amortia-bridge` | `amortia-bridge` | `amortia.router.mcp_bridge:main` |

---

## `amortia-proxy`

Runs the economic reverse-proxy sidecar in front of an unmodified MCP or A2A server.

```bash
amortia-proxy --target http://127.0.0.1:8000 [OPTIONS]
```

| Flag | Env Var | Default | Description |
| :--- | :--- | :--- | :--- |
| `--target` | `AMORTIA_TARGET` | *(required)* | Upstream MCP/A2A base URL |
| `--network` | `AMORTIA_NETWORK` | `anvil` | Network preset: `anvil`, `base-sepolia`, `base-mainnet` |
| `--host` | `AMORTIA_HOST` | `127.0.0.1` (`0.0.0.0` in Docker) | Bind host interface |
| `--port` | `AMORTIA_PORT` | `8080` | Bind TCP port |
| `--pricing` | `AMORTIA_PRICING` | `eip1559` | Pricing engine: `fixed`, `tiered`, `eip1559`, `amm`, `latency_pid`, or `priority_lanes` |
| `--priority-lanes` | `AMORTIA_PRIORITY_LANES` | `economy=0,standard=0.25,urgent=1.0` | Priority lane tip multipliers for `priority_lanes` |
| `--default-priority-lane` | `AMORTIA_DEFAULT_PRIORITY_LANE` | `standard` | Default lane when `X-Amortia-Priority` header is omitted |
| `--max-concurrent` | `AMORTIA_MAX_CONCURRENT` | *(unlimited)* | Concurrency limit enabling priority-lane queue jumping |
| `--target-latency-ms` | `AMORTIA_TARGET_LATENCY_MS` | `250.0` | Target p95 upstream latency SLA (ms) for `latency_pid` |
| `--pid-kp` / `--pid-ki` / `--pid-kd` | `AMORTIA_PID_KP` / `KI` / `KD` | `0.14` / `0.0` / `0.28` | Velocity-form log-price PI/PID gains (`ki=0` avoids double-integrator lag) |
| `--pid-epoch-seconds` | `AMORTIA_PID_EPOCH_SECONDS` | `1.0` | Fixed-cadence control epoch in seconds (`0` = per-call) |
| `--pid-idle-decay` | `AMORTIA_PID_IDLE_DECAY` | `0.15` | Per-epoch fractional price decay during zero-traffic epochs |
| `--pid-headroom` | `AMORTIA_PID_HEADROOM` | `0.75` | Internal SLA control headroom ratio $L_{\text{ctrl}} / L^*$ |
| `--tiers` | `AMORTIA_TIERS` | *(preset default)* | Graduated tier brackets for `--pricing tiered`, e.g. `100:0,1000:500,*:200` |
| `--tier-scope` | `AMORTIA_TIER_SCOPE` | `per_client` | Tier call-counter scope: `per_client` or `global` |
| `--metering` | `AMORTIA_METERING` | `legacy_output` | Metering schedule: `legacy_output`, `per_call`, `per_tool`, `token_asymmetric`, `cost_plus`, or `outcome` |
| `--outcome-deadline-ms` | `AMORTIA_OUTCOME_DEADLINE_MS` | *(none)* | SLA latency deadline (ms) for `outcome` mode |
| `--outcome-failure-floor-wei` | `AMORTIA_OUTCOME_FAILURE_FLOOR_WEI` | `0` | Fee billed on failed/breached calls in `outcome` mode |
| `--outcome-required-keys` | `AMORTIA_OUTCOME_REQUIRED_KEYS` | *(none)* | Comma-separated required JSON keys in `result` for `outcome` mode |
| `--cost-plus-margin` | `AMORTIA_COST_PLUS_MARGIN` | `0.20` | Markup fraction (`0.20` = +20%) for `cost_plus` upstream pass-through |
| `--usd-to-wei-rate` | `AMORTIA_USD_TO_WEI_RATE` | `1000000.0` | Conversion rate from `1 USD` to settlement base units (`1e6` = USDC micro-units) |
| `--cost-plus-floor-wei` | `AMORTIA_COST_PLUS_FLOOR_WEI` | `0` | Minimum charge floor in base units for `cost_plus` |
| `--tool-multipliers` | `AMORTIA_TOOL_MULTIPLIERS` | *(none)* | Per-tool weight multipliers, e.g. `search=0.5,deep_audit=10` |
| `--tool-prices` | `AMORTIA_TOOL_PRICES` | *(none)* | Explicit per-tool fixed unit prices, e.g. `search=500,deep_audit=15000` |
| `--input-token-weight` | `AMORTIA_INPUT_TOKEN_WEIGHT` | `1.0` | Input token weight for `token_asymmetric` metering |
| `--output-token-weight` | `AMORTIA_OUTPUT_TOKEN_WEIGHT` | `4.0` | Output token weight for `token_asymmetric` metering |
| `--cached-token-weight` | `AMORTIA_CACHED_TOKEN_WEIGHT` | `0.25` | Cached input token weight for `token_asymmetric` metering |
| `--tokens-per-unit` | `AMORTIA_TOKENS_PER_UNIT` | `1000` | Weighted tokens per billable unit for `token_asymmetric` metering |
| `--base-fee-wei` | `AMORTIA_BASE_FEE_WEI` | `100000000000000` (`1e14`) | Initial unit price in wei or token micro-units |
| `--max-capacity` | `AMORTIA_MAX_CAPACITY` | `4.0` | Capacity per epoch window |
| `--epoch-calls` | `AMORTIA_EPOCH_CALLS` | `4` | Paid calls per EIP-1559 adjustment epoch |
| `--settlement-token` | `AMORTIA_SETTLEMENT_TOKEN` | `native` | `native` (ETH) or ERC-20 token address (e.g., Base USDC) |
| `--storage-url` | `AMORTIA_STORAGE_URL` | `memory://` | `memory://`, `sqlite:///...`, or `postgresql://...` |
| `--provider-key` | `AMORTIA_PROVIDER_KEY` | *(Anvil dev key)* | Provider EVM signing key (prefer env/Secret in prod) |
| `--agent-id` | `AMORTIA_AGENT_ID` | `1` | ERC-8004 registered agent ID |
| `--erc8004-registry` | `AMORTIA_ERC8004_REGISTRY` | *(from preset)* | Override ERC-8004 Identity Registry address |
| `--chain-id` | `AMORTIA_CHAIN_ID` | *(from preset)* | Override EVM chain ID |
| `--settlement-contract` | `AMORTIA_SETTLEMENT_CONTRACT` | *(from preset)* | Override `EscrowBatchSettlement` address |
| `--sla-contract` | `AMORTIA_SLA_CONTRACT` | *(from preset)* | Override `StakeSlashingAdapter` address |
| `--rpc-url` | `AMORTIA_RPC_URL` | *(from preset)* | Override EVM JSON-RPC endpoint for `/admin/settle` |
| `--mlflow-tracking-uri` | `AMORTIA_MLFLOW_TRACKING_URI` | *(disabled)* | MLflow 3.6+ server URI for OTLP trace export |
| `--mlflow-experiment` | `AMORTIA_MLFLOW_EXPERIMENT` | `amortia-proxy` | MLflow experiment name |
| `--otlp-endpoint` | `AMORTIA_OTLP_ENDPOINT` | *(derived)* | Explicit OTLP/HTTP traces URL |
| `--log-format` | `AMORTIA_LOG_FORMAT` | `text` | Structured audit log format (`text` or `json`) |
| `--cloud-url` | `AMORTIA_CLOUD_URL` | *(disabled)* | Optional Amortia Cloud control-plane URL |
| `--cloud-api-key` | `AMORTIA_CLOUD_API_KEY` | *(disabled)* | Scoped `amk_live_...` organization API key |
| `--cloud-agent-id` | `AMORTIA_CLOUD_AGENT_ID` | `default-agent` | Agent policy ID in Amortia Cloud |
| `--cloud-fail-mode` | `AMORTIA_CLOUD_FAIL_MODE` | `closed` | Unreachable behavior: `closed` (block) or `open` |
| `--cloud-usd-per-unit` | `AMORTIA_CLOUD_USD_PER_UNIT` | `0.05` | USD per metered unit for cloud spend reporting |

---

## `amortia-proxy init`

Scaffolds a ready-to-run Docker sidecar bundle (`.env.amortia`, `docker-compose.amortia.yml`, executable `verify_sidecar.sh`, `README_SIDECAR.md`, and `./data` directory):

```bash
amortia-proxy init \
  --target http://host.docker.internal:8000 \
  --network base-sepolia \
  --pricing eip1559 \
  --asset usdc \
  --storage sqlite \
  --port 8080 \
  --agent-id 1 \
  --out-dir ./amortia-sidecar
```

| Flag | Choices / Default | Description |
| :--- | :--- | :--- |
| `--target` | `http://host.docker.internal:8000` | Upstream MCP/A2A server URL |
| `--network` | `anvil`, `base-sepolia`, `base-mainnet` (`base-sepolia`) | Network preset |
| `--pricing` | `eip1559`, `amm` (`eip1559`) | Pricing engine |
| `--asset` | `eth`, `usdc` (`eth`) | Settlement denomination (`usdc` sets canonical Base USDC + `1000` micro-unit base fee) |
| `--storage` | `sqlite`, `postgres`, `memory` (`sqlite`) | Persistence backend (`postgres` also generates a `postgres:16-alpine` service) |
| `--port` | `8080` | Host port exposed for `amortia-proxy` |
| `--agent-id` | `1` | ERC-8004 agent ID |
| `--out-dir` | `amortia-sidecar` | Target output directory |
| `--force` | `false` | Overwrite existing files in `--out-dir` |

---

## `amortia-settler`

Autonomous **Guarded L2 Optimal Stopping** daemon monitoring `/econ/status` and Base L2 `baseFeePerGas`.

```bash
amortia-settler --proxy-url http://127.0.0.1:8080 --rpc-url https://sepolia.base.org [OPTIONS]
```

| Flag | Env Var | Default | Description |
| :--- | :--- | :--- | :--- |
| `--proxy-url` | `AMORTIA_PROXY_URL` | `http://127.0.0.1:8080` | Running `amortia-proxy` base URL |
| `--rpc-url` | `AMORTIA_RPC_URL` | `https://sepolia.base.org` | Base L2 JSON-RPC endpoint |
| `--min-unsettled-wei` | `AMORTIA_MIN_UNSETTLED_WEI` | `100000000000000` (`1e14`) | Minimum unsettled balance before evaluating settlement |
| `--max-defer-epochs` | `AMORTIA_MAX_DEFER_EPOCHS` | `12` | Hard deferral deadline during L2 gas spikes |
| `--interval-s` | `AMORTIA_SETTLER_INTERVAL_S` | `120` | Polling interval in seconds |
| `--once` | — | `false` | Run one poll/settle cycle and exit (for K8s CronJobs) |
| `--dry-run` | — | `false` | Print Guarded-DP decision JSON without calling `/admin/settle` |

---

## `amortia-audit`

Cryptographically verifies hash-chained JSONL audit ledgers offline or against live Base L2 ERC-8004 registries.

```bash
# Offline verification (hash chain + EIP-712 client vouchers + EIP-191 provider receipts)
amortia-audit verify /tmp/amortia_audit.jsonl

# Include live ERC-8004 on-chain DID owner verification
amortia-audit verify /tmp/amortia_audit.jsonl --rpc-url https://sepolia.base.org
```

Exits with code `0` on `PASS` and non-zero if any hash, signature, cost ceiling, or DID ownership check fails.

---

## `amortia-bridge`

Local stdio-to-HTTP MCP bridge for Claude Desktop, Cursor, Windsurf, and Cline.

```bash
amortia-bridge --url http://127.0.0.1:8080 --budget-wei 10000000000000000 [OPTIONS]
```

| Flag | Env Var | Default | Description |
| :--- | :--- | :--- | :--- |
| `--url` | `AMORTIA_REMOTE_MCP_URL` | `http://127.0.0.1:8080` | Remote `amortia-proxy` base URL |
| `--client-key` | `AMORTIA_CLIENT_KEY` | *(Anvil dev key)* | Client EVM signing key for EIP-712 vouchers |
| `--budget-wei` | `AMORTIA_BUDGET_WEI` | `10000000000000000` (`1e16`) | Hard per-session budget ceiling |
| `--max-units-per-call` | `AMORTIA_MAX_UNITS_PER_CALL` | `5` | Max pre-authorized units per single call |
| `--audit-log` | `AMORTIA_AUDIT_LOG` | `~/.amortia/stdio_audit.jsonl` | Path to append-only JSONL audit ledger |
| `--require-did` | — | `false` | Fail closed if provider lacks verified `did:erc8004` |
| `--rpc-url` | `AMORTIA_RPC_URL` | *(optional)* | Base L2 RPC URL for live ERC-8004 owner lookup |
| `--print-claude-config` | — | `false` | Print ready-to-paste `mcpServers` JSON and exit |
| `--server-name` | — | `amortia-remote` | Server key name used with `--print-claude-config` |

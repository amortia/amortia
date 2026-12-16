# Changelog & Release History

All open-source releases of `amortia` on [PyPI](https://pypi.org/project/amortia/) and [GitHub Releases](https://github.com/amortia/amortia/releases). Every mechanism is empirically validated in our [12 Technical Notes](../research/index.md).

---

## `v0.8.0` — Universal Multi-Provider Enterprise Gateway

- **Native Anthropic & Gemini Gateways:** Added `POST /v1/messages` (JSON + SSE + `/v1/messages/count_tokens`) for Claude Code & Anthropic SDKs, and `POST /v1beta/models/{model}:generateContent` / `:streamGenerateContent` for Google Gemini (`google-genai`).
- **Multi-Provider Model-Prefix Routing & URL Normalization:** Route `claude-*`, `gemini-*`, `deepseek-*`, `kimi-*`/`moonshot-*`, and `gpt-*`/`o3*` through one `amortia-proxy` via `upstreams:` in `amortia.yaml`; fixed double-`/v1` & `/v1beta` URL paths (`join_upstream_url()`).
- **2026 Frontier Model Pricing Table:** Added GPT-4.1/5/o3, Claude 3.7/4, Gemini 2.5/3, DeepSeek-V3/R1, Kimi K2/K3, Qwen3, Grok-3 with automatic `0.25×` cached-input discounting & reasoning token accounting.
- **Zero-Crypto Signed Audit Trail + `--audit-hash-only`:** All `/v1/*`, `/v1/messages`, and `/v1beta/models/*` calls now emit EIP-191 ECDSA-signed `MeteredReceipt`s + SHA-256 hash chains to JSONL/Parquet/S3 WORM/GCS WORM without requiring crypto vouchers.
- **Virtual API Keys (`amk_...`), Upstream Key Injection, `/admin/*` Auth & `mode: shadow`:** Constant-time virtual key verification (`plaintext`, `${ENV}`, `sha256:<hex>`), unspoofable `agent_id` binding, `--admin-token`, and dry-run `shadow` mode.
- **Distributed Redis/Valkey Policy Counters:** Atomic Lua sliding-window counters share rolling 1h/24h USD, token, and RPM budgets across all stateless K8s HPA replicas.

## `v0.7.0` — Enterprise Gateway, OpenAI `/v1/*` Passthrough & Live-Services CI

- Added native OpenAI-compatible `/v1/chat/completions`, `/v1/responses`, `/v1/models` passthrough (streaming SSE + `stream_options` injection).
- Added universal `/authz` & `/authz/report` hooks for Traefik `ForwardAuth`, NGINX `auth_request`, and Envoy HTTP `ext_authz`.
- Added declarative hot-reloaded `amortia.yaml` policy engine and graceful Kubernetes `SIGTERM` draining (`/readyz` → `503`, instant AMM lease release, audit flush).
- Added live Valkey 8 + PostgreSQL 16 + RustFS S3 Object Lock (WORM) CI job and published **TN-12**.

## `v0.6.0` — Stateless Multi-Replica Storage & Enterprise WORM Audit Vaults

- Added `RedisVoucherStore` (`redis://`, `valkey://`) with pure-Lua arbitrary-precision `uint256` CAS and TTL-leased ZSET shared `VirtualAMMPool` slots.
- Hardened `PostgresVoucherStore` with `psycopg_pool.ConnectionPool` + `SELECT ... FOR UPDATE` row locking and `UniqueViolation` retry.
- Added columnar Apache Parquet, Amazon S3 / Cloudflare R2 Object Lock (WORM), and Google Cloud Storage Bucket Lock (WORM) audit sinks + offline `amortia-audit verify`.

## `v0.5.0` – `v0.5.3` — Smart-Contract Hardening, Keep-Alive Pools & Live GPU Validation

- **`v0.5.3`:** Default 60s LLM timeouts on `EconomicMCPClient` & pooled `MultiProviderA2ARouter`; published **TN-11** (live NVIDIA L4 CUDA `vLLM` validation).
- **`v0.5.2`:** Persistent HTTP/1.1 keep-alive connection pooling + native C `libsecp256k1` (`coincurve`) achieving `0.98 ms` median overhead / `1,275 req/s` (**TN-10**).
- **`v0.5.1`:** In-flight Little's-Law `VirtualAMMPool` slot reservation (**TN-09**).
- **`v0.5.0`:** `EscrowBatchSettlement` v2 (gas-bounded ERC-1271 `50,000` gas, `settleBatchSafe`), `StakeSlashingAdapter` v2 (refundable challenger bonds), HTTP 5xx channel-sync fix (**TN-07**, **TN-08**).

## `v0.4.0` – `v0.4.1` — Composable 6×6 Pricing × Metering Engines

- Added `latency_pid` (velocity-form log-price PI with fixed-cadence epochs & idle decay, **TN-05**), `priority_lanes` + `AsyncPriorityGate` (**TN-06**), `tiered`, `token_asymmetric`, `cost_plus`, and `outcome` SLA metering.

---
description: "Release history and changelog for Amortia from initial skeleton through v1.0.0 GA including Cloud IAM streaming failover, SBOM CI, and compliance guides."
---

# Changelog & Release History

All open-source releases of `amortia` on [PyPI](https://pypi.org/project/amortia/) and [GitHub Releases](https://github.com/amortia/amortia/releases). Every mechanism is empirically validated in our [12 Technical Notes](../research/index.md).

---

## `v1.0.0` GA — SemVer Stable Enterprise Gateway, Cloud IAM Streaming, Grafana/PrometheusRule & Supply-Chain Security

- **SemVer v1 Configuration Contract (`apiVersion: amortia/v1`):** Froze the `amortia.yaml` schema (`apiVersion: amortia/v1`), Parquet audit analytics columns, `X-Amortia-*` headers, and Solidity v2 settlement ABI, plus ergonomic `upstreams:` shorthands (`deployment:`, `region:` for Vertex AI, and `aws_access_key_env:` / `aws_secret_key_env:`).
- **Cloud IAM Streaming Parity & Pre-First-Byte Failover:** Added unified `_open_stream_with_failover()` across OpenAI `/v1/chat/completions`, Anthropic `/v1/messages`, and Google Gemini `/v1beta/models/*:streamGenerateContent` supporting SSE streaming on **Azure OpenAI**, **Google Vertex AI** (`:streamGenerateContent?alt=sse` / `:streamRawPredict`), and **AWS Bedrock** (`/converse-stream` via a zero-dependency pure-Python `AWSEventStreamDecoder` binary frame parser + OpenAI SSE translator), failing over transparently before the first byte on `429`/`5xx`/transport errors.
- **Grafana Dashboard, FinOps Metrics & Helm `PrometheusRule`:** Added live `amortia_proxy_spend_usd_total`, `amortia_proxy_failovers_total`, and `amortia_proxy_draining` Prometheus metrics, an auto-provisioned 10-panel Grafana 11 dashboard (`deploy/grafana/amortia-overview.json` + `deploy/grafana/docker-compose.yml`), Helm `observability.prometheusRule` alerting CRD (5 production rules), and upgraded the Helm readiness probe to `/readyz`.
- **Supply-Chain Security & EU AI Act / FINMA Compliance:** Expanded `.github/workflows/security.yml` with **Bandit SAST**, **`pip-audit`**, **Trivy container CVE scan**, and **CycloneDX 1.5 JSON SBOM** alongside Solidity **Slither + 1,000-run Foundry fuzzing**, plus published the dedicated [EU AI Act & Swiss FINMA 2023/1 Compliance Guide](../guides/compliance-eu-ai-act-finma.md).

## `v0.9.1` — PostgreSQL Distributed Policy Counter Hotfix

- **Live PostgreSQL 16 Fix:** Fixed `LocalPolicyEngine.attach_postgres()` calling `_acquire()` instead of `PostgresVoucherStore._acquire_conn()`, caught immediately by the live PostgreSQL 16 multi-replica integration test in CI.

## `v0.9.0` — Enterprise Cloud IAM, Failover, Webhooks, MCP `2025-03-26` & Multi-Modal RAG Gateway

- **OpenAI Multi-Modal & RAG Endpoints (REQ-01):** Added native `POST /v1/embeddings`, `POST /v1/images/generations`, `POST /v1/audio/speech`, `POST /v1/audio/transcriptions`, and `POST /v1/audio/translations` passthrough with embedding/media pricing (`text-embedding-3-*`, `gemini-embedding-001`, `voyage-3*`, `gpt-image-1`, `dall-e-3`, `tts-1*`, `whisper-1`), Virtual Keys, policy/shadow mode, binary audio SHA-256 hashing, and signed `AuditLedger` receipts.
- **Full MCP Streamable HTTP `2025-03-26` (REQ-02):** Bidirectional `Mcp-Session-Id`, `MCP-Protocol-Version`, `Last-Event-ID`, and `traceparent` forwarding across `POST /mcp`, `202 Accepted` empty-body notification support, plus new `GET /mcp` server-initiated SSE stream relay and `DELETE /mcp` session teardown.
- **Budget Threshold & Kill-Switch Webhooks (REQ-03):** Added async `webhooks:` engine (`WebhookDispatcher`) in `amortia.yaml` supporting Slack Block Kit, PagerDuty Events v2, and generic JSON HTTP (with HMAC-SHA256 `X-Amortia-Signature` and cooldown deduplication) for `50%` / `80%` / `100%` budget thresholds, `kill_switch`, and `shadow_would_block` alerts.
- **Per-Session / Per-Tenant & W3C `traceparent` Chargeback Attribution (REQ-04):** Extract and forward `X-Amortia-Session-Id` (or `Mcp-Session-Id`), `X-Amortia-User-Id`, and `X-Amortia-Trace-Id` (or W3C `traceparent`), persisted as 10 first-class flat Parquet analytics columns (`agent_id`, `team`, `cost_center`, `session_id`, `user_id`, `trace_id`, `model`, `cost_usd`, `input_tokens`, `output_tokens`).
- **Automatic Multi-Upstream Failover & Circuit Breaker (REQ-05):** Declarative `fallback:` / `fallbacks:`, `model_map:`, `failover_statuses`, and per-upstream `UpstreamCircuitBreaker` (`circuit_breaker_threshold`, `circuit_breaker_cooldown_s`) across OpenAI, Anthropic, Gemini, and Cloud IAM routes, stamping `X-Amortia-Failover-From`.
- **Zero-Dependency Enterprise Cloud IAM Upstreams (REQ-06):** Added native `azure_openai`, `vertex_ai` (e.g., `europe-west6` Zurich), and `bedrock` (`eu-central-2` Zurich via stdlib-only AWS4-HMAC-SHA256 SigV4 + OpenAI ↔ Bedrock Converse translation).
- **FinOps CLI & PostgreSQL Distributed Policy Counters (REQ-07):** Added `amortia-audit summary <ledger> --by agent|model|team|user|session|cost_center|protocol [--json]` and `LocalPolicyEngine.attach_postgres()` so `--storage-url postgresql://...` shares rolling policy budgets across all Kubernetes HPA replicas without requiring Redis/Valkey.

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

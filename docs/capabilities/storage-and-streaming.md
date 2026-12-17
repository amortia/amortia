---
description: "Configure durable multi-replica storage (SQLite WAL, Valkey/Redis Lua CAS, PostgreSQL 16), S3/GCS WORM Parquet sinks, and SSE streaming token metering."
math: true
---

# Durable Storage, Audit Sinks & SSE Streaming

Production sidecars must survive container restarts without losing unsettled EIP-712 vouchers, scale across stateless Kubernetes replicas without nonce races, stream immutable audit receipts to compliance vaults, and meter real-time SSE responses without buffering entire LLM outputs in memory.

---

## 1. Durable Voucher Persistence (`AMORTIA_STORAGE_URL`)

`amortia.core.storage` implements a `VoucherStore` abstraction with four backends configured via `--storage-url` / `AMORTIA_STORAGE_URL` (or `amortia-proxy init --storage <backend>`):

| Backend | URL Format | Best For | Multi-Replica HPA Safety |
| :--- | :--- | :--- | :--- |
| **In-Memory** | `memory://` *(default)* | Ephemeral dev, unit tests, zero-crypto firewalls | Single-process only (`RLock`). |
| **SQLite WAL** | `sqlite:///./data/vouchers.db` or `sqlite:////data/vouchers.db` | Single-replica Docker Compose & Pod sidecars | Crash-safe WAL + `BEGIN IMMEDIATE` serialization; mount `/data`. |
| **PostgreSQL** | `postgresql://user:pass@host:5432/amortia` | Multi-replica K8s (`HPA >= 2`), RDS, Cloud SQL, Neon, Supabase | True multi-writer `SELECT ... FOR UPDATE` row locking + `psycopg_pool.ConnectionPool` + non-blocking async offload (`pip install "amortia[postgres]"`). |
| **Redis / Valkey** | `redis://host:6379/0`, `rediss://...`, `valkey://...`, `valkeys://...` | Stateless K8s HPA fleets + shared `VirtualAMMPool` pricing | Atomic arbitrary-precision `uint256` Lua CAS + **TTL-leased ZSET shared AMM capacity slots** (`pip install "amortia[redis]"`). |

### Safe `uint256` Serialization

All SQL and Redis/Valkey backends store wei / token base units (`cumulative_authorized`, `max_call_cost`, `cumulative_metered_wei`, `last_settled_wei`, `channel_id`) as decimal `TEXT` strings. In `RedisVoucherStore`, the atomic Lua `commit_call` and `mark_settled` scripts implement pure-Lua arbitrary-precision decimal addition and comparison so `uint256` balances never suffer 64-bit integer overflow (`> 2^63 - 1`) or Lua 53-bit IEEE-754 float truncation (`> 9.007e15`).

### Stateless Multi-Replica Scaling (`HPA >= 2`)

- **Redis / Valkey (`--storage redis` / `valkey`):**
  1. Every paid call runs a live pre-check + atomic server-side Lua CAS (`commit_call`) rejecting stale/replayed nonces and over-authorized concurrent races with a clean `402` quote refresh—no sticky ingress routing required.
  2. When running `pricing_mode="amm"`, active slots are leased in a Redis Sorted Set (`ZSET`) with millisecond expiration scores (`ZREMRANGEBYSCORE` reaps expired leases on every acquire/release/quote). Every stateless pod quotes the exact same cluster-wide Little's-Law curve $p(t) = p_0 (R_0 / (R_0 - N_{\text{cluster}}(t)))^2$, and an OOMKilled pod can never permanently leak capacity slots.
- **PostgreSQL (`--storage postgres`):**
  1. Automatically enables `psycopg_pool.ConnectionPool` (`min_size=2`, `max_size=16`) when `psycopg-pool` is installed (included in `amortia[postgres]`), offloading remote DB RTTs from FastAPI's event loop via `asyncio.to_thread`.
  2. Executes `SELECT ... FOR UPDATE` row-level locking on every channel commit (with automatic `UniqueViolation` retry on first-call concurrent inserts) so multiple replicas can write the same `(client, channel_id)` stream safely without sticky routing.
  3. Note that with PostgreSQL, dynamic pricing state (`eip1559`, `latency_pid`, `amm`) remains local to each pod; use **Redis / Valkey** when you also want cluster-synchronized `VirtualAMMPool` spot pricing.

---

## 2. Enterprise Audit Sinks (`--audit-sink` / `AMORTIA_AUDIT_SINK`)

Beyond client-side local `audit.jsonl`, both `AuditLedger` and `amortia-proxy --audit-sink` support columnar **Apache Parquet** and immutable **WORM** cloud vaults:

| Sink | URI Format | Extra | Compliance & FinOps Capabilities |
| :--- | :--- | :--- | :--- |
| **Local JSONL** | `audit.jsonl` | *(core)* | Zero-dep append-only hash-chained JSONL. |
| **Local Parquet** | `audit.parquet` or `file:///var/log/audit/?format=parquet&batch_size=500` | `amortia[parquet]` | Snappy-compressed columnar Parquet queryable directly in DuckDB / BigQuery / ClickHouse, with lossless `voucher_json` + `receipt_json`. |
| **Amazon S3 / R2 / MinIO** | `s3://bucket/prefix/?format=parquet&worm=compliance&retention_days=2555` | `amortia[s3,parquet]` | Batched segments with **S3 Object Lock (`COMPLIANCE` / `GOVERNANCE`)**, `ChecksumSHA256`, and optional `endpoint_url` for Cloudflare R2 / MinIO. |
| **Google Cloud Storage** | `gs://bucket/prefix/?format=parquet&worm=locked&retention_days=2555` | `amortia[gcs,parquet]` | Batched segments with **GCS Object Retention Lock (`Locked` / `Unlocked`)** for EU AI Act / FINMA WORM archives. |

Install all enterprise storage & audit extras at once with:

```bash
pip install "amortia[enterprise]"
```

Verify any local file, rolling segment directory, S3 WORM prefix, or GCS WORM prefix offline with the exact same CLI:

```bash
amortia-audit verify audit.parquet
amortia-audit verify s3://compliance-vault/eu-ai-act/
amortia-audit verify gs://finma-audit-bucket/amortia/
```

---

## 3. Server-Sent Events (SSE) Streaming Metering & Multi-Provider LLM Gateway (`v0.8.0`)

Amortia streams incremental SSE chunks with zero full-response buffering latency across **MCP Streamable HTTP** (`text/event-stream`), **A2A streaming** (`message/stream`), **OpenAI-compatible APIs** (`/v1/chat/completions`, `/v1/responses`, `/v1/models` — OpenAI, DeepSeek, Kimi/Moonshot, OpenRouter, Groq, vLLM, Ollama, SGLang, LiteLLM), **native Anthropic Claude** (`/v1/messages`, `/v1/messages/count_tokens`), and **native Google Gemini** (`/v1beta/models/{model}:generateContent` & `:streamGenerateContent`):

- **One Gateway for All Frontier Models (`upstreams:` in `amortia.yaml`):** Route `claude-*`, `gemini-*`, `deepseek-*`, `kimi-*`/`moonshot-*`, and `gpt-*`/`o3*` through a single `amortia-proxy` instance with automatic base-URL normalization (no double `/v1` or `/v1beta` bugs), 2026 model rates with `0.25×` prompt-cache discounting & reasoning-token accounting (`thoughtsTokenCount` / `reasoning_tokens`), and **Virtual API Keys (`amk_...` or `sha256:<hex>`)** that bind callers to unspoofable `agent_id` / `team` / `cost_center` while injecting real upstream provider secrets (`ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `OPENAI_API_KEY`, `DEEPSEEK_API_KEY`, `MOONSHOT_API_KEY`).
- **Zero-Crypto Signed Audit Trail & GDPR/FADP `--audit-hash-only`:** Every `/v1/*`, `/v1/messages`, and `/v1beta/models/*` call emits an EIP-191 ECDSA-signed `MeteredReceipt` + SHA-256 hash chain to JSONL, Apache Parquet, S3 Object Lock (WORM), or GCS Bucket Lock — even with **zero crypto vouchers** — and `--audit-hash-only` (`audit_hash_only: true`) guarantees zero raw prompt/response PII is ever persisted.
- **Distributed Redis/Valkey Policy Budgets, `mode: shadow` & `/admin/*` Auth:** When `--storage redis://` or `valkey://` is enabled, `amortia.yaml` rolling 1h/24h USD, token, and RPM budgets synchronize atomically across all Kubernetes HPA replicas via Valkey/Redis Lua sliding windows. Use `mode: shadow` for zero-risk dry-run rollout (`X-Amortia-Would-Block: true`) and `--admin-token` (`AMORTIA_ADMIN_TOKEN`) to protect `/admin/*`.
- **Universal Gateway Hook (`/authz` & `/authz/report`):** Plugs directly into **Traefik `ForwardAuth`**, **NGINX `auth_request`**, and **Envoy HTTP `ext_authz`** without altering upstream routing.
- **Graceful Kubernetes `SIGTERM` Draining (`/readyz`):** On `SIGTERM` / lifespan shutdown, `amortia-proxy` immediately flips `GET /readyz` to `503 Service Unavailable`, releases all active Redis/Valkey AMM leases (`0 ms` wait instead of waiting for lease TTL), and flushes buffered Parquet / S3 WORM / GCS WORM audit segments before exit.

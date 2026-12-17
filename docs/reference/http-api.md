---
description: "HTTP and OpenAPI 3.1 endpoint reference for amortia-proxy including /healthz, /readyz, /authz, /admin/policy, /v1/* LLM routes, /mcp, and /a2a."
---

# HTTP & OpenAPI Endpoint Reference

Every route exposed by `amortia-proxy` (and `wrap_asgi_app()` / `wrap_fastmcp()`). Download the machine-readable OpenAPI 3.1 schema generated directly from FastAPI at **[`https://amortia.cloud/openapi.json`](https://amortia.cloud/openapi.json)** (or `GET /openapi.json` / `GET /docs` on any running `amortia-proxy`).

---

## 1. Multi-Provider LLM Gateway Endpoints

| Method & Path | Wire Format | Auth / Virtual Key Headers | Streaming & Metering |
|---|---|---|---|
| `POST /v1/messages` | Native **Anthropic Messages API** (Claude Code, Anthropic SDKs) | `x-api-key`, `Authorization: Bearer`, `X-Amortia-Api-Key` | JSON + SSE (`message_start` / `message_delta`), `cache_read_input_tokens` (`0.25×` discount), `cache_creation_input_tokens` |
| `POST /v1/messages/count_tokens` | Native **Anthropic Token Counting** | Same as `/v1/messages` | Passthrough with Virtual Key & upstream secret injection |
| `POST /v1beta/models/{model}:generateContent` | Native **Google Gemini API** (`google-genai` SDK) | `x-goog-api-key`, `?key=`, `X-Amortia-Api-Key` | Parses `usageMetadata.{promptTokenCount, candidatesTokenCount, cachedContentTokenCount, thoughtsTokenCount}` |
| `POST /v1beta/models/{model}:streamGenerateContent` | Native **Google Gemini Streaming** (`?alt=sse` or JSON stream) | Same as `:generateContent` | Zero-buffer streaming + signed SHA-256 stream receipt |
| `POST /v1/chat/completions` | **OpenAI-Compatible + Cloud IAM** (OpenAI, DeepSeek, Kimi/Moonshot, OpenRouter, Groq, vLLM, Azure OpenAI, AWS Bedrock Converse) | `Authorization: Bearer`, `X-Amortia-Api-Key` | Auto-injects `stream_options={"include_usage": true}` on SSE; automatic failover (`X-Amortia-Failover-From`), `cached_tokens` & `reasoning_tokens` |
| `POST /v1/embeddings` | **OpenAI Embeddings** (LangChain / LlamaIndex / CrewAI RAG) | `Authorization: Bearer`, `X-Amortia-Api-Key` | Exact input-token metering (`output_tokens = 0`) for `text-embedding-3-*`, `gemini-embedding-001`, `voyage-3*` + signed audit |
| `POST /v1/images/generations` | **OpenAI Image Generation** (`gpt-image-1`, `dall-e-3`) | `Authorization: Bearer`, `X-Amortia-Api-Key` | Policy, Virtual Keys, failover, per-image cost estimation & signed audit |
| `POST /v1/audio/speech` | **OpenAI Text-to-Speech** (`tts-1`, `tts-1-hd`) | `Authorization: Bearer`, `X-Amortia-Api-Key` | Streams binary audio with SHA-256 binary `output_hash` + signed audit |
| `POST /v1/audio/transcriptions` / `translations` | **OpenAI Whisper / Audio** (`whisper-1`, `gpt-4o-transcribe`) | `Authorization: Bearer`, `X-Amortia-Api-Key` | Raw `multipart/form-data` passthrough with zero extra parser dependencies |
| `POST /v1/responses` | **OpenAI Responses API** | `Authorization: Bearer`, `X-Amortia-Api-Key` | JSON + SSE passthrough with policy & signed audit |
| `GET /v1/models` | **OpenAI Model Listing** | `Authorization: Bearer`, `X-Amortia-Api-Key` | Normalized upstream forwarding (`join_upstream_url`) |

### Attribution, Failover & Trace Headers

Send optional FinOps & distributed tracing headers on any `/v1/*`, `/v1/messages`, `/v1beta/models/*`, `/mcp`, or `/a2a` request:

- **Request headers:** `X-Amortia-Session-Id` (falls back to `Mcp-Session-Id`), `X-Amortia-User-Id`, `X-Amortia-Trace-Id`, and W3C `traceparent` (propagated upstream and parsed into `trace_id`).
- **Response headers:** `X-Amortia-Agent-Id`, `X-Amortia-Upstream`, `X-Amortia-Failover-From` (when circuit-breaker or 429/5xx failover triggered), `X-Amortia-Session-Id`, `X-Amortia-User-Id`, `X-Amortia-Trace-Id`, `X-Amortia-Cost-Usd`, `X-Amortia-Output-Hash`, and `X-PAYMENT-RESPONSE`.

---

## 2. MCP & A2A Protocol Endpoints

| Method & Path | Purpose | Payment / Policy Behavior |
|---|---|---|
| `POST /mcp` | JSON-RPC 2.0 MCP Streamable HTTP (`2025-03-26`) | `tools/list`, `initialize`, `notifications/initialized` (`202 Accepted`), and `ping` pass through free with bidirectional `Mcp-Session-Id` & `MCP-Protocol-Version` headers; `tools/call` enforces `x402` vouchers + `amortia.yaml` tool policies + signed `X-PAYMENT-RESPONSE` receipts. |
| `GET /mcp` | MCP Streamable HTTP Server-Initiated SSE | Relays stateful server-to-client SSE events (`Mcp-Session-Id`, `Last-Event-ID`, `MCP-Protocol-Version`) with zero buffering. |
| `DELETE /mcp` | MCP Streamable HTTP Session Teardown | Forwards `DELETE /mcp` + `Mcp-Session-Id` cleanly to terminate stateful MCP sessions upstream. |
| `POST /a2a` | JSON-RPC 2.0 A2A Specialist Proxy | `tasks/send`, `tasks/sendSubscribe`, and `message/stream` enforce `x402` pricing, SSE receipt trailers (`event: econ-receipt`), and `AuditLedger` persistence. |
| `GET /.well-known/did.json` | W3C DID Core v1.0 Document | Publishes `did:erc8004:<chainId>:<registry>:<agentId>` bound to provider's EVM public key. |
| `GET /.well-known/agent.json` | A2A Agent Card Proxy | Proxies upstream Agent Card and non-invasively injects live `x-econ` pricing, DID, and SLA metadata. |

---

## 3. Universal Gateway Hook (`/authz`)

| Method & Path | Consumers | Request Headers | Response |
|---|---|---|---|
| `GET / POST / HEAD /authz` (and `/authz/{rest:path}`) | Traefik `ForwardAuth`, NGINX `auth_request`, Envoy HTTP `ext_authz` | `Authorization` / `X-Amortia-Api-Key`, `X-Agent-Id`, `X-Amortia-Tool`, `X-Amortia-Model`, `X-Amortia-Est-Usd`, `X-Amortia-Est-Tokens` | `200 OK` (`X-Amortia-Decision: ALLOW` or `SHADOW_*`) or `401`/`402`/`403`/`429`/`503` |
| `POST /authz/report` | External gateway post-call webhook | JSON: `{"agent_id": "...", "actual_usd": 0.04, "actual_tokens": 1200}` | `200 OK` recording actual spend into local or Valkey/Redis sliding windows |

---

## 4. Admin, Health & Observability Endpoints

| Method & Path | Auth Required? | Purpose |
|---|---|---|
| `GET /healthz` | Public | Liveness probe returning status (`ok` / `draining`), pricing/metering modes, DID, storage backend, policy mode, and `audit_hash_only` state. |
| `GET /readyz` | Public | Kubernetes readiness probe — returns `200 {"ready": true}` normally and immediately flips to `503 {"ready": false, "draining": true}` on `SIGTERM`. |
| `GET /econ/status` | Public | Live pricing quote (`unit_price_wei`), storage backend, shared AMM status, active channels, and metered/settled totals. |
| `GET /metrics` | Internal scrape | Prometheus / OpenMetrics exposition format (`amortia_proxy_*` counters, histograms, shadow blocks, AMM in-flight leases). |
| `GET /admin/policy` | **`AMORTIA_ADMIN_TOKEN`** (when set) | Inspect active `amortia.yaml` config, per-agent rolling 1h/24h spend, token/RPM counters, and upstream routing table (never leaks raw API keys). |
| `POST /admin/policy/reload` | **`AMORTIA_ADMIN_TOKEN`** (when set) | Force immediate hot-reload of `amortia.yaml` from disk. |
| `POST /admin/settle` | **`AMORTIA_ADMIN_TOKEN`** (when set) | Trigger on-chain Base L2 `settleBatch()` / `settleBatchToken()` for all channels with unsettled cumulative balance. |

### Quick Endpoint Smoke Test & Expected Output

```bash
curl -s http://127.0.0.1:8080/healthz | python3 -m json.tool
```

```json
{
  "status": "ok",
  "draining": false,
  "pricing_mode": "eip1559",
  "metering_mode": "cost_plus",
  "provider": "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266",
  "agent_did": "did:erc8004:31337:0x0000000000000000000000000000000000008004:1",
  "storage_backend": "redis",
  "distributed_storage": true,
  "audit_hash_only": true,
  "policy_enabled": true,
  "policy_mode": "enforce",
  "policy_distributed": true,
  "admin_auth_enabled": true
}
```

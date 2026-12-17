---
description: "Reference for Amortia HTTP headers, 402/403/429 policy block codes, shadow-mode diagnostic headers, and troubleshooting steps."
math: true
---

# HTTP Headers, Error Codes & Troubleshooting

Use this reference to debug policy blocks, `x402` payment rejections, virtual-key auth errors, and multi-replica channel conflicts in production.

---

## Response Headers Emitted by `amortia-proxy`

| Header | Emitted On | Meaning |
|---|---|---|
| `X-Amortia-Agent-Id` | All `/v1/*`, `/v1/messages`, `/v1beta/models/*`, `/authz` | Resolved caller identity (bound to Virtual API Key when present). |
| `X-Amortia-Upstream` | Multi-provider LLM calls | Matched upstream route name from `amortia.yaml` (`anthropic`, `gemini`, `deepseek`, `moonshot`, `openai`). |
| `X-Amortia-Model` | LLM calls | Resolved model identifier. |
| `X-Amortia-Input-Tokens` / `X-Amortia-Output-Tokens` | LLM calls | Exact provider-reported input & output tokens (Gemini includes `thoughtsTokenCount` in output). |
| `X-Amortia-Cached-Tokens` / `X-Amortia-Reasoning-Tokens` | LLM calls | Prompt-cache hit tokens (`0.25×` discount) and reasoning/thought tokens. |
| `X-Amortia-Cost-Usd` | LLM calls | Computed call cost in USD (6 decimal places). |
| `X-Amortia-Output-Hash` | All metered calls | Canonical `0x`-prefixed `SHA-256` digest of response JSON or raw SSE byte stream. |
| `X-PAYMENT-RESPONSE` | Paid & audited calls | Base64URL-encoded EIP-191 ECDSA-signed `MeteredReceipt`. |
| `X-Amortia-Decision` | `/authz` & policy blocks | Exact policy decision code (e.g. `ALLOW`, `BLOCK_HOURLY_BUDGET`, `SHADOW_BLOCK_MODEL_DENIED`). |
| `X-Amortia-Would-Block` | `mode: shadow` | `"true"` when a request violated a policy rule under dry-run `shadow` mode. |
| `X-Amortia-Shadow-Decision` / `X-Amortia-Shadow-Reason` | `mode: shadow` | The exact blocking code and reason that *would* fire in `enforce` mode. |

---

## HTTP Error Codes & Fixes

| HTTP | Error / `X-Amortia-Decision` | Root Cause | How to Fix |
|---|---|---|---|
| `401` | `admin_unauthorized` | Request to `GET /admin/policy`, `POST /admin/policy/reload`, or `POST /admin/settle` missing or invalid admin token. | Pass `Authorization: Bearer $AMORTIA_ADMIN_TOKEN` or `X-Amortia-Admin-Token: $AMORTIA_ADMIN_TOKEN`. |
| `401` | `BLOCK_INVALID_API_KEY` | `require_api_key: true` is active in `amortia.yaml` and caller's key didn't match any `api_keys:` entry. | Verify key spelling, env var expansion (`${MY_KEY}`), or `sha256:` hex digest (`echo -n "amk_..." \| shasum -a 256`). |
| `402` | `BLOCK_HOURLY_BUDGET` / `BLOCK_DAILY_BUDGET` | Agent reached `max_spend_usd_per_hour` or `max_spend_usd_per_day`. | Wait for the rolling window to decay or raise the cap in `amortia.yaml` (auto hot-reloads with zero restart). |
| `402` | `missing X-PAYMENT header` | Calling `/mcp`, `/a2a`, or `/v1/*` without `X-PAYMENT` while policy-only mode is disabled. | Either pass `--policy-file amortia.yaml` (enables zero-crypto LLM firewall automatically) or send a signed `x402` voucher via `EconomicMCPClient`. |
| `402` | `stale voucher nonce` / `channel conflict (stale_nonce)` | Concurrent client calls reused the same `channelId` + `nonce`, or replayed an older voucher across pods. | Ensure each client coroutine uses a monotonic nonce (serialized per channel) or distinct `channelId` per concurrent worker. |
| `402` | `max_call_cost below current dynamic unit price` | Dynamic congestion price (`eip1559`, `amm`, or `latency_pid`) rose above the voucher's signed `maxCallCost`. | Refresh the quote from the `402` body (`unit_price_wei`), or increase `max_units_per_call` on `EconomicMCPClient`. |
| `403` | `BLOCK_GLOBAL_KILL_SWITCH` / `BLOCK_KILL_SWITCH` | Emergency kill-switch is `true` in `amortia.yaml`. | Set `global_kill_switch: false` or agent `kill_switch: false` in `amortia.yaml` (hot-reloads automatically). |
| `403` | `BLOCK_MODEL_DENIED` / `BLOCK_KEY_MODEL_DENIED` | Requested model is not matched by `allowed_models:` globs. | Add the model or wildcard (e.g. `"claude-*"`, `"kimi-*"`) to `allowed_models` in `amortia.yaml`. |
| `403` | `BLOCK_TOOL_DENIED` / `BLOCK_TOOL_NOT_ALLOWED` | MCP tool name matched `denied_tools` or is absent from `allowed_tools`. | Update tool lists under `agents.<id>` in `amortia.yaml`. |
| `403` | `BLOCK_UNREGISTERED_AGENT` | `default_action: deny` is set and caller's `agent_id` has no entry in `agents:` (and no `default:` agent). | Add the agent to `agents:` or bind the caller to a registered `agent_id` via `api_keys:`. |
| `429` | `BLOCK_RATE_LIMIT` / `BLOCK_TOKEN_BUDGET` | Agent hit `max_calls_per_minute` (`Retry-After: 60`) or `max_tokens_per_hour`. | Back off per `Retry-After` or raise limits in `amortia.yaml`. |
| `503` | `{"ready": false, "draining": true}` | Pod received `SIGTERM` and is draining active Valkey AMM leases & flushing Parquet/WORM audit buffers. | Expected during Kubernetes rolling updates; Ingress/Service immediately stops routing traffic to this pod. |

---

## Common Troubleshooting Tips

- **`amortia-audit verify` shows fewer records than calls made while proxy is still running:** Parquet audit sinks buffer batches in memory for columnar compression and flush on batch threshold, explicit `audit_ledger.flush()`, or graceful `SIGTERM` (`Ctrl+C`). Use `.jsonl` for line-by-line unbuffered local streaming, or configure `?batch_size=1` on Parquet URIs if you want per-call segment flushes.
- **`404 Not Found` from upstream OpenAI-compatible provider (OpenRouter, Moonshot, Gemini OpenAI-compat):** Upgrade to `amortia>=0.8.0` — `join_upstream_url()` automatically prevents double `/v1/v1` and `/v1beta/v1beta` paths.
- **`ModuleNotFoundError: No module named 'redis'` / `'pyarrow'` / `'psycopg'`:** Install optional extras: `pip install "amortia[enterprise]"` (or granularly `amortia[redis]`, `amortia[postgres]`, `amortia[parquet]`, `amortia[s3]`, `amortia[gcs]`).

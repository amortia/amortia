# `amortia.yaml` Configuration Schema Reference

Pass a declarative YAML or JSON policy file via `--policy-file ./amortia.yaml` (or `AMORTIA_POLICY_FILE`). Changes on disk are **automatically hot-reloaded** via file `mtime` inspection on the next request — or force-reloaded via `POST /admin/policy/reload`.

---

## Top-Level Fields

| Field | Type | Default | Description |
|---|---|---|---|
| `mode` | `"enforce"` \| `"shadow"` | `"enforce"` | `"enforce"` blocks violating requests (`402`/`403`/`429`). `"shadow"` allows traffic through and stamps `X-Amortia-Would-Block: true`, `X-Amortia-Shadow-Decision`, and Prometheus shadow metrics. |
| `default_action` | `"allow"` \| `"deny"` | `"allow"` | Behavior when an `agent_id` has no entry in `agents:` (and no `default:` agent entry). |
| `global_kill_switch` | `bool` | `false` | Emergency circuit breaker blocking **all** agents immediately (`403 BLOCK_GLOBAL_KILL_SWITCH`). |
| `require_api_key` | `bool` | `false` | When `true`, callers without a valid Virtual API Key in `api_keys:` (and without an `x402` `X-PAYMENT` voucher) are rejected with `401 BLOCK_INVALID_API_KEY`. |
| `audit_hash_only` | `bool` | `false` | GDPR/FADP redaction mode: emit SHA-256 `task_hash`/`output_hash`, EIP-191 signature, and FinOps token/cost metadata with zero raw prompt/response payloads. |
| `admin_token` | `string` \| `null` | `null` | Optional bearer token (supports `${ENV_VAR}`) protecting `GET /admin/policy`, `POST /admin/policy/reload`, and `POST /admin/settle`. |
| `admin_token_env` | `string` \| `null` | `null` | Environment variable name holding the `/admin/*` bearer token (recommended over plaintext `admin_token`). |
| `api_keys` | `map` \| `list` | `{}` | Virtual API Key bindings mapping `amk_...`, `${ENV_VAR}`, or `sha256:<hex>` keys to unspoofable `agent_id`, `team`, `cost_center`, `priority_lane`, and optional per-key `allowed_models`. |
| `upstreams` | `map` | `{}` | Named upstream LLM providers (`openai`, `anthropic`, `gemini`) with model glob patterns (`claude-*`, `gemini-*`, `deepseek-*`, `kimi-*`) and server-side API key injection. |
| `agents` | `map` | `{}` | Per-agent spend caps, token limits, RPM limits, kill-switches, and tool/model allowlists. Include an agent named `default` to apply a baseline policy to any unlisted agent. |

---

## `api_keys` Entry Schema

```yaml
api_keys:
  amk_live_platform_01:
    agent_id: claude-code-eng     # Required: overrides any spoofed X-Agent-Id header
    team: platform                # Optional: recorded in Parquet/JSONL audit metadata
    cost_center: cc-420           # Optional: recorded in Parquet/JSONL audit metadata
    priority_lane: urgent         # Optional: default priority lane for this key
    allowed_models: ["claude-*"]  # Optional: extra key-scoped model restriction (supports globs)

  # GitOps-safe SHA-256 hashed virtual key (constant-time hmac.compare_digest):
  "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855":
    agent_id: ci-runner
```

Callers can present a Virtual API Key via `Authorization: Bearer <key>`, `x-api-key: <key>`, `x-goog-api-key: <key>`, `X-Amortia-Api-Key: <key>`, or `?key=<key>`. Amortia strips the virtual key before forwarding upstream.

---

## `upstreams` Entry Schema

| Field | Type | Default | Description |
|---|---|---|---|
| `provider` | `"openai"` \| `"anthropic"` \| `"gemini"` | `"openai"` | Wire protocol & auth header convention (`Authorization: Bearer`, `x-api-key`, or `x-goog-api-key`). |
| `base_url` | `string` | *(required)* | Upstream base URL. Normalized automatically via `join_upstream_url()` so trailing `/v1`, `/api/v1`, `/v1beta/openai`, or `/v1beta` never duplicate. |
| `api_key_env` | `string` \| `null` | `null` | Env var holding the real upstream provider API key (injected server-side). |
| `api_key` | `string` \| `null` | `null` | Direct key or `${ENV_VAR}` reference (prefer `api_key_env`). |
| `models` | `list[string]` | `[]` | Model name glob patterns (e.g., `["kimi-*", "moonshot-*"]`). Longest literal prefix wins on overlap. |
| `default` | `bool` | `false` | Fallback upstream when no model glob matches. |
| `extra_headers` | `map[str, str]` | `{}` | Additional static headers forwarded to this upstream (e.g., OpenRouter `HTTP-Referer`). |

---

## `agents.<agent_id>` Entry Schema

| Field | Type | Default | HTTP Status on Breach |
|---|---|---|---|
| `kill_switch` | `bool` | `false` | `403 BLOCK_KILL_SWITCH` |
| `max_spend_usd_per_hour` | `float` \| `null` | `null` | `402 BLOCK_HOURLY_BUDGET` |
| `max_spend_usd_per_day` | `float` \| `null` | `null` | `402 BLOCK_DAILY_BUDGET` |
| `max_tokens_per_hour` | `int` \| `null` | `null` | `429 BLOCK_TOKEN_BUDGET` |
| `max_calls_per_minute` | `int` \| `null` | `null` | `429 BLOCK_RATE_LIMIT` (+ `Retry-After: 60`) |
| `max_call_cost_usd` | `float` \| `null` | `null` | `403 BLOCK_MAX_CALL_COST` |
| `allowed_models` | `list[string]` | `[]` | `403 BLOCK_MODEL_DENIED` (supports `*` globs) |
| `allowed_tools` | `list[string]` | `[]` | `403 BLOCK_TOOL_NOT_ALLOWED` (supports `*` globs) |
| `denied_tools` | `list[string]` | `[]` | `403 BLOCK_TOOL_DENIED` (takes precedence over `allowed_tools`) |
| `priority_lane` | `string` \| `null` | `null` | Assigns default priority lane (`economy` / `standard` / `urgent`) |

!!! info "Multi-Replica Counter Synchronization"
    When `amortia-proxy` runs with `--storage-url valkey://...` or `redis://...`, all `max_spend_usd_per_hour`, `max_spend_usd_per_day`, `max_tokens_per_hour`, and `max_calls_per_minute` counters automatically synchronize across replicas via atomic Redis/Valkey Lua sliding windows.

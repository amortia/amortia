---
description: "Complete amortia.yaml (apiVersion: amortia/v1) schema reference for per-agent budgets, kill-switches, virtual API keys, webhooks, upstreams, and failover."
---

# `amortia.yaml` Configuration Schema Reference

Pass a declarative YAML or JSON policy file via `--policy-file ./amortia.yaml` (or `AMORTIA_POLICY_FILE`). Changes on disk are **automatically hot-reloaded** via file `mtime` inspection on the next request — or force-reloaded via `POST /admin/policy/reload`.

---

## Top-Level Fields

| Field | Type | Default | Description |
|---|---|---|---|
| `apiVersion` | `"amortia/v1"` | `"amortia/v1"` | Declarative SemVer configuration schema version (`amortia/v1`). |
| `mode` | `"enforce"` \| `"shadow"` | `"enforce"` | `"enforce"` blocks violating requests (`402`/`403`/`429`). `"shadow"` allows traffic through and stamps `X-Amortia-Would-Block: true`, `X-Amortia-Shadow-Decision`, and Prometheus shadow metrics. |
| `default_action` | `"allow"` \| `"deny"` | `"allow"` | Behavior when an `agent_id` has no entry in `agents:` (and no `default:` agent entry). |
| `global_kill_switch` | `bool` | `false` | Emergency circuit breaker blocking **all** agents immediately (`403 BLOCK_GLOBAL_KILL_SWITCH`). |
| `require_api_key` | `bool` | `false` | When `true`, callers without a valid Virtual API Key in `api_keys:` (and without an `x402` `X-PAYMENT` voucher) are rejected with `401 BLOCK_INVALID_API_KEY`. |
| `audit_hash_only` | `bool` | `false` | GDPR/FADP redaction mode: emit SHA-256 `task_hash`/`output_hash`, EIP-191 signature, and FinOps token/cost metadata with zero raw prompt/response payloads. |
| `admin_token` | `string` \| `null` | `null` | Optional bearer token (supports `${ENV_VAR}`) protecting `GET /admin/policy`, `POST /admin/policy/reload`, and `POST /admin/settle`. |
| `admin_token_env` | `string` \| `null` | `null` | Environment variable name holding the `/admin/*` bearer token (recommended over plaintext `admin_token`). |
| `api_keys` | `map` \| `list` | `{}` | Virtual API Key bindings mapping `amk_...`, `${ENV_VAR}`, or `sha256:<hex>` keys to unspoofable `agent_id`, `team`, `cost_center`, `priority_lane`, and optional per-key `allowed_models`. |
| `upstreams` | `map` | `{}` | Named upstream LLM providers (`openai`, `anthropic`, `gemini`, `azure_openai`, `vertex_ai`, `bedrock`) with model glob patterns, automatic `fallbacks:` + circuit breakers, and server-side API key / Cloud IAM auth. |
| `webhooks` | `list` | `[]` | Async alert destinations (Slack, PagerDuty Events v2, or HMAC-SHA256 generic HTTP) triggered on `50%` / `80%` / `100%` budget thresholds, `kill_switch`, or `shadow_would_block`. |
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
| `provider` | `"openai"` \| `"anthropic"` \| `"gemini"` \| `"azure_openai"` \| `"vertex_ai"` \| `"bedrock"` | `"openai"` | Wire protocol & auth convention (`Bearer`, `x-api-key`, `x-goog-api-key`, Azure `api-key`, GCP OAuth2 Bearer, or stdlib AWS SigV4 Converse). |
| `base_url` | `string` | `""` | Upstream base URL (auto-computed for `vertex_ai` / `bedrock` when `region` is set; normalized via `join_upstream_url()`). |
| `api_key_env` | `string` \| `null` | `null` | Env var holding the real upstream provider API key (injected server-side). |
| `api_key` | `string` \| `null` | `null` | Direct key or `${ENV_VAR}` reference (prefer `api_key_env`). |
| `models` | `list[string]` | `[]` | Model name glob patterns (e.g., `["kimi-*", "moonshot-*"]`). Longest literal prefix wins on overlap. |
| `default` | `bool` | `false` | Fallback upstream when no model glob matches. |
| `extra_headers` | `map[str, str]` | `{}` | Additional static headers forwarded to this upstream (e.g., OpenRouter `HTTP-Referer`). |
| `fallback` / `fallbacks` | `string` \| `list[string]` | `[]` | Ordered failover upstream name(s) tried automatically on `429`/`5xx`/transport errors or open circuit breaker. |
| `model_map` | `map[str, str]` | `{}` | Rewrite incoming model IDs to provider-specific IDs (e.g., `{"claude-sonnet-4": "anthropic.claude-sonnet-4-20250514-v1:0"}` or Azure deployment names). |
| `failover_statuses` | `list[int]` | `[429, 500, 502, 503, 504, 529]` | Upstream HTTP status codes that trigger automatic failover to the next route. |
| `circuit_breaker_threshold` | `int` | `3` | Consecutive failures before tripping the per-upstream circuit breaker. |
| `circuit_breaker_cooldown_s` | `float` | `30.0` | Seconds to bypass a tripped upstream before allowing a half-open probe. |
| `region` / `location` | `string` \| `null` | `europe-west6` / `eu-central-2` | Cloud region for `vertex_ai` (`location` or `region`, e.g. `europe-west6`) or `bedrock` (`aws_region` or `region`, e.g. `eu-central-2`). |
| `project_id` | `string` \| `null` | `null` | GCP project ID for `vertex_ai` (supports `${ENV_VAR}`). |
| `deployment` / `deployment_map` / `api_version` | `string` \| `map` | `2024-10-21` | Azure OpenAI default `deployment` (shorthand for `deployment_map: {"*": ...}`), per-model `deployment_map`, and `api_version`. |
| `aws_access_key_env` / `aws_secret_key_env` / `aws_session_token_env` | `string` \| `null` | `AWS_*` | Env var names for AWS Bedrock SigV4 credentials (accepts both `aws_access_key_env` and `aws_access_key_id_env`; defaults to `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN`). |

---

## `webhooks` Entry Schema

```yaml
webhooks:
  - url: "${SLACK_FINOPS_WEBHOOK}"
    format: auto                       # auto | slack | pagerduty | generic
    events: ["budget_warning", "budget_exceeded", "kill_switch", "shadow_would_block"]
    thresholds: [0.5, 0.8, 1.0]        # Fire at 50%, 80%, 100% of hourly/daily USD or token caps
    cooldown_seconds: 300              # Deduplicate repeated alerts per (agent, event, threshold)
    secret_env: AMORTIA_WEBHOOK_SECRET # Optional HMAC-SHA256 X-Amortia-Signature header
```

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

!!! info "Multi-Replica Counter Synchronization (Valkey/Redis & PostgreSQL)"
    When `amortia-proxy` runs with `--storage-url valkey://...` (or `redis://...`), all `max_spend_usd_per_hour`, `max_spend_usd_per_day`, `max_tokens_per_hour`, and `max_calls_per_minute` counters synchronize via atomic Lua sliding windows. When run with `--storage-url postgresql://...`, `LocalPolicyEngine.attach_postgres()` automatically synchronizes the exact same windows via PostgreSQL (`amortia_policy_usage` table) with zero extra Redis infrastructure.

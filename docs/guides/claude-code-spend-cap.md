---
description: "Cap Claude Code spending at $20/day and $5/hour in 60 seconds with one environment variable, prompt-cache accounting, kill-switch, and zero-PII Parquet receipts."
---

# Cap Claude Code Spend at \$20/Day (60-Second Setup)

Autonomous coding agents like **Claude Code** can burn through \$50+ in a single runaway refactor or retry loop. Amortia puts a **hard local or team-wide USD budget cap**, **prompt-cache-aware token accounting**, **instant kill-switch**, and **zero-PII cryptographic Parquet audit trail** in front of Claude Code using **one environment variable**.

---

## Step 1: Install & Create `amortia.yaml`

```bash
pip install "amortia[parquet]"
```

```yaml title="amortia.yaml"
mode: enforce           # Or start with 'shadow' to observe spend without blocking
default_action: deny
require_api_key: true
audit_hash_only: true   # Never persists your source code / prompts in Parquet

api_keys:
  amk_dev_laptop_01:
    agent_id: claude-code-dev
    team: engineering

upstreams:
  anthropic:
    provider: anthropic
    base_url: https://api.anthropic.com
    api_key_env: ANTHROPIC_API_KEY
    models: ["claude-*"]

agents:
  claude-code-dev:
    max_spend_usd_per_hour: 5.0
    max_spend_usd_per_day: 20.0
    max_calls_per_minute: 30
    allowed_models: ["claude-sonnet-4*", "claude-haiku-4*"]  # Block $75/1M Opus by default
```

---

## Step 2: Start `amortia-proxy`

Keep your real `ANTHROPIC_API_KEY` only inside the proxy process — Claude Code never sees it:

```bash
export ANTHROPIC_API_KEY="sk-ant-api03-..."
export AMORTIA_ADMIN_TOKEN="adm_local_secret"

amortia-proxy \
  --target https://api.anthropic.com \
  --metering cost_plus \
  --policy-file ./amortia.yaml \
  --audit-sink ./claude_code_audit.parquet \
  --audit-hash-only \
  --port 8080
```

Expected startup log:
```text
[amortia-proxy] Wrapping https://api.anthropic.com on http://127.0.0.1:8080 | ...
INFO:     Uvicorn running on http://127.0.0.1:8080 (Press CTRL+C to quit)
```

---

## Step 3: Point Claude Code at Amortia (1 Env Var)

In your project terminal:

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8080
export ANTHROPIC_API_KEY=amk_dev_laptop_01
claude
```

Every streaming `POST /v1/messages` turn from Claude Code now:
1. Accounts exact uncached input tokens, `0.25×`-discounted `cache_read_input_tokens`, `cache_creation_input_tokens`, and output tokens.
2. Enforces your **\$5/hr** and **\$20/day** hard caps (returning `402 BLOCK_HOURLY_BUDGET` or `402 BLOCK_DAILY_BUDGET` if exceeded).
3. Blocks accidental switches to expensive models (e.g. `claude-opus-4*` → `403 BLOCK_MODEL_DENIED`).
4. Appends an EIP-191 signed, SHA-256 hash-chained record to `./claude_code_audit.parquet` with **zero prompt/code PII**.

---

## Step 4: Inspect Live Spend & Verify Audit Ledger

Check rolling spend at any moment without stopping Claude Code:

```bash
curl -s -H "Authorization: Bearer adm_local_secret" \
  http://127.0.0.1:8080/admin/policy | python3 -m json.tool
```

```json
{
  "enabled": true,
  "mode": "enforce",
  "audit_hash_only": true,
  "agents": {
    "claude-code-dev": {
      "kill_switch": false,
      "max_spend_usd_per_hour": 5.0,
      "max_spend_usd_per_day": 20.0,
      "spent_hour_usd": 0.4182,
      "spent_day_usd": 1.9425,
      "tokens_hour": 148200,
      "calls_minute": 4
    }
  }
}
```

Emergency kill-switch? Flip `kill_switch: true` in `amortia.yaml` — takes effect on the very next request with **zero restart**.

After exiting `amortia-proxy` (`Ctrl+C`), verify your cryptographic audit trail offline and query spend by model in DuckDB:

```bash
amortia-audit verify ./claude_code_audit.parquet
```

```text
[amortia-audit] PASS | records=42 | vouchers=0 | receipts=42 | identities=42 | total_metered_wei=1942500
```

```bash
duckdb -c "SELECT protocol, count(*) AS calls, round(sum(actual_cost_float)/1e6, 4) AS usd FROM 'claude_code_audit.parquet' GROUP BY 1;"
```

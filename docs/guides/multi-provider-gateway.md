---
description: "Route Claude, Gemini, OpenAI, DeepSeek, Kimi, Azure OpenAI, GCP Vertex AI, AWS Bedrock, and vLLM through one Amortia spend-firewall gateway with failover."
---

# Multi-Provider LLM Gateway (Claude, Gemini, OpenAI, DeepSeek & Kimi)

Run **one** `amortia-proxy` instance in front of **Anthropic Claude (including Claude Code)**, **Google Gemini**, **OpenAI**, **DeepSeek**, **Kimi / Moonshot**, **OpenRouter**, and **local vLLM / Ollama** — with Virtual API Keys (`amk_...`), upstream secret injection, cached/reasoning token cost accounting, and cryptographic audit receipts.

!!! tip "Zero-Crypto Ready"
    Everything on this page runs with **zero blockchain, zero wallets, and zero gas**. Enable `x402` EIP-712 + Base L2 USDC batch settlement later only if you need cross-organization micro-billing.

---

## Supported Native & Compatible Wire Protocols

| Provider | Endpoint Path | Auth Header Injected | Special Usage Accounting |
|---|---|---|---|
| **Anthropic Claude** (`claude-sonnet-4`, `claude-opus-4`, **Claude Code**) | `POST /v1/messages`, `POST /v1/messages/count_tokens` | `x-api-key` + `anthropic-version` | `cache_read_input_tokens` (`0.25×` discount) + `cache_creation_input_tokens` + SSE `message_start`/`message_delta` |
| **Google Gemini** (`gemini-2.5-pro`, `gemini-3-*`, `google-genai` SDK) | `POST /v1beta/models/{model}:generateContent` & `:streamGenerateContent` | `x-goog-api-key` (strips caller `?key=`) | `usageMetadata.thoughtsTokenCount` (billed as output) + `cachedContentTokenCount` |
| **OpenAI / vLLM / Ollama / SGLang / LiteLLM** | `POST /v1/chat/completions`, `POST /v1/responses`, `GET /v1/models` | `Authorization: Bearer ...` | Auto-injects `stream_options={"include_usage": true}` on SSE + `prompt_tokens_details.cached_tokens` |
| **DeepSeek** (`deepseek-chat`, `deepseek-reasoner`) | `POST /v1/chat/completions` | `Authorization: Bearer ...` | `prompt_cache_hit_tokens` + `completion_tokens_details.reasoning_tokens` |
| **Kimi / Moonshot AI** (`kimi-k2`, `kimi-k3`, `moonshot-v1`) | `POST /v1/chat/completions` | `Authorization: Bearer ...` | Smart base-URL normalization (no double `/v1` on `https://api.moonshot.ai/v1`) |

---

## 1. Create a Unified `amortia.yaml`

Developers and agents receive scoped **Virtual API Keys (`amk_...`)** — they never touch raw `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` secrets. Amortia validates the virtual key in constant time, binds an unspoofable `agent_id` / `team` / `cost_center`, strips the virtual key, and injects the real provider key upstream.

```yaml title="amortia.yaml"
mode: enforce           # use 'shadow' for safe dry-run observation first
default_action: deny
require_api_key: true
audit_hash_only: true   # GDPR/FADP: store SHA-256 hashes + signed receipts, zero prompt PII
admin_token_env: AMORTIA_ADMIN_TOKEN

api_keys:
  amk_live_eng_01:
    agent_id: claude-code-eng
    team: platform
    cost_center: cc-420
  # Optional GitOps-safe SHA-256 hashed key (never commit raw keys):
  # "sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08":
  #   agent_id: ci-reviewer

upstreams:
  anthropic:
    provider: anthropic
    base_url: https://api.anthropic.com
    api_key_env: ANTHROPIC_API_KEY
    models: ["claude-*"]
  gemini:
    provider: gemini
    base_url: https://generativelanguage.googleapis.com
    api_key_env: GEMINI_API_KEY
    models: ["gemini-*"]
  deepseek:
    provider: openai
    base_url: https://api.deepseek.com/v1
    api_key_env: DEEPSEEK_API_KEY
    models: ["deepseek-*"]
  moonshot:
    provider: openai
    base_url: https://api.moonshot.ai/v1
    api_key_env: MOONSHOT_API_KEY
    models: ["kimi-*", "moonshot-*"]
  openai:
    provider: openai
    base_url: https://api.openai.com/v1
    api_key_env: OPENAI_API_KEY
    models: ["gpt-*", "o1*", "o3*", "o4*"]
    default: true

agents:
  claude-code-eng:
    max_spend_usd_per_hour: 5.0
    max_spend_usd_per_day: 25.0
    max_calls_per_minute: 60
    allowed_models: ["claude-*", "gemini-*", "deepseek-*", "kimi-*", "gpt-4.1*"]
```

---

## 2. Launch the Gateway

```bash
pip install "amortia[enterprise]"

export AMORTIA_ADMIN_TOKEN="adm_change_me"
export ANTHROPIC_API_KEY="sk-ant-..."
export GEMINI_API_KEY="AIza..."
export DEEPSEEK_API_KEY="sk-..."
export MOONSHOT_API_KEY="sk-..."
export OPENAI_API_KEY="sk-..."

amortia-proxy \
  --target https://api.openai.com/v1 \
  --metering cost_plus \
  --policy-file ./amortia.yaml \
  --audit-sink ./audit.parquet \
  --audit-hash-only \
  --port 8080
```

---

## 3. Connect Your Tools & SDKs (1 Env Var / 1 Line)

=== "Claude Code"
    ```bash
    export ANTHROPIC_BASE_URL=http://127.0.0.1:8080
    export ANTHROPIC_API_KEY=amk_live_eng_01
    claude
    ```

=== "Anthropic Python SDK"
    ```python
    from anthropic import Anthropic

    client = Anthropic(
        base_url="http://127.0.0.1:8080",
        api_key="amk_live_eng_01",
    )
    msg = client.messages.create(
        model="claude-sonnet-4-5",
        max_tokens=256,
        messages=[{"role": "user", "content": "Summarize our SLOs."}],
    )
    ```

=== "Google GenAI SDK (Gemini)"
    ```python
    from google import genai

    client = genai.Client(
        api_key="amk_live_eng_01",
        http_options={"base_url": "http://127.0.0.1:8080"},
    )
    resp = client.models.generate_content(
        model="gemini-2.5-pro",
        contents="Explain PagedAttention in 3 bullets.",
    )
    ```

=== "OpenAI / DeepSeek / Kimi K3"
    ```python
    from openai import OpenAI

    client = OpenAI(
        base_url="http://127.0.0.1:8080/v1",
        api_key="amk_live_eng_01",
    )
    # Automatically routes to Moonshot, DeepSeek, or OpenAI by model prefix:
    r1 = client.chat.completions.create(model="kimi-k3", messages=[{"role": "user", "content": "Hi"}])
    r2 = client.chat.completions.create(model="deepseek-reasoner", messages=[{"role": "user", "content": "Solve"}])
    ```

---

## 4. Expected Response Headers & Offline Audit Output

Every response returns transparent FinOps & cryptographic binding headers (with unmodified JSON/SSE bodies):

```http
HTTP/1.1 200 OK
x-amortia-agent-id: claude-code-eng
x-amortia-model: claude-sonnet-4-5
x-amortia-input-tokens: 1000
x-amortia-output-tokens: 100
x-amortia-cached-tokens: 800
x-amortia-cost-usd: 0.002700
x-amortia-output-hash: 0x521dbeeb618de9e0bbd7fd2cbea7f57f2c3df982219db60eb0faf8271f157567
x-amortia-upstream: anthropic
x-payment-response: eyJyZXF1ZXN0X2lkIjoi...
```

Verify the tamper-evident hash chain and EIP-191 ECDSA signatures offline at any time:

```bash
amortia-audit verify ./audit.parquet
```

```text
[amortia-audit] PASS | records=4 | vouchers=0 | receipts=4 | identities=4 | total_metered_wei=16578
  DIDs: did:erc8004:31337:0x0000000000000000000000000000000000008004:1
```

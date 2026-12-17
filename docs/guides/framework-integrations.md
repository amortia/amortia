---
description: "Integrate Amortia spend limits and signed receipts with LangGraph, PydanticAI, CrewAI, Vercel AI SDK, FastMCP, and Claude Desktop/Cursor."
---

# Framework & IDE Integrations (LangGraph, PydanticAI, CrewAI, Vercel AI SDK, Google ADK & FastMCP)

Amortia requires **zero upstream code changes** — point any Python or TypeScript agent framework at `amortia-proxy` with a scoped Virtual API Key (`amk_...`), wrap your Python FastMCP server in 1 line, or drop `amortia-bridge` into Claude Desktop / Cursor.

All recipes below assume `amortia-proxy` is running locally on `http://127.0.0.1:8080` with `amortia.yaml` (see [Multi-Provider Gateway](multi-provider-gateway.md)).

---

## LangChain & LangGraph

Point `ChatAnthropic`, `ChatOpenAI`, or `ChatGoogleGenerativeAI` at `amortia-proxy`. Every LangGraph node turn is automatically budget-capped, model-gated, and hash-chained to Parquet / S3 WORM:

=== "LangGraph + Claude (Anthropic)"
    ```python
    from langchain_anthropic import ChatAnthropic

    llm = ChatAnthropic(
        model="claude-sonnet-4-5",
        anthropic_api_url="http://127.0.0.1:8080",
        api_key="amk_live_eng_01",
    )
    resp = llm.invoke("Summarize the latest incident report.")
    ```

=== "LangGraph + OpenAI / DeepSeek / Kimi K3"
    ```python
    from langchain_openai import ChatOpenAI

    llm = ChatOpenAI(
        model="deepseek-reasoner",  # or "kimi-k3", "gpt-4.1", "o4-mini"
        base_url="http://127.0.0.1:8080/v1",
        api_key="amk_live_eng_01",
    )
    resp = llm.invoke("Generate a migration plan.")
    ```

=== "LangGraph + Google Gemini"
    ```python
    from langchain_google_genai import ChatGoogleGenerativeAI

    llm = ChatGoogleGenerativeAI(
        model="gemini-2.5-pro",
        google_api_key="amk_live_eng_01",
        client_options={"api_endpoint": "http://127.0.0.1:8080"},
    )
    ```

---

## PydanticAI

Use standard provider constructors pointed at `amortia-proxy` so structured agent retries can never blow your hourly budget:

```python
from openai import AsyncOpenAI
from pydantic_ai import Agent
from pydantic_ai.models.openai import OpenAIModel
from pydantic_ai.providers.openai import OpenAIProvider

client = AsyncOpenAI(base_url="http://127.0.0.1:8080/v1", api_key="amk_live_eng_01")
model = OpenAIModel("kimi-k3", provider=OpenAIProvider(openai_client=client))
agent = Agent(model, system_prompt="Return concise financial summaries.")
```

---

## OpenAI Agents SDK & CrewAI

Both frameworks honor standard OpenAI environment variables — zero code changes required:

```bash
export OPENAI_BASE_URL="http://127.0.0.1:8080/v1"
export OPENAI_API_KEY="amk_live_eng_01"
# Routes gpt-*, deepseek-*, kimi-* automatically via amortia.yaml upstreams:
python my_crew_or_agent.py
```

---

## Vercel AI SDK (TypeScript / Next.js)

Works natively from Node.js / Edge runtimes over standard HTTP with zero Python in your web app:

```typescript
import { createAnthropic } from "@ai-sdk/anthropic";
import { createOpenAI } from "@ai-sdk/openai";
import { generateText } from "ai";

const anthropic = createAnthropic({
  baseURL: "http://127.0.0.1:8080/v1",
  apiKey: process.env.AMORTIA_VIRTUAL_KEY!, // amk_live_eng_01
});

const openaiCompat = createOpenAI({
  baseURL: "http://127.0.0.1:8080/v1",
  apiKey: process.env.AMORTIA_VIRTUAL_KEY!,
});

const { text } = await generateText({
  model: anthropic("claude-sonnet-4-5"),
  prompt: "Explain EIP-1559 congestion pricing in 2 sentences.",
});
```

---

## Google GenAI SDK & Google ADK

Point `google-genai` directly at Amortia's native `/v1beta/models/{model}:generateContent` & `:streamGenerateContent` endpoints:

```python
from google import genai

client = genai.Client(
    api_key="amk_live_eng_01",
    http_options={"base_url": "http://127.0.0.1:8080"},
)
resp = client.models.generate_content(
    model="gemini-2.5-pro",
    contents="List 3 risks of unpriced agent retry loops.",
)
print(resp.text)
```

---

## Local `vLLM`, Ollama & SGLang (Zero API Cost)

Wrap self-hosted GPU clusters with `latency_pid` or `priority_lanes` so urgent agents jump ahead of batch reasoning jobs without static rate limits:

```bash
amortia-proxy \
  --target http://127.0.0.1:11434/v1 \
  --pricing latency_pid \
  --target-latency-ms 400 \
  --metering token_asymmetric \
  --policy-file ./amortia.yaml \
  --port 8080
```

---

## FastMCP / FastAPI (1-Line In-Process Middleware)

Wrap an existing Python MCP tool server directly in-process (no Docker sidecar required):

```python
import uvicorn
from amortia import wrap_asgi_app
from my_mcp_server import mcp  # unmodified FastMCP or FastAPI app

app = wrap_asgi_app(
    mcp.streamable_http_app(),
    pricing_mode="latency_pid",
    metering_mode="cost_plus",
    storage_url="valkey://127.0.0.1:6379/0",
    policy_file="./amortia.yaml",
    audit_sink_url="./audit.parquet",
    audit_hash_only=True,
    admin_token="adm_secret",
)

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8080)
```

---

## Claude Code, Claude Desktop, Cursor & Windsurf

- **Claude Code (LLM Spend Firewall):** See the dedicated [Cap Claude Code Spend at \$20/Day](claude-code-spend-cap.md) guide.
- **Claude Desktop / Cursor / Windsurf (Paid MCP Tool Bridge):** See [IDE & Desktop Bridge](../sdk/ide-bridge.md) for the drop-in `amortia-bridge` `mcpServers` JSON snippet with hard client-side session budget ceilings.

# Framework & IDE Integrations (LangGraph, CrewAI, FastMCP & Cursor)

Amortia requires **zero upstream code changes** — point any agent framework's LLM client `base_url` at `amortia-proxy`, wrap your Python FastMCP server in 1 line, or drop `amortia-bridge` into Claude Desktop / Cursor.

---

## LangChain & LangGraph

Point `ChatOpenAI`, `ChatAnthropic`, or `ChatGoogleGenerativeAI` at your running `amortia-proxy` with a scoped Virtual API Key (`amk_...`). Every node execution in your LangGraph state machine is automatically budget-capped, model-gated, and hash-chained to Parquet / S3 WORM:

=== "LangGraph + Claude (Anthropic)"
    ```python
    from langchain_anthropic import ChatAnthropic

    llm = ChatAnthropic(
        model="claude-sonnet-4-5",
        anthropic_api_url="http://127.0.0.1:8080",
        api_key="amk_live_eng_01",
    )
    ```

=== "LangGraph + OpenAI / DeepSeek / Kimi"
    ```python
    from langchain_openai import ChatOpenAI

    llm = ChatOpenAI(
        model="deepseek-reasoner",  # or "kimi-k3", "gpt-4.1", "o4-mini"
        base_url="http://127.0.0.1:8080/v1",
        api_key="amk_live_eng_01",
    )
    ```

---

## OpenAI Agents SDK & CrewAI

Both frameworks respect standard OpenAI environment variables — zero code changes required:

```bash
export OPENAI_BASE_URL="http://127.0.0.1:8080/v1"
export OPENAI_API_KEY="amk_live_eng_01"
# Works seamlessly with OpenAI, DeepSeek, Kimi K3, or local vLLM via amortia.yaml upstreams
python my_crew_or_agent.py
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

- **Claude Code (LLM Spend Firewall):**
  ```bash
  export ANTHROPIC_BASE_URL=http://127.0.0.1:8080
  export ANTHROPIC_API_KEY=amk_live_eng_01
  claude
  ```
- **Claude Desktop / Cursor / Windsurf (Paid MCP Tool Bridge):**
  See [IDE & Desktop Bridge](../sdk/ide-bridge.md) for the drop-in `amortia-bridge` `mcpServers` JSON snippet with hard client-side session budget ceilings (`--budget-usd`).

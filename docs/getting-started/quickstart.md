# Quickstart

Choose the integration path that fits your stack. Every path leaves your upstream MCP or A2A implementation untouched.

---

## 1. Install the Package

```bash
pip install amortia
```

This installs the `amortia` facade (`import amortia`), the internal packages (`amortia.core`, `amortia.proxy`, `amortia.router`), and four CLI commands (alongside backwards-compatible `econ-*` aliases):

| Command | Alias | Purpose |
| :--- | :--- | :--- |
| `amortia-proxy` | `amortia-proxy` | Run the economic reverse-proxy sidecar or scaffold configs via `amortia-proxy init` |
| `amortia-settler` | `amortia-settler` | Autonomous Guarded-DP Base L2 batch settlement daemon |
| `amortia-audit` | `amortia-audit` | Offline & on-chain cryptographic ledger verification (`verify`) |
| `amortia-bridge` | `amortia-bridge` | Local stdio-to-HTTP bridge for Claude Desktop, Cursor, Windsurf, and Cline |

---

## 2. Wrap an Upstream Server

=== "Option A: CLI Sidecar (Any Language)"

    Point `amortia-proxy` at any existing MCP or A2A HTTP server (Python, TypeScript, Go, Rust, or vLLM) running on port `8000`:

    ```bash
    # Offline zero-crypto budget firewall mode (Anvil preset, no testnet funds required)
    amortia-proxy \
      --target http://127.0.0.1:8000 \
      --network anvil \
      --pricing eip1559 \
      --storage-url sqlite:///./vouchers.db \
      --port 8080
    ```

    Verify the sidecar endpoints:

    ```bash
    curl -s http://127.0.0.1:8080/healthz | python3 -m json.tool
    curl -s http://127.0.0.1:8080/.well-known/did.json | python3 -m json.tool
    curl -s http://127.0.0.1:8080/econ/status | python3 -m json.tool
    ```

    Expected `/healthz` output:

    ```json
    {
      "status": "ok",
      "draining": false,
      "pricing_mode": "eip1559",
      "metering_mode": "legacy_output",
      "chain_id": 31337,
      "storage_backend": "sqlite",
      "policy_enabled": false
    }
    ```

=== "Option B: 1-Line Python / FastMCP Middleware"

    Wrap an existing FastMCP, FastAPI, or Starlette ASGI app in-process with zero Docker sidecar:

    ```python
    from amortia import wrap_fastmcp

    # Accepts a FastMCP server object (auto-detects .http_app / .streamable_http_app / .sse_app)
    # or any standard ASGI application via wrap_asgi_app(app, ...)
    app = wrap_fastmcp(
        my_fastmcp_server,
        network="base-sepolia",
        pricing_mode="eip1559",
        storage_url="sqlite:///./data/vouchers.db",
    )
    ```

    Run with Uvicorn:

    ```bash
    uvicorn my_server:app --host 0.0.0.0 --port 8080
    ```

=== "Option C: Scaffold a Docker Sidecar Bundle"

    Generate a ready-to-run `.env.amortia`, `docker-compose.amortia.yml`, and executable `verify_sidecar.sh` in one command:

    ```bash
    amortia-proxy init \
      --target http://host.docker.internal:8000 \
      --network base-sepolia \
      --asset usdc \
      --storage sqlite \
      --out-dir ./my-sidecar

    cd my-sidecar
    docker compose -f docker-compose.amortia.yml up -d
    ./verify_sidecar.sh
    ```

---

## 3. Call & Verify from an Agent Client

Use `EconomicMCPClient` to automatically negotiate HTTP `402` quotes, enforce a hard session budget ceiling, verify the provider's signed `SHA-256` receipt, and append to a hash-chained JSONL ledger:

```python
import asyncio
from amortia import EconomicMCPClient, verify_audit_ledger

async def main() -> None:
    client = EconomicMCPClient(
        private_key="0x<CLIENT_PRIVATE_KEY>",
        budget_wei=10**16,          # Hard ceiling (0.01 ETH or 10_000_000_000_000_000 base units)
        max_units_per_call=5,
        verify_receipts=True,
        audit_log_path="/tmp/amortia_audit.jsonl",
    )

    response, receipt = await client.call_tool(
        proxy_url="http://127.0.0.1:8080",
        tool_name="compute_digest",
        arguments={"text": "hello-amortia"},
    )
    print("Tool result:", response)
    print("Metered cost:", receipt.actual_cost, "output_hash:", receipt.output_hash)

    report = verify_audit_ledger("/tmp/amortia_audit.jsonl")
    print("Ledger valid:", report.valid, "records:", report.total_records)

asyncio.run(main())
```

Verify the ledger independently from the CLI:

```bash
amortia-audit verify /tmp/amortia_audit.jsonl
```

Expected output:

```text
[amortia-audit] PASS | records=1 | vouchers=1 | receipts=1 | identities=1 | total_metered_wei=100000000000000
  DIDs: did:erc8004:31337:0x0000000000000000000000000000000000008004:1
```

!!! tip "Looking for Zero-Crypto Multi-Provider LLM Firewalls (Claude Code, Gemini, OpenAI, DeepSeek, Kimi)?"
    Jump straight to the **[Multi-Provider LLM Gateway Guide](../guides/multi-provider-gateway.md)** or **[Cap Claude Code Spend at \$20/Day](../guides/claude-code-spend-cap.md)**.

---

## 4. Connect Claude Desktop or Cursor

Print a ready-to-paste `mcpServers` block for `claude_desktop_config.json` or `.cursor/mcp.json`:

```bash
amortia-bridge \
  --url http://127.0.0.1:8080 \
  --budget-wei 10000000000000000 \
  --audit-log ~/.amortia/stdio_audit.jsonl \
  --print-claude-config
```

See the [IDE & Desktop Bridge guide](../sdk/ide-bridge.md) for `--require-did` and Base RPC owner verification options.

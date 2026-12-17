---
title: Quickstart (60s Local Spend Firewall Test)
description: Install Amortia Core v1.0.0 and run a complete local spend-firewall test with one allowed request, one blocked HTTP 402 request, and offline SHA-256 receipt verification—no API keys or crypto wallet required.
---

# Quickstart (60-Second End-to-End Test)

Run a complete, self-contained spend firewall test locally in 60 seconds—**zero upstream API keys and zero cryptocurrency wallet required**. You will see `policy_enabled: true`, one allowed request (`200 OK`), one blocked request over budget (`402 Payment Required`), and offline cryptographic receipt verification (`PASS`).

---

## 1. Install the Package

**Prerequisites:** Python `3.12+` and `curl`.

```bash
pip install amortia
```

This installs the `amortia` Python package and four CLI commands:

| Command | Purpose |
| :--- | :--- |
| `amortia-proxy` | HTTP/SSE spend-firewall reverse proxy, `/authz` gateway hook, and `amortia-proxy init` scaffolder |
| `amortia-audit` | Offline & on-chain cryptographic ledger verification (`verify`, `summary`) |
| `amortia-bridge` | Local stdio-to-HTTP MCP bridge for Claude Desktop, Cursor, Windsurf, and Cline |
| `amortia-settler` | Optional autonomous Guarded-DP Base L2 batch settlement daemon |

---

## 2. Recommended First Test: Self-Contained Local Spend Firewall

### Step A — Create a strict `$0.05/day` policy (`amortia.yaml`)

```bash
cat <<'EOF' > amortia.yaml
apiVersion: amortia/v1
mode: enforce
default_action: deny
require_api_key: true
audit_hash_only: true
api_keys:
  amk_local_demo:
    agent_id: demo-agent
agents:
  demo-agent:
    max_spend_usd_per_day: 0.05
    allowed_models: ["gpt-4o-mini"]
EOF
```

### Step B — Start a tiny local mock upstream (`:8000`) + `amortia-proxy` (`:8080`)

```bash
python3 -c '
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
class H(BaseHTTPRequestHandler):
    def do_POST(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({
            "id": "mock-1",
            "model": "gpt-4o-mini",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 500}
        }).encode())
    def log_message(self, *args): pass
HTTPServer(("127.0.0.1", 8000), H).serve_forever()
' &
MOCK_PID=$!

amortia-proxy \
  --target http://127.0.0.1:8000 \
  --metering cost_plus \
  --policy-file ./amortia.yaml \
  --audit-sink ./demo_audit.jsonl \
  --audit-hash-only \
  --port 8080 &
PROXY_PID=$!
sleep 2
```

### Step C — Verify the policy is active (`policy_enabled: true`)

```bash
curl -s http://127.0.0.1:8080/healthz | python3 -m json.tool
```

Expected `/healthz` output:

```json
{
  "status": "ok",
  "draining": false,
  "pricing_mode": "eip1559",
  "metering_mode": "cost_plus",
  "chain_id": 31337,
  "storage_backend": "memory",
  "policy_enabled": true
}
```

### Step D — Send 1 allowed call (`200 OK`) and 1 over-budget call (`402`)

```bash
# Call 1 ($0.04 <= $0.05 cap) -> ALLOWED (HTTP 200)
curl -i -s -X POST http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer amk_local_demo" \
  -H "Content-Type: application/json" \
  -H "X-Estimated-Cost-Usd: 0.04" \
  -d '{"model":"gpt-4o-mini","messages":[{"role":"user","content":"ping"}]}'

# Call 2 (+$0.04 exceeds $0.05 cap) -> BLOCKED BEFORE UPSTREAM (HTTP 402)
curl -i -s -X POST http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer amk_local_demo" \
  -H "Content-Type: application/json" \
  -H "X-Estimated-Cost-Usd: 0.04" \
  -d '{"model":"gpt-4o-mini","messages":[{"role":"user","content":"retry storm"}]}'
```

Expected decision on Call 2:

```http
HTTP/1.1 402 Payment Required
{"error":"BLOCK_DAILY_BUDGET","detail":"..."}
```

### Step E — Verify the signed SHA-256 receipt ledger offline & clean up

```bash
amortia-audit verify ./demo_audit.jsonl
kill $PROXY_PID $MOCK_PID
rm -f ./amortia.yaml ./demo_audit.jsonl
```

Expected output:

```text
[amortia-audit] PASS | records=1 | vouchers=0 | receipts=1 | identities=1 | ...
```

### Troubleshooting
- **Port already in use:** Pass `--port 8090` to `amortia-proxy` and update the `curl` URLs accordingly.
- **`policy_enabled` is `false`:** Confirm `--policy-file ./amortia.yaml` points to an existing readable YAML file with `apiVersion: amortia/v1`.
- **Want to test without blocking traffic first?** Change `mode: enforce` to `mode: shadow` in `amortia.yaml` — over-budget calls return `200 OK` with `x-amortia-would-block: true`.

---

## 3. Alternative Integration Paths

=== "Claude Code ($20/Day Cap)"

    Cap Claude Code with one environment variable (`ANTHROPIC_BASE_URL=http://127.0.0.1:8080`) and zero raw source-code storage in Parquet.
    See the complete **[Cap Claude Code Spend at \$20/Day Recipe](../guides/claude-code-spend-cap.md)**.

=== "1-Line Python / FastMCP Middleware"

    Wrap an existing FastMCP, FastAPI, or Starlette ASGI app in-process with zero Docker sidecar:

    ```python
    from amortia import wrap_fastmcp

    app = wrap_fastmcp(
        my_fastmcp_server,
        network="anvil",
        pricing_mode="eip1559",
        storage_url="sqlite:///./data/vouchers.db",
    )
    ```

    Run with Uvicorn:

    ```bash
    uvicorn my_server:app --host 127.0.0.1 --port 8080
    ```

=== "Docker Sidecar Bundle"

    Generate a ready-to-run `.env.amortia`, `docker-compose.amortia.yml`, starter `amortia.yaml`, and executable `verify_sidecar.sh`:

    ```bash
    amortia-proxy init \
      --target http://host.docker.internal:8000 \
      --network anvil \
      --storage valkey \
      --pricing amm \
      --policy \
      --out-dir ./my-sidecar

    cd my-sidecar
    docker compose -f docker-compose.amortia.yml up -d
    ./verify_sidecar.sh
    ```

=== "Claude Desktop / Cursor MCP Bridge"

    Print a ready-to-paste `mcpServers` block for `claude_desktop_config.json` or `.cursor/mcp.json`:

    ```bash
    amortia-bridge \
      --url http://127.0.0.1:8080 \
      --budget-wei 10000000000000000 \
      --audit-log ~/.amortia/stdio_audit.jsonl \
      --print-claude-config
    ```

    See the [IDE & Desktop Bridge guide](../sdk/ide-bridge.md) for `--require-did` and Base RPC owner verification options.

---

## 4. Next Steps

- **[Cap Claude Code Spend ($20/Day)](../guides/claude-code-spend-cap.md)** — Production recipe for local coding agents.
- **[Multi-Provider LLM Gateway](../guides/multi-provider-gateway.md)** — Route Anthropic, OpenAI, Gemini, DeepSeek, Kimi, Azure, Vertex, and Bedrock with failover.
- **[Enterprise Rollout](../guides/enterprise-rollout.md)** — Shadow mode, Valkey/PostgreSQL HPA counters, S3/GCS WORM, and Traefik/NGINX `/authz`.
- **[EU AI Act & Swiss FINMA Control Map](../guides/compliance-eu-ai-act-finma.md)** — Technical controls supporting regulated deployments.

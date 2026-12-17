---
description: "Connect Claude Desktop, Cursor, Windsurf, and Cline to remote MCP servers with hard session budget caps and local JSONL audit verification via amortia-bridge."
---

# IDE & Desktop Bridge (`amortia-bridge`)

Desktop and IDE agents (**Claude Desktop**, **Cursor**, **Windsurf**, **Cline**) speak MCP over local `stdio` (`stdin`/`stdout`). **`amortia-bridge`** (alias `amortia-bridge`) bridges local `stdio` JSON-RPC 2.0 frames to any remote Amortia-protected HTTP MCP server while enforcing a hard local budget cap and logging signed receipts.

---

## How It Works

`amortia-bridge` sits between your local IDE MCP host (`stdin`/`stdout`) and any remote `amortia-proxy` (`POST /mcp`):

- **Protocol hygiene:** Strict newline-delimited JSON-RPC 2.0 goes to `stdout`; diagnostic spend/receipt logs go strictly to `stderr`.
- **Free discovery:** `initialize`, `ping`, `tools/list`, `resources/list`, `resources/templates/list`, and `prompts/list` pass through without signing vouchers.
- **Metered `tools/call`:** Automatically negotiates HTTP `402`, enforces `--budget-wei` and `--max-units-per-call`, signs EIP-712 vouchers, verifies provider `SHA-256` `output_hash` receipts, and appends to `--audit-log`.

---

## Setup for Claude Desktop & Cursor

### 1. Install Amortia

```bash
pip install amortia
```

### 2. Generate Your Configuration Snippet

```bash
amortia-bridge \
  --url https://your-mcp-proxy.example.com \
  --budget-wei 10000000000000000 \
  --audit-log ~/.amortia/stdio_audit.jsonl \
  --server-name amortia-remote \
  --print-claude-config
```

Paste the generated JSON into:
- **Claude Desktop (macOS):** `~/Library/Application Support/Claude/claude_desktop_config.json`
- **Cursor:** `.cursor/mcp.json` (project) or `~/.cursor/mcp.json` (global)

```json
{
  "mcpServers": {
    "amortia-remote": {
      "command": "amortia-bridge",
      "args": [
        "--url",
        "https://your-mcp-proxy.example.com",
        "--budget-wei",
        "10000000000000000",
        "--audit-log",
        "/Users/you/.amortia/stdio_audit.jsonl"
      ],
      "env": {
        "AMORTIA_CLIENT_KEY": "0x<YOUR_CLIENT_TESTNET_PRIVATE_KEY>"
      }
    }
  }
}
```

### 3. Optional: Enforce On-Chain W3C DID Verification

Add `--require-did` and `--rpc-url` to `args` so the bridge refuses to sign vouchers for any server whose `did:erc8004` owner does not match the on-chain registry:

```json
"args": [
  "--url", "https://your-mcp-proxy.example.com",
  "--budget-wei", "10000000000000000",
  "--require-did",
  "--rpc-url", "https://sepolia.base.org",
  "--audit-log", "/Users/you/.amortia/stdio_audit.jsonl"
]
```

---

## JSON-RPC Error Codes Returned to the IDE

When a spend guardrail or cryptographic verification check trips, `amortia-bridge` returns a structured JSON-RPC error directly to the host LLM so it stops retrying cleanly:

| JSON-RPC Code | Cause |
| :--- | :--- |
| `-32002` | Hard session `budget_wei` exceeded (`BudgetExceededError`) |
| `-32003` | Retry-storm circuit breaker tripped (`CircuitBreakerTrippedError`) |
| `-32004` | Provider W3C `did:erc8004` verification failed (`IdentityVerificationError`) |
| `-32005` | Provider receipt signature or `SHA-256` `output_hash` verification failed (`ReceiptVerificationError`) |

---

## Auditing Your Local Session

After using paid tools in Claude Desktop or Cursor, audit every call made during the session:

```bash
amortia-audit verify ~/.amortia/stdio_audit.jsonl
```

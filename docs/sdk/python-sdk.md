---
description: "Wrap FastMCP, FastAPI, or Starlette apps in one line with wrap_asgi_app() and call guarded tools with EconomicMCPClient and EconomicA2ARouter."
---

# Python SDK & FastMCP Middleware

The top-level `amortia` module re-exports the core server, client, routing, identity, pricing, and audit symbols from `amortia.core`, `amortia.proxy`, and `amortia.router`:

```python
import amortia

print(amortia.__version__)  # "1.0.0"
```

---

## 1. 1-Line In-Process Server Middleware (`wrap_fastmcp` / `wrap_asgi_app`)

When you run a Python FastMCP, FastAPI, or Starlette MCP/A2A server and do not want a separate Docker sidecar, wrap your ASGI app in-process:

```python
from amortia import wrap_fastmcp, wrap_asgi_app

# Option A: Wrap a FastMCP / official Python MCP server instance
# Auto-detects .http_app(), .streamable_http_app(), or .sse_app()
app = wrap_fastmcp(
    mcp_server,
    network="base-sepolia",
    pricing_mode="eip1559",
    initial_unit_price_wei=10**14,
    max_capacity=8.0,
    epoch_calls_window=4,
    storage_url="sqlite:///./data/vouchers.db",
    settlement_token="native",  # or Base USDC address
    log_format="json",
)

# Option B: Wrap any standard ASGI app (FastAPI, Starlette, Quart)
app = wrap_asgi_app(
    my_fastapi_app,
    network="anvil",
    pricing_mode="amm",
)
```

The returned FastAPI app automatically exposes:
- `GET /healthz`, `GET /econ/status`, `GET /metrics`
- `GET /.well-known/did.json` and enriched `GET /.well-known/agent.json`
- Metered `POST /mcp` and `POST /a2a` (both JSON-RPC and SSE)
- `POST /admin/settle`
- Live internal state at `app.state.econ_state`

---

## 2. Single-Provider MCP Client (`EconomicMCPClient`)

Handles HTTP `402` quote caching, automatic re-quoting on epoch rollover, EIP-712 voucher signing, hard session budget enforcement, receipt verification, and JSONL audit persistence:

```python
import asyncio
from amortia import BudgetExceededError, EconomicMCPClient, verify_audit_ledger

async def run() -> None:
    client = EconomicMCPClient(
        private_key="0x<CLIENT_PRIVATE_KEY>",
        budget_wei=10**16,
        max_units_per_call=5,
        verify_receipts=True,
        audit_log_path="/tmp/mcp_audit.jsonl",
    )
    try:
        response, receipt = await client.call_tool(
            proxy_url="http://127.0.0.1:8080",
            tool_name="summarize",
            arguments={"text": "Base L2 amortized settlement overview."},
        )
        print("Result:", response["result"])
        print("Cost (wei):", receipt.actual_cost, "Hash:", receipt.output_hash)
    except BudgetExceededError as exc:
        print("Hard spend firewall triggered:", exc)

    report = verify_audit_ledger("/tmp/mcp_audit.jsonl")
    assert report.valid

asyncio.run(run())
```

---

## 3. Multi-Provider A2A Router (`MultiProviderA2ARouter`)

Discovers competing A2A specialist agents via `/.well-known/agent.json`, enforces minimum on-chain stake and optional `did:erc8004` ownership checks, routes each task by urgency/latency/price utility, and fails over automatically under congestion:

```python
import asyncio
from amortia.core.identity import ERC8004IdentityResolver
from amortia import MultiProviderA2ARouter

async def run() -> None:
    resolver = ERC8004IdentityResolver(rpc_url="https://sepolia.base.org")
    router = MultiProviderA2ARouter(
        private_key="0x<CLIENT_PRIVATE_KEY>",
        provider_urls=[
            "http://fast-auditor:8080",
            "http://economy-auditor:8081",
        ],
        budget_wei=10**16,
        min_stake_wei=10**17,
        verify_receipts=True,
        identity_resolver=resolver,
        require_verified_identity=True,
        audit_log_path="/tmp/a2a_audit.jsonl",
    )

    selected_url, response, receipt = await router.send_a2a_task(
        task_id="risk-audit-001",
        text="Audit liquidity pool invariants for USDC/WETH.",
        alpha_urgency_wei_per_s=10**13,  # High urgency favors lower latency
        gamma_risk_wei=10**14,
    )
    print(f"Selected: {selected_url} | Paid: {receipt.actual_cost} wei")

asyncio.run(run())
```

---

## 4. Key Exceptions

| Exception | Module | When Raised |
| :--- | :--- | :--- |
| `BudgetExceededError` | `amortia.router.client` | Next call would exceed `budget_wei` (no upstream call made) |
| `CircuitBreakerTrippedError` | `amortia.router.client` | Retry storm / consecutive failure threshold reached |
| `IdentityVerificationError` | `amortia.core.identity` | Malformed DID or on-chain ERC-8004 `owner` mismatch |
| `ReceiptVerificationError` | `amortia.core.vouchers` | Invalid provider EIP-191 receipt signature or `SHA-256` `output_hash` tamper |

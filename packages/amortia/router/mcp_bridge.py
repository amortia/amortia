"""Local `amortia-bridge` CLI bridging MCP stdio (Claude Desktop, Cursor, Windsurf, Cline)
to remote Amortia-protected HTTP MCP servers (`amortia-proxy`).

Free discovery calls (`initialize`, `tools/list`, `resources/list`, `prompts/list`, `ping`)
pass through untouched. Paid `tools/call` invocations automatically negotiate HTTP 402 quotes,
enforce hard per-session budget caps, verify W3C `did:erc8004` owners (optional), sign EIP-712
cumulative vouchers, verify provider SHA-256 `output_hash` receipts, and persist an offline-
auditable JSONL ledger (`amortia-audit verify`).

All protocol frames use strict newline-delimited JSON-RPC 2.0 on stdout; diagnostics go to stderr.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx

from amortia.core.env import get_env
from amortia.core.identity import ERC8004IdentityResolver, IdentityVerificationError
from amortia.core.vouchers import ReceiptVerificationError
from amortia.proxy.cli import DEFAULT_DEV_PK
from amortia.router.client import BudgetExceededError, CircuitBreakerTrippedError, EconomicMCPClient

FREE_PASSTHROUGH_METHODS = frozenset(
    {
        "initialize",
        "ping",
        "tools/list",
        "resources/list",
        "resources/templates/list",
        "prompts/list",
    }
)


def _jsonrpc_error(req_id: Any, code: int, message: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


class MCPEconBridge:
    """Async JSON-RPC stdio <-> paid HTTP MCP bridge backed by EconomicMCPClient."""

    def __init__(
        self,
        remote_url: str,
        client_private_key: str,
        budget_wei: int = 10**16,
        max_units_per_call: int = 5,
        audit_log_path: str | Path | None = None,
        require_verified_identity: bool = False,
        rpc_url: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.remote_url = remote_url.rstrip("/")
        self._transport = transport
        resolver = ERC8004IdentityResolver(rpc_url=rpc_url) if rpc_url else None
        self.econ_client = EconomicMCPClient(
            private_key=client_private_key,
            budget_wei=budget_wei,
            max_units_per_call=max_units_per_call,
            transport=transport,
            verify_receipts=True,
            identity_resolver=resolver,
            require_verified_identity=require_verified_identity,
            audit_log_path=audit_log_path,
        )

    async def handle_payload(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        """Process one decoded JSON-RPC 2.0 message and return a response dict (or None for notifications)."""
        req_id = payload.get("id")
        method = str(payload.get("method", ""))

        # JSON-RPC 2.0 notifications carry no id and expect no response
        if "id" not in payload:
            if method and method != "notifications/initialized":
                try:
                    async with httpx.AsyncClient(transport=self._transport, timeout=15.0) as http:
                        await http.post(f"{self.remote_url}/mcp", json=payload)
                except Exception as exc:  # noqa: BLE001
                    print(f"[amortia-bridge] notification forward error: {exc}", file=sys.stderr, flush=True)
            return None

        if method == "tools/call":
            params = payload.get("params") or {}
            tool_name = str(params.get("name", ""))
            arguments = params.get("arguments") or {}
            try:
                resp_json, receipt = await self.econ_client.call_tool(
                    self.remote_url,
                    tool_name,
                    arguments,
                    request_id=req_id,
                )
                print(
                    f"[amortia-bridge] paid tool={tool_name} cost={receipt.actual_cost} wei "
                    f"total_spent={self.econ_client.total_spent_wei}/{self.econ_client.budget_wei} wei "
                    f"output_hash={receipt.output_hash[:14]}...",
                    file=sys.stderr,
                    flush=True,
                )
                return resp_json
            except BudgetExceededError as exc:
                return _jsonrpc_error(
                    req_id,
                    -32002,
                    f"Amortia budget exceeded: {exc}",
                    {
                        "spent_wei": self.econ_client.total_spent_wei,
                        "budget_wei": self.econ_client.budget_wei,
                    },
                )
            except CircuitBreakerTrippedError as exc:
                return _jsonrpc_error(req_id, -32003, f"Amortia circuit breaker tripped: {exc}")
            except IdentityVerificationError as exc:
                return _jsonrpc_error(req_id, -32004, f"Amortia DID verification failed: {exc}")
            except ReceiptVerificationError as exc:
                return _jsonrpc_error(req_id, -32005, f"Amortia receipt audit failed: {exc}")
            except Exception as exc:  # noqa: BLE001
                return _jsonrpc_error(req_id, -32603, f"Amortia bridge error: {exc}")

        if method == "initialize":
            # Forward initialize if remote supports it, else respond cleanly for local MCP clients
            try:
                async with httpx.AsyncClient(transport=self._transport, timeout=15.0) as http:
                    resp = await http.post(f"{self.remote_url}/mcp", json=payload)
                if resp.status_code == 200:
                    data = resp.json()
                    if "result" in data:
                        return data
            except Exception as exc:  # noqa: BLE001
                print(
                    f"[amortia-bridge] initialize fallback ({exc})",
                    file=sys.stderr,
                    flush=True,
                )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "amortia-bridge", "version": "0.6.0"},
                },
            }

        # Free passthrough methods (tools/list, resources/list, ping, etc.)
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=30.0) as http:
                resp = await http.post(f"{self.remote_url}/mcp", json=payload)
            return resp.json()
        except Exception as exc:  # noqa: BLE001
            return _jsonrpc_error(req_id, -32603, f"Upstream MCP request failed: {exc}")

    async def handle_line(self, raw_line: str) -> str | None:
        """Decode one stdio JSON-RPC line and return serialized response line (or None)."""
        stripped = raw_line.strip()
        if not stripped:
            return None
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError as exc:
            return json.dumps(_jsonrpc_error(None, -32700, f"Parse error: {exc}"), separators=(",", ":"))
        result = await self.handle_payload(payload)
        if result is None:
            return None
        return json.dumps(result, separators=(",", ":"))


def format_claude_desktop_config(
    *,
    server_name: str,
    remote_url: str,
    budget_wei: int,
    audit_log: str,
) -> str:
    cfg = {
        "mcpServers": {
            server_name: {
                "command": "amortia-bridge",
                "args": [
                    "--url",
                    remote_url,
                    "--budget-wei",
                    str(budget_wei),
                    "--audit-log",
                    audit_log,
                ],
                "env": {
                    "AMORTIA_CLIENT_KEY": "0x<YOUR_CLIENT_TESTNET_PRIVATE_KEY>",
                },
            }
        }
    }
    return json.dumps(cfg, indent=2)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="amortia-bridge",
        description=(
            "Connect Claude Desktop, Cursor, Windsurf, or Cline (MCP stdio) to any remote "
            "Amortia-protected HTTP MCP server with hard budget caps and cryptographic audit receipts."
        ),
    )
    parser.add_argument(
        "--url",
        default=get_env("AMORTIA_REMOTE_MCP_URL", "http://127.0.0.1:8080"),
        help="Remote amortia-proxy MCP base URL (env AMORTIA_REMOTE_MCP_URL)",
    )
    parser.add_argument(
        "--client-key",
        default=get_env("AMORTIA_CLIENT_KEY", DEFAULT_DEV_PK),
        help="Client EVM private key for EIP-712 vouchers (prefer env AMORTIA_CLIENT_KEY)",
    )
    parser.add_argument(
        "--budget-wei",
        type=int,
        default=int(get_env("AMORTIA_BUDGET_WEI", str(10**16)) or str(10**16)),
        help="Hard per-session budget ceiling in base units (default: 0.01 ETH = 1e16 wei)",
    )
    parser.add_argument(
        "--max-units-per-call",
        type=int,
        default=int(get_env("AMORTIA_MAX_UNITS_PER_CALL", "5") or "5"),
        help="Maximum metered units pre-authorized per single call (default: 5)",
    )
    parser.add_argument(
        "--audit-log",
        default=get_env("AMORTIA_AUDIT_LOG", str(Path.home() / ".amortia" / "stdio_audit.jsonl")),
        help="Path to append-only hash-chained JSONL audit ledger (verifiable via amortia-audit verify)",
    )
    parser.add_argument(
        "--require-did",
        action="store_true",
        help="Fail closed if provider x402 quote lacks a verified did:erc8004 owner",
    )
    parser.add_argument(
        "--rpc-url",
        default=get_env("AMORTIA_RPC_URL"),
        help="Optional Base L2 RPC URL for live ERC-8004 DID owner resolution",
    )
    parser.add_argument(
        "--print-claude-config",
        action="store_true",
        help="Print ready-to-paste JSON snippet for claude_desktop_config.json / .cursor/mcp.json and exit",
    )
    parser.add_argument(
        "--server-name",
        default="amortia-remote",
        help="Server name key used with --print-claude-config (default: amortia-remote)",
    )
    return parser


async def _serve_stdio(bridge: MCPEconBridge) -> None:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    await loop.connect_read_pipe(lambda: protocol, sys.stdin)

    print(
        f"[amortia-bridge] Connected stdio -> {bridge.remote_url} "
        f"(budget={bridge.econ_client.budget_wei} wei)",
        file=sys.stderr,
        flush=True,
    )
    while True:
        raw = await reader.readline()
        if not raw:
            break
        out = await bridge.handle_line(raw.decode("utf-8", errors="replace"))
        if out is not None:
            sys.stdout.write(out + "\n")
            sys.stdout.flush()


def main(argv: Sequence[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    if args.print_claude_config:
        print(
            format_claude_desktop_config(
                server_name=args.server_name,
                remote_url=args.url,
                budget_wei=args.budget_wei,
                audit_log=args.audit_log,
            )
        )
        return

    bridge = MCPEconBridge(
        remote_url=args.url,
        client_private_key=args.client_key,
        budget_wei=args.budget_wei,
        max_units_per_call=args.max_units_per_call,
        audit_log_path=args.audit_log or None,
        require_verified_identity=args.require_did,
        rpc_url=args.rpc_url,
    )
    asyncio.run(_serve_stdio(bridge))


if __name__ == "__main__":
    main()

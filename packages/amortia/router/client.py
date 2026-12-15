"""Client Economic Router SDK for x402-enabled MCP & A2A endpoints."""

from __future__ import annotations

import asyncio
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

import httpx
from eth_account import Account
from web3 import Web3

from amortia.core.audit import AuditLedger
from amortia.core.cloud import CloudControlPlaneClient, CloudPolicyBlockedError
from amortia.core.identity import ERC8004IdentityResolver, IdentityVerificationError
from amortia.core.schemas import CumulativeVoucher, MeteredReceipt
from amortia.core.vouchers import (
    decode_receipt_header,
    encode_payment_header,
    sign_cumulative_voucher,
    verify_metered_receipt,
)


def _inject_trace_headers(headers: dict[str, str]) -> None:
    """Propagate W3C traceparent/tracestate headers if OpenTelemetry is active (no-op otherwise)."""
    try:
        from opentelemetry.propagate import inject

        inject(headers)
    except ImportError:
        return


class BudgetExceededError(RuntimeError):
    """Raised when a dynamic 402 quote exceeds the client's remaining task budget."""


class CircuitBreakerTrippedError(RuntimeError):
    """Raised when retry attempts exceed the client's retry-storm threshold."""


@dataclass
class ChannelTracker:
    channel_id: int = 1
    nonce: int = 0
    cumulative_metered_wei: int = 0
    last_quote: dict[str, Any] | None = None


class EconomicMCPClient:
    """Drop-in MCP HTTP client implementing x402 402-negotiation, EIP-712 signing, and circuit breaking."""

    def __init__(
        self,
        private_key: str,
        budget_wei: int,
        max_units_per_call: int = 5,
        max_retries_per_call: int = 2,
        channel_id: int | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        verify_receipts: bool = True,
        identity_resolver: ERC8004IdentityResolver | None = None,
        require_verified_identity: bool = False,
        audit_log_path: str | Path | None = None,
        cloud_client: CloudControlPlaneClient | None = None,
        timeout_s: float = 60.0,
    ) -> None:
        self.private_key = private_key
        self.address = Account.from_key(private_key).address
        self.budget_wei = budget_wei
        self.total_spent_wei = 0
        self.max_units_per_call = max_units_per_call
        self.max_retries_per_call = max_retries_per_call
        self.default_channel_id = channel_id if channel_id is not None else (secrets.randbits(48) or 1)
        self._transport = transport
        self.verify_receipts = verify_receipts
        self.identity_resolver = identity_resolver
        self.require_verified_identity = require_verified_identity
        self.audit_ledger = AuditLedger(audit_log_path) if audit_log_path is not None else None
        self.cloud_client = cloud_client
        self.timeout_s = max(0.1, float(timeout_s))
        self._channels: dict[str, ChannelTracker] = {}
        self._http_client: httpx.AsyncClient | None = None
        self._http_loop_id: int | None = None

    def _get_http_client(self) -> httpx.AsyncClient:
        loop_id = id(asyncio.get_running_loop())
        if self._http_loop_id != loop_id or self._http_client is None or self._http_client.is_closed:
            self._http_loop_id = loop_id
            kwargs: dict[str, Any] = {"timeout": self.timeout_s}
            if self._transport is not None:
                kwargs["transport"] = self._transport
            else:
                kwargs["limits"] = httpx.Limits(
                    max_connections=100, max_keepalive_connections=50
                )
            self._http_client = httpx.AsyncClient(**kwargs)
        return self._http_client

    async def aclose(self) -> None:
        """Close the pooled HTTP/1.1 keep-alive client."""
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
            self._http_client = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    def _verify_quote_identity(self, quote: dict[str, Any]) -> None:
        agent_did = quote.get("agent_did")
        if self.identity_resolver is None and not self.require_verified_identity:
            return
        if not agent_did:
            raise IdentityVerificationError("Provider x402 quote is missing agent_did")
        if self.identity_resolver is not None:
            self.identity_resolver.verify_provider_identity(
                str(agent_did),
                str(quote["provider"]),
                expected_chain_id=int(quote["chain_id"]),
            )

    def _effective_quote_unit_price(
        self,
        quote: dict[str, Any],
        tool_name: str = "",
        priority: str | None = None,
    ) -> int:
        base = int(quote.get("base_unit_price_wei", quote["unit_price_wei"]))
        if priority:
            lanes_block = quote.get("priority_lanes")
            if isinstance(lanes_block, dict):
                lanes_map = lanes_block.get("lanes")
                if isinstance(lanes_map, dict) and priority.lower() in lanes_map:
                    base = int(lanes_map[priority.lower()]["total_unit_price_wei"])
        if tool_name:
            fixed_map = quote.get("tool_fixed_prices")
            if isinstance(fixed_map, dict) and tool_name in fixed_map:
                return max(0, int(fixed_map[tool_name]))
            mult_map = quote.get("tool_multipliers")
            if isinstance(mult_map, dict) and tool_name in mult_map:
                mult = float(mult_map[tool_name])
                if base == 0 or mult == 0:
                    return 0
                return max(1, round(base * mult))
            if quote.get("tool_name") and quote.get("tool_name") != tool_name:
                return base
        if priority:
            return base
        return int(quote["unit_price_wei"])

    def _build_signed_voucher(
        self,
        quote: dict[str, Any],
        tracker: ChannelTracker,
        *,
        tool_name: str = "",
        priority: str | None = None,
    ) -> CumulativeVoucher:
        unit_price = self._effective_quote_unit_price(quote, tool_name=tool_name, priority=priority)
        max_call_cost = unit_price * self.max_units_per_call
        if self.total_spent_wei + max_call_cost > self.budget_wei:
            raise BudgetExceededError(
                f"Quote max_call_cost={max_call_cost} exceeds remaining budget "
                f"{self.budget_wei - self.total_spent_wei}"
            )

        tracker.nonce += 1
        cumulative_authorized = tracker.cumulative_metered_wei + max_call_cost
        unsigned = CumulativeVoucher(
            client=Web3.to_checksum_address(self.address),
            provider=Web3.to_checksum_address(quote["provider"]),
            channel_id=tracker.channel_id,
            cumulative_authorized=cumulative_authorized,
            max_call_cost=max_call_cost,
            nonce=tracker.nonce,
            expiry=int(quote["expires_at"]),
        )
        return sign_cumulative_voucher(
            unsigned,
            private_key=self.private_key,
            chain_id=int(quote["chain_id"]),
            verifying_contract=Web3.to_checksum_address(quote["settlement_contract"]),
        )

    async def call_tool(
        self,
        proxy_url: str,
        tool_name: str,
        arguments: dict[str, Any],
        request_id: int = 1,
        priority: str | None = None,
    ) -> tuple[dict[str, Any], MeteredReceipt]:
        """Invoke an MCP tool behind amortia.proxy with automatic 402 negotiation and EIP-712 signing."""
        endpoint = f"{proxy_url.rstrip('/')}/mcp"
        payload = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
        tracker = self._channels.setdefault(proxy_url, ChannelTracker(channel_id=self.default_channel_id))

        client = self._get_http_client()
        if True:
            headers: dict[str, str] = {}
            if priority:
                headers["X-Amortia-Priority"] = priority.strip().lower()
            _inject_trace_headers(headers)
            voucher: CumulativeVoucher | None = None
            if tracker.last_quote is not None:
                self._verify_quote_identity(tracker.last_quote)
                if self.cloud_client is not None:
                    est_usd = self.cloud_client.estimate_usd(metered_units=float(self.max_units_per_call))
                    dec = await self.cloud_client.authorize(
                        provider_did=str(tracker.last_quote.get("agent_did", "")),
                        endpoint=endpoint,
                        requested_usd=est_usd,
                    )
                    if not dec.allowed:
                        raise CloudPolicyBlockedError(dec.decision, dec.reason, dec.http_status)
                voucher = self._build_signed_voucher(
                    tracker.last_quote, tracker, tool_name=tool_name, priority=priority
                )
                headers["X-PAYMENT"] = encode_payment_header(voucher)

            for attempt in range(self.max_retries_per_call + 1):
                resp = await client.post(endpoint, json=payload, headers=headers)
                receipt_hdr = resp.headers.get("X-PAYMENT-RESPONSE")
                is_outcome_response = bool(receipt_hdr and resp.headers.get("X-Amortia-Outcome"))
                if resp.status_code == 200 or is_outcome_response:
                    if not receipt_hdr:
                        raise RuntimeError("Missing X-PAYMENT-RESPONSE header from amortia.proxy")
                    receipt = decode_receipt_header(receipt_hdr)
                    resp_json = resp.json()
                    if self.verify_receipts:
                        verify_metered_receipt(
                            receipt,
                            response_json=resp_json,
                            expected_provider=voucher.provider if voucher else None,
                            expected_client=self.address,
                            max_call_cost=voucher.max_call_cost if voucher else None,
                        )
                    tracker.cumulative_metered_wei += receipt.actual_cost
                    self.total_spent_wei += receipt.actual_cost
                    if self.audit_ledger is not None and voucher is not None and tracker.last_quote is not None:
                        self.audit_ledger.append(
                            protocol="mcp",
                            endpoint=endpoint,
                            agent_did=tracker.last_quote.get("agent_did"),
                            chain_id=int(tracker.last_quote["chain_id"]),
                            settlement_contract=str(tracker.last_quote["settlement_contract"]),
                            request_payload=payload,
                            response_payload=resp_json,
                            voucher=voucher,
                            receipt=receipt,
                        )
                    if self.cloud_client is not None and tracker.last_quote is not None:
                        unit_p = max(1, int(tracker.last_quote["unit_price_wei"]))
                        actual_usd = self.cloud_client.estimate_usd(
                            metered_units=max(1.0, receipt.actual_cost / unit_p),
                            raw_amount=receipt.actual_cost,
                        )
                        await self.cloud_client.ingest_receipt(
                            provider_did=str(tracker.last_quote.get("agent_did", "")),
                            receipt=receipt,
                            actual_cost_usd=actual_usd,
                        )
                    return resp_json, receipt

                if resp.headers.get("X-Amortia-Decision"):
                    err_body = {}
                    try:
                        err_body = resp.json()
                    except ValueError:
                        pass
                    raise CloudPolicyBlockedError(
                        str(resp.headers["X-Amortia-Decision"]),
                        str(err_body.get("reason", resp.text)),
                        resp.status_code,
                    )

                if resp.status_code == 402:
                    if attempt >= self.max_retries_per_call:
                        raise CircuitBreakerTrippedError(
                            f"Exceeded max_retries_per_call={self.max_retries_per_call} on 402 re-quotes"
                        )
                    quote = resp.json()["x402"]
                    self._verify_quote_identity(quote)
                    if self.cloud_client is not None:
                        est_usd = self.cloud_client.estimate_usd(metered_units=float(self.max_units_per_call))
                        dec = await self.cloud_client.authorize(
                            provider_did=str(quote.get("agent_did", "")),
                            endpoint=endpoint,
                            requested_usd=est_usd,
                        )
                        if not dec.allowed:
                            raise CloudPolicyBlockedError(dec.decision, dec.reason, dec.http_status)
                    tracker.last_quote = quote
                    voucher = self._build_signed_voucher(
                        quote, tracker, tool_name=tool_name, priority=priority
                    )
                    headers["X-PAYMENT"] = encode_payment_header(voucher)
                    continue

                # Sync channel spend from X-PAYMENT-RESPONSE on metered non-200 errors (e.g. per_call HTTP 5xx)
                # before raising HTTPStatusError so subsequent calls never suffer HTTP 402 cumulative desync.
                if receipt_hdr:
                    receipt = decode_receipt_header(receipt_hdr)
                    err_json: dict[str, Any] | None = None
                    try:
                        parsed_err = resp.json()
                        if isinstance(parsed_err, dict):
                            err_json = parsed_err
                    except ValueError:
                        err_json = None
                    if self.verify_receipts and err_json is not None:
                        verify_metered_receipt(
                            receipt,
                            response_json=err_json,
                            expected_provider=voucher.provider if voucher else None,
                            expected_client=self.address,
                            max_call_cost=voucher.max_call_cost if voucher else None,
                        )
                    tracker.cumulative_metered_wei += receipt.actual_cost
                    self.total_spent_wei += receipt.actual_cost
                    if (
                        self.audit_ledger is not None
                        and voucher is not None
                        and tracker.last_quote is not None
                        and err_json is not None
                    ):
                        self.audit_ledger.append(
                            protocol="mcp",
                            endpoint=endpoint,
                            agent_did=tracker.last_quote.get("agent_did"),
                            chain_id=int(tracker.last_quote["chain_id"]),
                            settlement_contract=str(tracker.last_quote["settlement_contract"]),
                            request_payload=payload,
                            response_payload=err_json,
                            voucher=voucher,
                            receipt=receipt,
                        )
                    if self.cloud_client is not None and tracker.last_quote is not None:
                        unit_p = max(1, int(tracker.last_quote["unit_price_wei"]))
                        actual_usd = self.cloud_client.estimate_usd(
                            metered_units=max(1.0, receipt.actual_cost / unit_p),
                            raw_amount=receipt.actual_cost,
                        )
                        await self.cloud_client.ingest_receipt(
                            provider_did=str(tracker.last_quote.get("agent_did", "")),
                            receipt=receipt,
                            actual_cost_usd=actual_usd,
                        )

                resp.raise_for_status()

        raise CircuitBreakerTrippedError("Unreachable retry loop exit")

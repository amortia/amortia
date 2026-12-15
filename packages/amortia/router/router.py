"""Multi-Provider Congestion-Game Router for A2A & MCP endpoints."""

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
from amortia.core.identity import ERC8004IdentityResolver, IdentityVerificationError
from amortia.core.schemas import CumulativeVoucher, MeteredReceipt
from amortia.core.vouchers import (
    decode_receipt_header,
    encode_payment_header,
    sign_cumulative_voucher,
    verify_metered_receipt,
)
from amortia.router import ProviderCandidate, score_provider
from amortia.router.client import (
    BudgetExceededError,
    ChannelTracker,
    CircuitBreakerTrippedError,
    _inject_trace_headers,
)


class NoEligibleProviderError(RuntimeError):
    """Raised when no candidate provider passes stake/risk filtering and budget limits."""


@dataclass
class DiscoveredA2AProvider:
    base_url: str
    agent_name: str
    x_econ: dict[str, Any]
    candidate: ProviderCandidate


class MultiProviderA2ARouter:
    """Discovers A2A Agent Cards, filters by stake/risk, routes by congestion-game disutility,
    and automatically reroutes on dynamic 402 price spikes.
    """

    def __init__(
        self,
        private_key: str,
        provider_urls: list[str],
        budget_wei: int,
        min_stake_wei: int = 0,
        max_units_per_call: int = 5,
        max_reroutes_per_task: int = 3,
        channel_id: int | None = None,
        transports: dict[str, httpx.AsyncBaseTransport] | None = None,
        verify_receipts: bool = True,
        identity_resolver: ERC8004IdentityResolver | None = None,
        require_verified_identity: bool = False,
        min_reputation: int | None = None,
        audit_log_path: str | Path | None = None,
        timeout_s: float = 60.0,
    ) -> None:
        self.private_key = private_key
        self.address = Account.from_key(private_key).address
        self.provider_urls = [u.rstrip("/") for u in provider_urls]
        self.budget_wei = budget_wei
        self.min_stake_wei = min_stake_wei
        self.max_units_per_call = max_units_per_call
        self.max_reroutes_per_task = max_reroutes_per_task
        self.default_channel_id = channel_id if channel_id is not None else (secrets.randbits(48) or 1)
        self.transports = {k.rstrip("/"): v for k, v in (transports or {}).items()}
        self.verify_receipts = verify_receipts
        self.identity_resolver = identity_resolver
        self.require_verified_identity = require_verified_identity
        self.min_reputation = min_reputation
        self.audit_ledger = AuditLedger(audit_log_path) if audit_log_path is not None else None
        self.timeout_s = max(0.1, float(timeout_s))

        self.total_spent_wei = 0
        self._channels: dict[str, ChannelTracker] = {}
        self._http_clients: dict[str, httpx.AsyncClient] = {}
        self._http_loop_id: int | None = None

    def _transport_for(self, base_url: str) -> httpx.AsyncBaseTransport | None:
        return self.transports.get(base_url.rstrip("/"))

    def _get_http_client(self, base_url: str) -> httpx.AsyncClient:
        loop_id = id(asyncio.get_running_loop())
        if self._http_loop_id != loop_id:
            self._http_loop_id = loop_id
            self._http_clients.clear()
        key = base_url.rstrip("/")
        client = self._http_clients.get(key)
        if client is None or client.is_closed:
            transport = self._transport_for(key)
            kwargs: dict[str, Any] = {"timeout": self.timeout_s}
            if transport is not None:
                kwargs["transport"] = transport
            else:
                kwargs["limits"] = httpx.Limits(
                    max_connections=100, max_keepalive_connections=50
                )
            client = httpx.AsyncClient(**kwargs)
            self._http_clients[key] = client
        return client

    async def aclose(self) -> None:
        """Close all pooled HTTP/1.1 keep-alive clients."""
        for client in list(self._http_clients.values()):
            if not client.is_closed:
                await client.aclose()
        self._http_clients.clear()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def discover_providers(self) -> list[DiscoveredA2AProvider]:
        """Fetch /.well-known/agent.json from all candidates and filter by minimum stake."""
        discovered: list[DiscoveredA2AProvider] = []
        for base_url in self.provider_urls:
            client = self._get_http_client(base_url)
            resp = await client.get(f"{base_url}/.well-known/agent.json")
            if resp.status_code != 200:
                continue
            card = resp.json()
            x_econ = card.get("x-econ")
            if not isinstance(x_econ, dict):
                continue
            stake_wei = int(x_econ.get("staked_collateral_wei", 0))
            if stake_wei < self.min_stake_wei:
                continue

            if self.identity_resolver is not None or self.require_verified_identity:
                agent_did = x_econ.get("agent_did")
                if not agent_did:
                    continue
                if self.identity_resolver is not None:
                    try:
                        self.identity_resolver.verify_provider_identity(
                            str(agent_did),
                            str(x_econ["provider"]),
                            expected_chain_id=int(x_econ["chain_id"]),
                            min_reputation=self.min_reputation,
                        )
                    except IdentityVerificationError:
                        continue

            candidate = ProviderCandidate(
                provider_id=str(x_econ["provider"]),
                endpoint=base_url,
                quoted_unit_price=float(x_econ["unit_price_wei"]),
                expected_latency_s=float(x_econ.get("estimated_latency_s", 0.1)),
                failure_risk=float(x_econ.get("failure_risk", 0.01)),
                staked_collateral=float(stake_wei),
            )
            discovered.append(
                DiscoveredA2AProvider(
                    base_url=base_url,
                    agent_name=str(card.get("name", base_url)),
                    x_econ=x_econ,
                    candidate=candidate,
                )
            )
        return discovered

    def rank_providers(
        self,
        providers: list[DiscoveredA2AProvider],
        alpha_urgency_wei_per_s: float,
        gamma_risk_wei: float,
        estimated_units: float = 2.0,
    ) -> list[tuple[float, DiscoveredA2AProvider]]:
        """Rank eligible providers by congestion-game disutility C_i(j) in wei units."""
        scored = [
            (
                score_provider(
                    p.candidate,
                    alpha_urgency=alpha_urgency_wei_per_s,
                    gamma_risk=gamma_risk_wei,
                    estimated_units=estimated_units,
                ),
                p,
            )
            for p in providers
        ]
        scored.sort(key=lambda item: item[0])
        return scored

    def _sign_for_quote(self, base_url: str, quote: dict[str, Any]) -> CumulativeVoucher:
        tracker = self._channels.setdefault(base_url, ChannelTracker(channel_id=self.default_channel_id))
        unit_price = int(quote["unit_price_wei"])
        max_call_cost = unit_price * self.max_units_per_call
        if self.total_spent_wei + max_call_cost > self.budget_wei:
            raise BudgetExceededError(
                f"Provider {base_url} max_call_cost={max_call_cost} exceeds remaining budget "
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

    async def send_a2a_task(
        self,
        task_id: str,
        text: str,
        alpha_urgency_wei_per_s: float,
        gamma_risk_wei: float,
        estimated_units: float = 2.0,
        request_id: int = 1,
    ) -> tuple[str, dict[str, Any], MeteredReceipt]:
        """Discover, score, dispatch, and dynamically reroute an A2A tasks/send request.

        Returns `(selected_base_url, response_json, metered_receipt)`.
        """
        providers = await self.discover_providers()
        if not providers:
            raise NoEligibleProviderError("No A2A providers passed discovery and minimum stake filter")

        provider_map = {p.base_url: p for p in providers}
        payload = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tasks/send",
            "params": {
                "id": task_id,
                "message": {
                    "role": "user",
                    "parts": [{"type": "text", "text": text}],
                },
            },
        }

        for attempt in range(self.max_reroutes_per_task + 1):
            ranked = self.rank_providers(
                list(provider_map.values()),
                alpha_urgency_wei_per_s=alpha_urgency_wei_per_s,
                gamma_risk_wei=gamma_risk_wei,
                estimated_units=estimated_units,
            )

            # Pick best provider that fits remaining budget
            chosen: DiscoveredA2AProvider | None = None
            voucher: CumulativeVoucher | None = None
            for _, prov in ranked:
                try:
                    voucher = self._sign_for_quote(prov.base_url, prov.x_econ)
                    chosen = prov
                    break
                except BudgetExceededError:
                    continue

            if chosen is None or voucher is None:
                raise BudgetExceededError("All eligible A2A providers exceed remaining task budget")

            headers = {"X-PAYMENT": encode_payment_header(voucher)}
            _inject_trace_headers(headers)
            client = self._get_http_client(chosen.base_url)
            resp = await client.post(f"{chosen.base_url}/a2a", json=payload, headers=headers)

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
                        expected_provider=voucher.provider,
                        expected_client=self.address,
                        max_call_cost=voucher.max_call_cost,
                    )
                tracker = self._channels[chosen.base_url]
                tracker.cumulative_metered_wei += receipt.actual_cost
                self.total_spent_wei += receipt.actual_cost
                if self.audit_ledger is not None:
                    self.audit_ledger.append(
                        protocol="a2a",
                        endpoint=f"{chosen.base_url}/a2a",
                        agent_did=chosen.x_econ.get("agent_did"),
                        chain_id=int(chosen.x_econ["chain_id"]),
                        settlement_contract=str(chosen.x_econ["settlement_contract"]),
                        request_payload=payload,
                        response_payload=resp_json,
                        voucher=voucher,
                        receipt=receipt,
                    )
                return chosen.base_url, resp_json, receipt

            if resp.status_code == 402:
                if attempt >= self.max_reroutes_per_task:
                    raise CircuitBreakerTrippedError(
                        f"Exceeded max_reroutes_per_task={self.max_reroutes_per_task}"
                    )
                # Feedback loop: update chosen provider's live quote and re-score all providers
                updated_quote = resp.json()["x402"]
                chosen.x_econ = updated_quote
                chosen.candidate = ProviderCandidate(
                    provider_id=str(updated_quote["provider"]),
                    endpoint=chosen.base_url,
                    quoted_unit_price=float(updated_quote["unit_price_wei"]),
                    expected_latency_s=float(updated_quote.get("estimated_latency_s", 0.1)),
                    failure_risk=float(updated_quote.get("failure_risk", 0.01)),
                    staked_collateral=float(updated_quote.get("staked_collateral_wei", 0)),
                )
                continue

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
                        expected_provider=voucher.provider,
                        expected_client=self.address,
                        max_call_cost=voucher.max_call_cost,
                    )
                tracker = self._channels[chosen.base_url]
                tracker.cumulative_metered_wei += receipt.actual_cost
                self.total_spent_wei += receipt.actual_cost
                if self.audit_ledger is not None and err_json is not None:
                    self.audit_ledger.append(
                        protocol="a2a",
                        endpoint=f"{chosen.base_url}/a2a",
                        agent_did=chosen.x_econ.get("agent_did"),
                        chain_id=int(chosen.x_econ["chain_id"]),
                        settlement_contract=str(chosen.x_econ["settlement_contract"]),
                        request_payload=payload,
                        response_payload=err_json,
                        voucher=voucher,
                        receipt=receipt,
                    )

            resp.raise_for_status()

        raise CircuitBreakerTrippedError("Unreachable reroute loop exit")

"""Amortia Dynamic Pricing Sidecar (FastAPI reverse proxy for MCP & A2A)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager, nullcontext, suppress
from dataclasses import asdict, dataclass
from typing import Any, Literal

import httpx
from eth_account import Account
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from web3 import Web3

from amortia.core.audit import AuditLedger
from amortia.core.cloud import CloudControlPlaneClient
from amortia.core.cloud_auth import (
    AWSEventStreamDecoder,
    bedrock_converse_stream_event_to_openai_sse,
    bedrock_converse_to_openai,
    build_azure_openai_url,
    build_vertex_ai_url,
    openai_to_bedrock_converse,
    resolve_vertex_access_token,
    sign_aws_sigv4,
)
from amortia.core.identity import (
    BASE_SEPOLIA_ERC8004_REGISTRY,
    DEFAULT_ANVIL_ERC8004_REGISTRY,
    build_did_document,
    format_agent_did,
)
from amortia.core.metering import (
    DEFAULT_IMAGE_RATES_USD,
    DEFAULT_STT_USD_PER_MIN,
    DEFAULT_TTS_USD_PER_1M_CHARS,
    MeteringSchedule,
    UsageBreakdown,
    extract_upstream_cost_wei,
)
from amortia.core.policy import (
    LocalPolicyEngine,
    PolicyDecision,
    ProviderKind,
    UpstreamRoute,
    VirtualKeyBinding,
    join_upstream_url,
)
from amortia.core.pricing import (
    AsyncPriorityGate,
    EIP1559Controller,
    FixedPricingEngine,
    LatencyPIDController,
    PriceTier,
    PricingEngine,
    PriorityLane,
    PriorityLaneController,
    TieredPricingEngine,
    VirtualAMMPool,
    default_tiers_for_base_fee,
)
from amortia.core.schemas import (
    CumulativeVoucher,
    MeteredReceipt,
    MeteringMode,
    PricingMode,
    SLACommitment,
    TokenCumulativeVoucher,
)
from amortia.core.storage import (
    ChannelConflictError,
    ChannelLedgerRecord,
    PostgresVoucherStore,
    RedisVoucherStore,
    VoucherStore,
    create_voucher_store,
)
from amortia.core.vouchers import (
    decode_payment_header,
    encode_receipt_header,
    encode_sla_header,
    recover_token_voucher_signer,
    recover_voucher_signer,
    sign_metered_receipt,
    sign_sla_commitment,
)
from amortia.core.webhooks import WebhookAlert, WebhookDispatcher
from amortia.proxy.metrics import ProxyMetricsRegistry
from amortia.proxy.telemetry import ProxyTelemetry

ESCROW_SETTLE_ABI = [
    {
        "inputs": [
            {
                "components": [
                    {"name": "client", "type": "address"},
                    {"name": "provider", "type": "address"},
                    {"name": "channelId", "type": "uint256"},
                    {"name": "cumulativeAuthorized", "type": "uint256"},
                    {"name": "maxCallCost", "type": "uint256"},
                    {"name": "nonce", "type": "uint64"},
                    {"name": "expiry", "type": "uint64"},
                ],
                "name": "vouchers",
                "type": "tuple[]",
            },
            {"name": "actualTotals", "type": "uint256[]"},
            {"name": "signatures", "type": "bytes[]"},
        ],
        "name": "settleBatch",
        "outputs": [{"name": "totalSettledDelta", "type": "uint256"}],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "inputs": [
            {
                "components": [
                    {"name": "client", "type": "address"},
                    {"name": "provider", "type": "address"},
                    {"name": "token", "type": "address"},
                    {"name": "channelId", "type": "uint256"},
                    {"name": "cumulativeAuthorized", "type": "uint256"},
                    {"name": "maxCallCost", "type": "uint256"},
                    {"name": "nonce", "type": "uint64"},
                    {"name": "expiry", "type": "uint64"},
                ],
                "name": "vouchers",
                "type": "tuple[]",
            },
            {"name": "actualTotals", "type": "uint256[]"},
            {"name": "signatures", "type": "bytes[]"},
        ],
        "name": "settleBatchToken",
        "outputs": [{"name": "totalSettledDelta", "type": "uint256"}],
        "stateMutability": "nonpayable",
        "type": "function",
    },
]


@dataclass
class ChannelLedgerEntry:
    latest_voucher: CumulativeVoucher
    cumulative_metered_wei: int = 0
    last_settled_wei: int = 0


class EconProxyState:
    def __init__(
        self,
        upstream_url: str,
        provider_private_key: str,
        settlement_contract: str,
        chain_id: int,
        pricing_mode: PricingMode = "eip1559",
        initial_unit_price_wei: int = 10**14,  # 0.0001 ETH in local Anvil test units
        target_utilization: float | None = None,
        max_capacity: float = 4.0,
        epoch_calls_window: int = 2,
        quote_ttl_seconds: int = 300,
        rpc_url: str | None = None,
        erc8004_agent_id: int = 1,
        erc8004_registry: str | None = None,
        estimated_latency_s: float = 0.05,
        staked_collateral_wei: int = 10**18,
        failure_risk: float = 0.01,
        token_usd_price: float = 1.0,
        sla_contract: str | None = None,
        sla_deadline_seconds: int = 5,
        storage_url: str | None = None,
        voucher_store: VoucherStore | None = None,
        settlement_token: str | None = None,
        cloud_client: CloudControlPlaneClient | None = None,
        pricing_engine: PricingEngine | None = None,
        tiers: list[PriceTier] | str | list[dict[str, Any]] | None = None,
        tier_scope: Literal["per_client", "global"] = "per_client",
        metering_mode: MeteringMode = "legacy_output",
        metering_schedule: MeteringSchedule | None = None,
        tool_multipliers: dict[str, float] | None = None,
        tool_fixed_prices: dict[str, int] | None = None,
        input_token_weight: float = 1.0,
        output_token_weight: float = 4.0,
        cached_token_weight: float = 0.25,
        tokens_per_unit: int = 1000,
        target_latency_ms: float = 250.0,
        pid_kp: float = 0.14,
        pid_ki: float = 0.0,
        pid_kd: float = 0.28,
        pid_window: int = 20,
        pid_epoch_seconds: float = 0.0,
        pid_idle_decay: float = 0.15,
        pid_headroom: float = 1.0,
        cost_plus_margin: float = 0.20,
        usd_to_wei_rate: float = 1_000_000.0,
        cost_plus_floor_wei: int = 0,
        model_rates_usd_per_1m: dict[str, tuple[float, float]] | None = None,
        priority_lanes: dict[str, PriorityLane] | str | None = None,
        default_priority_lane: str = "standard",
        max_concurrent: int | None = None,
        outcome_deadline_ms: float | None = None,
        outcome_failure_floor_wei: int = 0,
        outcome_required_keys: list[str] | None = None,
        upstream_timeout_s: float = 30.0,
        amm_slot_units: float = 1.0,
        amm_lease_ttl_s: float = 60.0,
        audit_sink_url: str | None = None,
        audit_ledger: AuditLedger | None = None,
        policy_file: str | None = None,
        policy_engine: LocalPolicyEngine | None = None,
        openai_allow_policy_only: bool | None = None,
        admin_token: str | None = None,
        audit_hash_only: bool = False,
        webhook_dispatcher: WebhookDispatcher | None = None,
    ) -> None:
        self.upstream_url = upstream_url.rstrip("/")
        self.provider_private_key = provider_private_key
        self.provider_address = Account.from_key(provider_private_key).address
        self.settlement_contract = Web3.to_checksum_address(settlement_contract)
        self.settlement_token = (
            Web3.to_checksum_address(settlement_token)
            if settlement_token and settlement_token.lower() not in ("native", "eth", "none")
            else None
        )
        self.chain_id = chain_id
        self.pricing_mode: PricingMode = pricing_engine.mode if pricing_engine is not None else pricing_mode
        self.quote_ttl_seconds = quote_ttl_seconds
        self.rpc_url = rpc_url
        self.erc8004_agent_id = erc8004_agent_id
        default_registry = (
            BASE_SEPOLIA_ERC8004_REGISTRY if chain_id == 84532 else DEFAULT_ANVIL_ERC8004_REGISTRY
        )
        self.erc8004_registry = Web3.to_checksum_address(erc8004_registry or default_registry)
        self.agent_did = format_agent_did(self.chain_id, self.erc8004_registry, self.erc8004_agent_id)
        self.estimated_latency_s = estimated_latency_s
        self.staked_collateral_wei = staked_collateral_wei
        self.failure_risk = failure_risk
        self.token_usd_price = token_usd_price
        self.sla_contract = Web3.to_checksum_address(sla_contract) if sla_contract else None
        self.sla_deadline_seconds = sla_deadline_seconds

        self.epoch_calls_window = max(1, epoch_calls_window)
        self.calls_in_current_epoch = 0
        eff_target = target_utilization if target_utilization is not None else 0.5 * max_capacity
        self.eip1559 = EIP1559Controller(
            base_fee=float(max(1, initial_unit_price_wei)),
            target_utilization=eff_target,
            max_capacity=max_capacity,
            min_fee=float(max(1, initial_unit_price_wei // 100)),
        )
        self.amm = VirtualAMMPool(
            capacity_reserve=max_capacity * 10.0,
            virtual_usd_reserve=float(max(1, initial_unit_price_wei)) * max_capacity * 10.0,
        )
        if pricing_engine is not None:
            self.pricing_engine: PricingEngine = pricing_engine
        elif pricing_mode == "fixed":
            self.pricing_engine = FixedPricingEngine(base_fee=float(initial_unit_price_wei))
        elif pricing_mode == "tiered":
            eff_tiers = tiers if tiers is not None else default_tiers_for_base_fee(float(initial_unit_price_wei))
            self.pricing_engine = TieredPricingEngine(eff_tiers, scope=tier_scope)
        elif pricing_mode == "amm":
            self.pricing_engine = self.amm
        elif pricing_mode == "eip1559":
            self.pricing_engine = self.eip1559
        elif pricing_mode == "latency_pid":
            self.pricing_engine = LatencyPIDController(
                base_fee=float(max(1, initial_unit_price_wei)),
                target_latency_ms=target_latency_ms,
                kp=pid_kp,
                ki=pid_ki,
                kd=pid_kd,
                window_size=pid_window,
                epoch_seconds=pid_epoch_seconds,
                idle_decay_frac=pid_idle_decay,
                headroom_ratio=pid_headroom,
            )
        elif pricing_mode == "priority_lanes":
            self.pricing_engine = PriorityLaneController(
                self.eip1559,
                lanes=priority_lanes,
                default_lane=default_priority_lane,
            )
        else:
            raise ValueError(f"Unsupported pricing_mode: {pricing_mode!r}")

        self.priority_gate: AsyncPriorityGate | None = (
            AsyncPriorityGate(max_concurrent) if max_concurrent is not None and max_concurrent > 0 else None
        )
        self.upstream_timeout_s = max(0.05, float(upstream_timeout_s))
        self.amm_slot_units = max(1e-6, float(amm_slot_units))
        self.amm_lease_ttl_s = max(1.0, float(amm_lease_ttl_s))
        self._amm_pool_key = f"{self.provider_address}:{self.chain_id}"

        self.metering: MeteringSchedule = (
            metering_schedule
            if metering_schedule is not None
            else MeteringSchedule(
                mode=metering_mode,
                tool_multipliers=dict(tool_multipliers or {}),
                tool_fixed_prices=dict(tool_fixed_prices or {}),
                input_token_weight=input_token_weight,
                output_token_weight=output_token_weight,
                cached_token_weight=cached_token_weight,
                tokens_per_unit=tokens_per_unit,
                cost_plus_margin=cost_plus_margin,
                usd_to_wei_rate=usd_to_wei_rate,
                cost_plus_floor_wei=cost_plus_floor_wei,
                model_rates_usd_per_1m=dict(model_rates_usd_per_1m or {}),
                outcome_deadline_ms=outcome_deadline_ms,
                outcome_failure_floor_wei=outcome_failure_floor_wei,
                outcome_required_keys=list(outcome_required_keys or []),
            )
        )
        self.store: VoucherStore = (
            voucher_store if voucher_store is not None else create_voucher_store(storage_url)
        )
        self._owns_store: bool = voucher_store is None
        self._lease_lock = threading.RLock()
        self._active_amm_leases: set[str] = set()
        self.draining: bool = False
        self.channels: dict[tuple[str, int], ChannelLedgerEntry] = {}
        self.metrics = ProxyMetricsRegistry()
        self.cloud_client: CloudControlPlaneClient | None = (
            cloud_client if cloud_client is not None else CloudControlPlaneClient.from_env()
        )
        self.audit_ledger: AuditLedger | None = (
            audit_ledger
            if audit_ledger is not None
            else (AuditLedger(audit_sink_url) if audit_sink_url else None)
        )
        self.policy_engine: LocalPolicyEngine | None = (
            policy_engine
            if policy_engine is not None
            else (LocalPolicyEngine(policy_path=policy_file) if policy_file else None)
        )
        if self.policy_engine is not None and not self.policy_engine.is_distributed:
            if isinstance(self.store, RedisVoucherStore):
                self.policy_engine.attach_redis(
                    self.store._client, key_prefix=self.store.key_prefix
                )
            elif isinstance(self.store, PostgresVoucherStore):
                self.policy_engine.attach_postgres(self.store)
        self.admin_token: str | None = (
            admin_token.strip()
            if admin_token and admin_token.strip()
            else (os.environ.get("AMORTIA_ADMIN_TOKEN", "").strip() or None)
        )
        self.audit_hash_only: bool = bool(audit_hash_only)
        self.webhook_dispatcher: WebhookDispatcher = (
            webhook_dispatcher if webhook_dispatcher is not None else WebhookDispatcher()
        )
        self.openai_allow_policy_only: bool = (
            bool(openai_allow_policy_only)
            if openai_allow_policy_only is not None
            else (self.policy_engine is not None)
        )
        self._hydrate_channels_from_store()

    def effective_admin_token(self) -> str | None:
        """Return the active admin bearer token (CLI/env overrides ``amortia.yaml``)."""
        if self.admin_token:
            return self.admin_token
        if self.policy_engine is not None:
            self.policy_engine.reload_if_changed()
            return self.policy_engine.config.resolve_admin_token()
        return None

    def is_audit_hash_only(self) -> bool:
        """Return True when GDPR/FADP hash-only audit redaction is enabled."""
        if self.audit_hash_only:
            return True
        if self.policy_engine is not None:
            return self.policy_engine.config.audit_hash_only
        return False

    def estimate_call_usd(
        self,
        *,
        raw_amount_wei: int = 0,
        metered_units: float = 1.0,
        model: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
        cached_tokens: int = 0,
    ) -> float:
        """Estimate USD cost for local policy budget enforcement (supports model rates, cached discount, USDC)."""
        if model:
            if input_tokens > 0 or output_tokens > 0:
                usage_obj = UsageBreakdown(
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cached_tokens=cached_tokens,
                )
                model_wei = extract_upstream_cost_wei(
                    resp_json={
                        "model": model,
                        "usage": {"prompt_tokens": input_tokens, "completion_tokens": output_tokens},
                    },
                    upstream_headers={},
                    usage=usage_obj,
                    usd_to_wei_rate=self.metering.usd_to_wei_rate,
                    model_rates_usd_per_1m=self.metering.model_rates_usd_per_1m,
                )
                if model_wei is not None and self.metering.usd_to_wei_rate > 0:
                    return float(model_wei) / float(self.metering.usd_to_wei_rate)
            else:
                # Pre-call LLM check with no explicit max_tokens: check existing spend against budget;
                # exact USD cost is metered post-call from upstream provider token usage.
                return 0.0
        if self.settlement_token is not None and raw_amount_wei > 0:
            return float(raw_amount_wei) / 1_000_000.0
        if self.cloud_client is not None:
            return self.cloud_client.estimate_usd(
                metered_units=metered_units,
                raw_amount=raw_amount_wei,
                is_usdc_token=self.settlement_token is not None,
            )
        if self.metering.usd_to_wei_rate > 0 and raw_amount_wei > 0:
            return float(raw_amount_wei) / float(self.metering.usd_to_wei_rate)
        return max(0.0, float(metered_units) * 0.01)

    def graceful_shutdown(self) -> dict[str, Any]:
        """Drain active distributed AMM leases, flush WORM/Parquet audit buffers, and close owned store.

        Invoked automatically on FastAPI lifespan shutdown (``SIGTERM`` / ``SIGINT``) so
        Kubernetes rolling updates release shared capacity immediately without waiting for lease TTL.
        """
        self.draining = True
        released_leases = 0
        with self._lease_lock:
            active = list(self._active_amm_leases)
            self._active_amm_leases.clear()
        if active and self.store.supports_shared_amm:
            for lid in active:
                with suppress(Exception):
                    after_n = self.store.release_amm_slot(self._amm_pool_key, lid)
                    if isinstance(self.pricing_engine, VirtualAMMPool):
                        self.pricing_engine.set_external_in_flight(after_n)
                    released_leases += 1

        flushed_segments: list[str] = []
        if self.audit_ledger is not None:
            flushed_segments = self.audit_ledger.flush()
            self.audit_ledger.close()

        if self._owns_store:
            with suppress(Exception):
                self.store.close()

        return {
            "draining": True,
            "released_amm_leases": released_leases,
            "flushed_audit_segments": flushed_segments,
        }

    def _hydrate_channels_from_store(self) -> None:
        """Reload persisted channel voucher records on process startup."""
        for rec in self.store.list_all():
            self.channels[rec.key] = ChannelLedgerEntry(
                latest_voucher=rec.latest_voucher,
                cumulative_metered_wei=rec.cumulative_metered_wei,
                last_settled_wei=rec.last_settled_wei,
            )

    def save_channel_entry(
        self, chan_key: tuple[str, int], entry: ChannelLedgerEntry
    ) -> None:
        """Update in-memory channel cache and persist durably to the configured VoucherStore."""
        self.channels[chan_key] = entry
        self.store.upsert(
            ChannelLedgerRecord(
                latest_voucher=entry.latest_voucher,
                cumulative_metered_wei=entry.cumulative_metered_wei,
                last_settled_wei=entry.last_settled_wei,
                token_address=self.settlement_token or "",
                updated_at=int(time.time()),
            )
        )

    def mark_channel_settled(self, chan_key: tuple[str, int], settled_wei: int) -> None:
        """Advance last_settled_wei in both cache and durable VoucherStore."""
        entry = self.channels.get(chan_key)
        if entry is not None:
            entry.last_settled_wei = max(entry.last_settled_wei, int(settled_wei))
        self.store.mark_settled(chan_key[0], chan_key[1], int(settled_wei))

    async def get_channel_entry(self, chan_key: tuple[str, int]) -> ChannelLedgerEntry | None:
        """Fetch channel ledger entry (live store read when distributed, local cache otherwise)."""
        if self.store.is_distributed:
            rec = await self.store.async_get(chan_key[0], chan_key[1])
            if rec is None:
                return None
            entry = ChannelLedgerEntry(
                latest_voucher=rec.latest_voucher,
                cumulative_metered_wei=rec.cumulative_metered_wei,
                last_settled_wei=rec.last_settled_wei,
            )
            self.channels[chan_key] = entry
            return entry
        return self.channels.get(chan_key)

    async def commit_channel_call(
        self,
        chan_key: tuple[str, int],
        voucher: CumulativeVoucher,
        actual_cost_wei: int,
        existing: ChannelLedgerEntry | None,
    ) -> ChannelLedgerEntry:
        """Commit a metered call atomically (server-side CAS when distributed, local upsert otherwise)."""
        if self.store.is_distributed:
            rec = await self.store.async_commit_call(
                voucher,
                actual_cost_wei,
                token_address=self.settlement_token or "",
            )
            entry = ChannelLedgerEntry(
                latest_voucher=rec.latest_voucher,
                cumulative_metered_wei=rec.cumulative_metered_wei,
                last_settled_wei=rec.last_settled_wei,
            )
            self.channels[chan_key] = entry
            return entry

        prev_metered = existing.cumulative_metered_wei if existing else 0
        entry = ChannelLedgerEntry(
            latest_voucher=voucher,
            cumulative_metered_wei=prev_metered + int(actual_cost_wei),
            last_settled_wei=existing.last_settled_wei if existing else 0,
        )
        self.save_channel_entry(chan_key, entry)
        return entry

    def base_unit_price_wei(
        self,
        *,
        client_id: str | None = None,
        priority_lane: str | None = None,
    ) -> int:
        if isinstance(self.pricing_engine, VirtualAMMPool) and self.store.supports_shared_amm:
            cluster_in_flight = self.store.get_amm_in_flight(self._amm_pool_key)
            self.pricing_engine.set_external_in_flight(cluster_in_flight)
        if isinstance(self.pricing_engine, PriorityLaneController):
            raw = self.pricing_engine.quote_unit_price(
                token_usd_price=self.token_usd_price,
                client_id=client_id,
                priority_lane=priority_lane,
            )
        else:
            raw = self.pricing_engine.quote_unit_price(
                token_usd_price=self.token_usd_price,
                client_id=client_id,
            )
        if raw <= 0:
            return 0
        return max(1, round(raw))

    def current_min_tip_wei(self, *, priority_lane: str | None = None) -> int:
        if isinstance(self.pricing_engine, PriorityLaneController):
            _, tip, _ = self.pricing_engine.quote_lane(
                priority_lane,
                token_usd_price=self.token_usd_price,
            )
            return max(0, round(tip))
        return 0

    def current_unit_price_wei(
        self,
        *,
        client_id: str | None = None,
        tool_name: str = "",
        priority_lane: str | None = None,
    ) -> int:
        base = self.base_unit_price_wei(client_id=client_id, priority_lane=priority_lane)
        return self.metering.effective_unit_price_wei(base, tool_name)

    def amm_capacity_slot(self, units: float | None = None) -> Any:
        """Return a context manager that reserves & replenishes in-flight VirtualAMMPool capacity.

        When backed by a shared coordinator (e.g. :class:`RedisVoucherStore`), acquires and
        releases a TTL-leased cluster slot so all stateless HPA replicas quote the identical
        Little's-Law curve and crashed pods cannot leak slots.
        """
        if isinstance(self.pricing_engine, VirtualAMMPool):
            slot_units = self.amm_slot_units if units is None else units
            if self.store.supports_shared_amm:
                pool = self.pricing_engine
                store = self.store
                pool_key = self._amm_pool_key
                ttl_s = self.amm_lease_ttl_s

                @contextmanager
                def _distributed_slot() -> Iterator[float]:
                    lease_id, cluster_n = store.acquire_amm_slot(
                        pool_key,
                        slot_units,
                        lease_ttl_s=ttl_s,
                    )
                    with self._lease_lock:
                        self._active_amm_leases.add(lease_id)
                    spot = pool.set_external_in_flight(cluster_n)
                    try:
                        yield spot
                    finally:
                        with self._lease_lock:
                            still_active = lease_id in self._active_amm_leases
                            self._active_amm_leases.discard(lease_id)
                        if still_active:
                            after_n = store.release_amm_slot(pool_key, lease_id)
                            pool.set_external_in_flight(after_n)

                return _distributed_slot()
            return self.pricing_engine.hold_capacity(slot_units)
        return nullcontext(None)

    def build_x_econ_metadata(
        self,
        *,
        client_id: str | None = None,
        tool_name: str = "",
        priority_lane: str | None = None,
    ) -> dict[str, Any]:
        now = int(time.time())
        base_price = self.base_unit_price_wei(client_id=client_id, priority_lane=priority_lane)
        eff_price = self.metering.effective_unit_price_wei(base_price, tool_name)
        min_tip = self.current_min_tip_wei(priority_lane=priority_lane)
        meta: dict[str, Any] = {
            "protocol": "x402-dynamic-v1",
            "pricing_mode": self.pricing_mode,
            "metering_mode": self.metering.mode,
            "provider": self.provider_address,
            "base_unit_price_wei": base_price,
            "unit_price_wei": eff_price,
            "min_tip_wei": min_tip,
            "utilization": float(self.calls_in_current_epoch),
            "estimated_latency_s": round(self.estimated_latency_s, 6),
            "epoch": self.eip1559.epoch,
            "expires_at": now + self.quote_ttl_seconds,
            "settlement_contract": self.settlement_contract,
            "settlement_token": self.settlement_token or "native",
            "chain_id": self.chain_id,
            "erc8004_agent_id": self.erc8004_agent_id,
            "erc8004_registry": self.erc8004_registry,
            "agent_did": self.agent_did,
            "staked_collateral_wei": self.staked_collateral_wei,
            "failure_risk": self.failure_risk,
            "token_usd_price": self.token_usd_price,
        }
        if tool_name:
            meta["tool_name"] = tool_name
        metering_meta = self.metering.metadata()
        for k in ("tool_multipliers", "tool_fixed_prices", "token_rates", "cost_plus", "outcome"):
            if k in metering_meta:
                meta[k] = metering_meta[k]
        if self.pricing_mode == "tiered":
            meta["tier_info"] = self.pricing_engine.metadata(client_id=client_id)
        elif self.pricing_mode == "latency_pid":
            meta["pid_info"] = self.pricing_engine.metadata(client_id=client_id)
        elif isinstance(self.pricing_engine, VirtualAMMPool):
            meta["amm_info"] = self.pricing_engine.metadata(client_id=client_id)
        elif isinstance(self.pricing_engine, PriorityLaneController):
            lane = self.pricing_engine.resolve_lane(priority_lane)
            meta["priority_lane"] = lane.name
            meta["priority_lanes"] = self.pricing_engine.metadata(
                client_id=client_id,
                token_usd_price=self.token_usd_price,
            )
        return meta

    def build_402_payload(
        self,
        reason: str,
        *,
        client_id: str | None = None,
        tool_name: str = "",
        priority_lane: str | None = None,
    ) -> dict[str, Any]:
        return {
            "error": "payment_required",
            "reason": reason,
            "x402": self.build_x_econ_metadata(
                client_id=client_id,
                tool_name=tool_name,
                priority_lane=priority_lane,
            ),
        }

    def record_call_utilization(
        self,
        units_used: float,
        observed_latency_s: float,
        *,
        client_id: str | None = None,
    ) -> None:
        # EWMA latency estimate exposed in Agent Card / x402 quotes
        self.estimated_latency_s = 0.7 * self.estimated_latency_s + 0.3 * observed_latency_s
        self.calls_in_current_epoch += 1
        self.pricing_engine.record_usage(
            units_used=units_used,
            observed_latency_s=observed_latency_s,
            client_id=client_id,
        )
        if self.calls_in_current_epoch >= self.epoch_calls_window:
            if self.pricing_mode in ("eip1559", "priority_lanes"):
                self.eip1559.step_epoch(float(self.calls_in_current_epoch) * 2.0)
            self.calls_in_current_epoch = 0


def _extract_output_tokens(resp_json: dict[str, Any]) -> int:
    """Extract metered output tokens from MCP (result.meta/usage) or A2A (result.metadata/usage)."""
    result = resp_json.get("result") or {}
    for key in ("meta", "metadata", "usage"):
        block = result.get(key)
        if isinstance(block, dict) and "output_tokens" in block:
            return int(block["output_tokens"])
    return 10


def _extract_sse_chunk_tokens(chunk_text: str) -> tuple[int, int | None]:
    """Return (estimated_tokens_in_chunk, explicit_total_output_tokens_if_reported)."""
    est = 0
    explicit_total: int | None = None
    for raw_line in chunk_text.splitlines():
        line = raw_line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except Exception:  # noqa: BLE001
            est += max(1, len(payload.split()))
            continue
        if isinstance(obj, dict):
            for key in ("usage", "meta", "metadata"):
                block = obj.get(key)
                if isinstance(block, dict) and "output_tokens" in block:
                    explicit_total = int(block["output_tokens"])
            result = obj.get("result")
            if isinstance(result, dict):
                for key in ("usage", "meta", "metadata"):
                    block = result.get(key)
                    if isinstance(block, dict) and "output_tokens" in block:
                        explicit_total = int(block["output_tokens"])
            text_val = obj.get("delta") or obj.get("text") or obj.get("content")
            if isinstance(text_val, str) and text_val.strip():
                est += max(1, len(text_val.split()))
            else:
                est += 1
        else:
            est += 1
    return est, explicit_total


def create_proxy_app(
    state: EconProxyState,
    upstream_transport: httpx.AsyncBaseTransport | None = None,
    telemetry: ProxyTelemetry | None = None,
) -> FastAPI:
    _pool_loop_id: int | None = None
    _pooled_upstream: httpx.AsyncClient | None = None
    _stream_upstream: httpx.AsyncClient | None = None

    def _get_upstream_client(*, streaming: bool = False) -> httpx.AsyncClient:
        nonlocal _pool_loop_id, _pooled_upstream, _stream_upstream
        loop_id = id(asyncio.get_running_loop())
        if _pool_loop_id != loop_id:
            _pool_loop_id = loop_id
            _pooled_upstream = None
            _stream_upstream = None
        if streaming:
            if _stream_upstream is None or _stream_upstream.is_closed:
                kwargs: dict[str, Any] = {"timeout": None}
                if upstream_transport is not None:
                    kwargs["transport"] = upstream_transport
                else:
                    kwargs["limits"] = httpx.Limits(
                        max_connections=256, max_keepalive_connections=128
                    )
                _stream_upstream = httpx.AsyncClient(**kwargs)
            return _stream_upstream
        if _pooled_upstream is None or _pooled_upstream.is_closed:
            kwargs = {"timeout": state.upstream_timeout_s}
            if upstream_transport is not None:
                kwargs["transport"] = upstream_transport
            else:
                kwargs["limits"] = httpx.Limits(
                    max_connections=256, max_keepalive_connections=128
                )
            _pooled_upstream = httpx.AsyncClient(**kwargs)
        return _pooled_upstream

    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if _pooled_upstream is not None and not _pooled_upstream.is_closed:
                await _pooled_upstream.aclose()
            if _stream_upstream is not None and not _stream_upstream.is_closed:
                await _stream_upstream.aclose()
            state.graceful_shutdown()

    app = FastAPI(title="Amortia Dynamic Pricing Sidecar", lifespan=_lifespan)
    obs = telemetry or ProxyTelemetry()
    app.state.telemetry = obs

    def _record_policy_usage(
        agent_id: str,
        *,
        actual_usd: float,
        actual_tokens: int,
    ) -> None:
        if state.policy_engine is None:
            return
        state.policy_engine.record_usage(
            agent_id, actual_usd=actual_usd, actual_tokens=actual_tokens
        )
        alerts = state.policy_engine.evaluate_threshold_alerts(agent_id)
        if alerts:
            state.webhook_dispatcher.fire_and_forget(state.policy_engine.config.webhooks, alerts)

    def _extract_attribution(
        request: Request,
        *,
        key_binding: VirtualKeyBinding | None = None,
        body_user: str | None = None,
    ) -> dict[str, str]:
        """Extract per-session / per-tenant / W3C traceparent attribution headers for FinOps chargeback."""
        attr: dict[str, str] = {}
        session_id = (
            request.headers.get("X-Amortia-Session-Id")
            or request.headers.get("Mcp-Session-Id")
            or ""
        ).strip()
        if session_id:
            attr["session_id"] = session_id
        user_id = (request.headers.get("X-Amortia-User-Id") or body_user or "").strip()
        if user_id:
            attr["user_id"] = user_id
        trace_id = (request.headers.get("X-Amortia-Trace-Id") or "").strip()
        if not trace_id:
            tp = (request.headers.get("traceparent") or "").strip()
            parts = tp.split("-")
            if len(parts) >= 2 and len(parts[1]) == 32:
                trace_id = parts[1]
        if trace_id:
            attr["trace_id"] = trace_id
        team = (
            key_binding.team
            if key_binding is not None and key_binding.team
            else (request.headers.get("X-Amortia-Team") or "").strip()
        )
        if team:
            attr["team"] = team
        cost_center = (
            key_binding.cost_center
            if key_binding is not None and key_binding.cost_center
            else (request.headers.get("X-Amortia-Cost-Center") or "").strip()
        )
        if cost_center:
            attr["cost_center"] = cost_center
        return attr

    def _apply_attribution_headers(headers: dict[str, str], attribution: dict[str, str]) -> None:
        if attribution.get("session_id"):
            headers["X-Amortia-Session-Id"] = attribution["session_id"]
        if attribution.get("user_id"):
            headers["X-Amortia-User-Id"] = attribution["user_id"]
        if attribution.get("trace_id"):
            headers["X-Amortia-Trace-Id"] = attribution["trace_id"]

    def _policy_block_response(decision: PolicyDecision) -> JSONResponse:
        if state.policy_engine is not None and state.policy_engine.config.webhooks:
            ev: str | None = None
            sev: Literal["info", "warning", "critical"] = "critical"
            if decision.decision in ("BLOCK_KILL_SWITCH", "BLOCK_GLOBAL_KILL_SWITCH"):
                ev = "kill_switch"
            elif decision.decision in (
                "BLOCK_HOURLY_BUDGET",
                "BLOCK_DAILY_BUDGET",
                "BLOCK_TOKEN_BUDGET",
            ):
                ev = "budget_exceeded"
            if ev is not None:
                state.webhook_dispatcher.fire_and_forget(
                    state.policy_engine.config.webhooks,
                    [
                        WebhookAlert(
                            event=ev,
                            agent_id=decision.agent_id,
                            severity=sev,
                            summary=f"Agent {decision.agent_id!r} blocked ({decision.decision})",
                            reason=decision.reason,
                            decision=decision.decision,
                        )
                    ],
                )
        headers: dict[str, str] = {
            "X-Amortia-Decision": decision.decision,
            "X-Amortia-Agent-Id": decision.agent_id,
            "X-Amortia-Reason": decision.reason,
        }
        if decision.remaining_day_usd is not None:
            headers["X-Amortia-Remaining-Day-Usd"] = f"{decision.remaining_day_usd:.6f}"
        if decision.remaining_hour_usd is not None:
            headers["X-Amortia-Remaining-Hour-Usd"] = f"{decision.remaining_hour_usd:.6f}"
        if decision.http_status == 429:
            headers["Retry-After"] = "60"
        return JSONResponse(
            status_code=decision.http_status,
            content={
                "error": "amortia_policy_blocked",
                "decision": decision.decision,
                "reason": decision.reason,
                "agent_id": decision.agent_id,
            },
            headers=headers,
        )

    async def _proxy_paid_jsonrpc(request: Request, upstream_path: str) -> Response:
        req_t0 = time.perf_counter()
        body: dict[str, Any] = await request.json()
        method = str(body.get("method", ""))
        params = body.get("params") or {}
        tool_name = str(params.get("name", "")) if upstream_path == "/mcp" else str(params.get("id", ""))
        priority_lane = request.headers.get("X-Amortia-Priority") or None
        parent_ctx = obs.extract_context(request.headers)
        span_name = "amortia.proxy.mcp.tools_call" if upstream_path == "/mcp" else "amortia.proxy.a2a.tasks_send"
        span_type = "TOOL" if upstream_path == "/mcp" else "AGENT"

        def _reject_402(
            root_span: Any,
            verify_span: Any,
            reason: str,
            *,
            client_id: str | None = None,
        ) -> JSONResponse:
            eff_price = state.current_unit_price_wei(
                client_id=client_id,
                tool_name=tool_name,
                priority_lane=priority_lane,
            )
            state.metrics.record_request(upstream_path, method, 402, "402_rejected")
            verify_span.set_attribute("econ.x402.result", "402_rejected")
            verify_span.set_attribute("econ.x402.reason", reason)
            root_span.set_attribute("http.status_code", 402)
            root_span.set_attribute("econ.x402.reason", reason)
            obs.log_event(
                "x402_quote_issued",
                path=upstream_path,
                method=method,
                tool=tool_name or None,
                status_code=402,
                reason=reason,
                pricing_mode=state.pricing_mode,
                metering_mode=state.metering.mode,
                unit_price_wei=eff_price,
                epoch=state.eip1559.epoch,
            )
            return JSONResponse(
                status_code=402,
                content=state.build_402_payload(
                    reason,
                    client_id=client_id,
                    tool_name=tool_name,
                    priority_lane=priority_lane,
                ),
            )

        with obs.start_span(
            span_name,
            context=parent_ctx,
            attributes={
                "mlflow.spanType": span_type,
                "econ.protocol": "x402-dynamic-v1",
                "econ.path": upstream_path,
                "econ.method": method,
                "econ.tool": tool_name or None,
                "econ.pricing_mode": state.pricing_mode,
                "econ.chain_id": state.chain_id,
                "econ.provider": state.provider_address,
                "econ.agent_did": state.agent_did,
            },
        ) as root_span:
            with obs.start_span("amortia.proxy.x402.verify") as verify_span:
                payment_hdr = request.headers.get("X-PAYMENT")
                if not payment_hdr:
                    return _reject_402(root_span, verify_span, "missing X-PAYMENT header")

                try:
                    voucher = decode_payment_header(payment_hdr)
                except Exception as exc:  # noqa: BLE001
                    return _reject_402(root_span, verify_span, f"malformed voucher: {exc}")

                now = int(time.time())
                if voucher.expiry < now:
                    return _reject_402(root_span, verify_span, "voucher expired")
                if Web3.to_checksum_address(voucher.provider) != state.provider_address:
                    return _reject_402(root_span, verify_span, "provider mismatch")

                if state.settlement_token:
                    token_voucher = TokenCumulativeVoucher(
                        client=voucher.client,
                        provider=voucher.provider,
                        token=state.settlement_token,
                        channel_id=voucher.channel_id,
                        cumulative_authorized=voucher.cumulative_authorized,
                        max_call_cost=voucher.max_call_cost,
                        nonce=voucher.nonce,
                        expiry=voucher.expiry,
                        signature=voucher.signature,
                    )
                    recovered = recover_token_voucher_signer(
                        token_voucher, state.chain_id, state.settlement_contract
                    )
                else:
                    recovered = recover_voucher_signer(
                        voucher, state.chain_id, state.settlement_contract
                    )
                client_addr = Web3.to_checksum_address(voucher.client)
                if Web3.to_checksum_address(recovered) != client_addr:
                    return _reject_402(root_span, verify_span, "invalid EIP-712 signature")

                base_unit_price = state.base_unit_price_wei(
                    client_id=client_addr,
                    priority_lane=priority_lane,
                )
                unit_price = state.metering.effective_unit_price_wei(base_unit_price, tool_name)
                if voucher.max_call_cost < unit_price:
                    return _reject_402(
                        root_span,
                        verify_span,
                        "max_call_cost below current dynamic unit price",
                        client_id=client_addr,
                    )

                chan_key = (client_addr, voucher.channel_id)
                existing = await state.get_channel_entry(chan_key)
                if (
                    state.store.is_distributed
                    and existing is not None
                    and voucher.nonce <= existing.latest_voucher.nonce
                ):
                    return _reject_402(
                        root_span,
                        verify_span,
                        "stale voucher nonce",
                        client_id=client_addr,
                    )
                prev_metered = existing.cumulative_metered_wei if existing else 0
                if voucher.cumulative_authorized < prev_metered + voucher.max_call_cost:
                    return _reject_402(
                        root_span,
                        verify_span,
                        "insufficient cumulative authorization",
                        client_id=client_addr,
                    )

                verify_span.set_attributes(
                    {
                        "econ.x402.result": "ok",
                        "econ.client": chan_key[0],
                        "econ.channel_id": voucher.channel_id,
                        "econ.nonce": voucher.nonce,
                        "econ.unit_price_wei": unit_price,
                    }
                )

            # Optional local declarative policy firewall (amortia.yaml)
            cloud_agent_id = request.headers.get("X-Agent-Id") or None
            if state.policy_engine is not None:
                est_policy_usd = state.estimate_call_usd(
                    raw_amount_wei=voucher.max_call_cost,
                    metered_units=max(1.0, voucher.max_call_cost / max(1, unit_price)),
                )
                local_dec = state.policy_engine.authorize(
                    cloud_agent_id or client_addr,
                    tool_name=tool_name,
                    estimated_usd=est_policy_usd,
                )
                if not local_dec.allowed:
                    state.metrics.record_request(
                        upstream_path, method, local_dec.http_status, local_dec.decision.lower()
                    )
                    return _policy_block_response(local_dec)

            # Optional Amortia Cloud Spend Firewall & Global Kill-Switch pre-call check
            if state.cloud_client is not None:
                est_usd = state.cloud_client.estimate_usd(
                    metered_units=max(1.0, voucher.max_call_cost / max(1, unit_price)),
                    raw_amount=voucher.max_call_cost,
                    is_usdc_token=state.settlement_token is not None,
                )
                decision = await state.cloud_client.authorize(
                    provider_did=state.agent_did,
                    endpoint=f"{state.upstream_url}{upstream_path}",
                    requested_usd=est_usd,
                    agent_id=cloud_agent_id,
                )
                if not decision.allowed:
                    state.metrics.record_request(
                        upstream_path, method, decision.http_status, decision.decision.lower()
                    )
                    obs.log_event(
                        "cloud_firewall_blocked",
                        path=upstream_path,
                        method=method,
                        tool=tool_name or None,
                        status_code=decision.http_status,
                        decision=decision.decision,
                        reason=decision.reason,
                    )
                    block_headers = {"X-Amortia-Decision": decision.decision}
                    if decision.remaining_budget_usd is not None:
                        block_headers["X-Amortia-Remaining-Budget-Usd"] = (
                            f"{decision.remaining_budget_usd:.4f}"
                        )
                    if decision.http_status == 429:
                        block_headers["Retry-After"] = "60"
                    return JSONResponse(
                        status_code=decision.http_status,
                        content={
                            "error": "amortia_cloud_blocked",
                            "decision": decision.decision,
                            "reason": decision.reason,
                        },
                        headers=block_headers,
                    )

            # Forward MCP Streamable HTTP (2025-03-26) session headers bidirectionally
            mcp_fwd_headers: dict[str, str] = {}
            for hdr_in, hdr_out in (
                ("mcp-session-id", "Mcp-Session-Id"),
                ("mcp-protocol-version", "MCP-Protocol-Version"),
                ("last-event-id", "Last-Event-ID"),
                ("traceparent", "traceparent"),
            ):
                hv = request.headers.get(hdr_in)
                if hv:
                    mcp_fwd_headers[hdr_out] = hv

            wants_sse = (
                "text/event-stream" in request.headers.get("accept", "").lower()
                or method in ("tasks/sendSubscribe", "message/stream")
            )
            if wants_sse:
                async def _stream_metered_sse() -> AsyncIterator[bytes]:
                    stream_t0 = time.perf_counter()
                    hasher = hashlib.sha256()
                    est_tokens = 0
                    explicit_tokens: int | None = None
                    status_code = 200
                    stream_resp_headers: dict[str, str] = {}
                    with state.amm_capacity_slot():
                        stream_client = _get_upstream_client(streaming=True)
                        async with stream_client.stream(
                            "POST",
                            f"{state.upstream_url}{upstream_path}",
                            json=body,
                            headers={**mcp_fwd_headers, "Accept": "text/event-stream"},
                        ) as upstream_stream:
                            status_code = upstream_stream.status_code
                            stream_resp_headers = dict(upstream_stream.headers)
                            async for chunk in upstream_stream.aiter_bytes():
                                if not chunk:
                                    continue
                                hasher.update(chunk)
                                c_est, c_exp = _extract_sse_chunk_tokens(
                                    chunk.decode("utf-8", errors="ignore")
                                )
                                est_tokens += c_est
                                if c_exp is not None:
                                    explicit_tokens = c_exp
                                yield chunk

                    elapsed_stream_s = time.perf_counter() - stream_t0
                    final_tokens = explicit_tokens if explicit_tokens is not None else max(1, est_tokens)
                    stream_metered = state.metering.meter_call(
                        base_unit_price_wei=base_unit_price,
                        max_call_cost_wei=voucher.max_call_cost,
                        tool_name=tool_name,
                        req_body=body,
                        upstream_headers=stream_resp_headers,
                        explicit_output_tokens=final_tokens,
                        is_sse=True,
                    )
                    stream_units = stream_metered.billable_units
                    stream_cost = stream_metered.actual_cost_wei
                    await state.commit_channel_call(chan_key, voucher, stream_cost, existing)
                    state.record_call_utilization(
                        float(stream_units),
                        elapsed_stream_s,
                        client_id=client_addr,
                    )

                    stream_hash = "0x" + hasher.hexdigest()
                    stream_receipt = sign_metered_receipt(
                        MeteredReceipt(
                            request_id=str(body.get("id", "0")),
                            client=Web3.to_checksum_address(voucher.client),
                            provider=state.provider_address,
                            actual_cost=stream_cost,
                            completed_at=int(time.time()),
                            output_hash=stream_hash,
                        ),
                        state.provider_private_key,
                    )
                    if state.audit_ledger is not None:
                        state.audit_ledger.append(
                            protocol="mcp" if upstream_path == "/mcp" else "a2a",
                            endpoint=f"{state.upstream_url}{upstream_path}",
                            agent_did=state.agent_did,
                            chain_id=state.chain_id,
                            settlement_contract=state.settlement_contract,
                            request_payload=body,
                            response_payload={"stream_output_hash": stream_hash},
                            voucher=voucher,
                            receipt=stream_receipt,
                            output_hash_override=stream_hash,
                        )
                    trailer = {
                        **asdict(stream_receipt),
                        "output_tokens": final_tokens,
                        "metered_units": stream_units,
                        "encoded": encode_receipt_header(stream_receipt),
                    }
                    state.metrics.record_request(upstream_path, method, status_code, "stream_ok")
                    state.metrics.record_paid_call(
                        path=upstream_path,
                        pricing_mode=state.pricing_mode,
                        settlement_token=state.settlement_token or "native",
                        actual_cost_wei=stream_cost,
                        output_tokens=final_tokens,
                        overhead_ms=max(0.0, (time.perf_counter() - req_t0 - elapsed_stream_s) * 1000.0),
                        upstream_ms=elapsed_stream_s * 1000.0,
                    )
                    if state.cloud_client is not None:
                        actual_usd = state.cloud_client.estimate_usd(
                            metered_units=float(stream_units),
                            raw_amount=stream_cost,
                            is_usdc_token=state.settlement_token is not None,
                        )
                        await state.cloud_client.ingest_receipt(
                            provider_did=state.agent_did,
                            receipt=stream_receipt,
                            actual_cost_usd=actual_usd,
                            agent_id=cloud_agent_id,
                        )
                    obs.log_event(
                        "paid_stream_completed",
                        path=upstream_path,
                        method=method,
                        tool=tool_name or None,
                        status_code=status_code,
                        pricing_mode=state.pricing_mode,
                        unit_price_wei=unit_price,
                        metered_units=stream_units,
                        output_tokens=final_tokens,
                        actual_cost_wei=stream_cost,
                        channel_id=voucher.channel_id,
                        epoch=state.eip1559.epoch,
                        stream_ms=round(elapsed_stream_s * 1000.0, 2),
                    )
                    yield (
                        "event: econ-receipt\n"
                        f"data: {json.dumps(trailer, sort_keys=True, separators=(',', ':'))}\n\n"
                    ).encode()

                return StreamingResponse(
                    _stream_metered_sse(),
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Econ-Streaming": "sse-metered-v1"},
                )

            # Forward to unmodified upstream MCP or A2A server and measure execution latency
            if state.priority_gate is not None:
                if isinstance(state.pricing_engine, PriorityLaneController):
                    resolved_lane = state.pricing_engine.resolve_lane(priority_lane)
                    gate_rank = resolved_lane.rank
                    gate_tip = state.current_min_tip_wei(priority_lane=priority_lane)
                else:
                    gate_rank = 1
                    gate_tip = 0
                gate_cm: Any = state.priority_gate.acquire(rank=gate_rank, tip_wei=gate_tip)
            else:
                gate_cm = nullcontext()

            with obs.start_span(
                "amortia.proxy.upstream.forward",
                attributes={"http.url": f"{state.upstream_url}{upstream_path}"},
            ) as fwd_span:
                t0 = time.perf_counter()
                upstream_status = 200
                upstream_resp_headers: dict[str, str] = {}
                with state.amm_capacity_slot():
                    upstream_client = _get_upstream_client(streaming=False)
                    if state.priority_gate is not None:
                        async with gate_cm:
                            try:
                                upstream_resp = await upstream_client.post(
                                    f"{state.upstream_url}{upstream_path}",
                                    json=body,
                                    headers=mcp_fwd_headers or None,
                                )
                                upstream_status = upstream_resp.status_code
                                upstream_resp_headers = dict(upstream_resp.headers)
                                try:
                                    resp_json = upstream_resp.json()
                                except ValueError:
                                    resp_json = {
                                        "jsonrpc": "2.0",
                                        "id": body.get("id", "0"),
                                        "error": {"code": -32000, "message": upstream_resp.text[:200]},
                                    }
                            except httpx.TimeoutException:
                                if state.metering.mode != "outcome":
                                    raise
                                upstream_status = 504
                                resp_json = {
                                    "jsonrpc": "2.0",
                                    "id": body.get("id", "0"),
                                    "error": {"code": -32004, "message": "upstream_timeout"},
                                }
                    else:
                        try:
                            upstream_resp = await upstream_client.post(
                                f"{state.upstream_url}{upstream_path}",
                                json=body,
                                headers=mcp_fwd_headers or None,
                            )
                            upstream_status = upstream_resp.status_code
                            upstream_resp_headers = dict(upstream_resp.headers)
                            try:
                                resp_json = upstream_resp.json()
                            except ValueError:
                                resp_json = {
                                    "jsonrpc": "2.0",
                                    "id": body.get("id", "0"),
                                    "error": {"code": -32000, "message": upstream_resp.text[:200]},
                                }
                        except httpx.TimeoutException:
                            if state.metering.mode != "outcome":
                                raise
                            upstream_status = 504
                            resp_json = {
                                "jsonrpc": "2.0",
                                "id": body.get("id", "0"),
                                "error": {"code": -32004, "message": "upstream_timeout"},
                            }
                elapsed_s = time.perf_counter() - t0
                metered = state.metering.meter_call(
                    base_unit_price_wei=base_unit_price,
                    max_call_cost_wei=voucher.max_call_cost,
                    tool_name=tool_name,
                    req_body=body,
                    resp_json=resp_json,
                    upstream_headers=upstream_resp_headers,
                    upstream_status=upstream_status,
                    observed_latency_ms=elapsed_s * 1000.0,
                )
                output_tokens = metered.usage.output_tokens
                input_tokens = metered.usage.input_tokens
                cached_tokens = metered.usage.cached_tokens
                metered_units = metered.billable_units
                fwd_span.set_attributes(
                    {
                        "http.status_code": upstream_status,
                        "econ.upstream_latency_ms": round(elapsed_s * 1000.0, 3),
                        "gen_ai.usage.input_tokens": input_tokens,
                        "gen_ai.usage.output_tokens": output_tokens,
                        "gen_ai.usage.cached_tokens": cached_tokens,
                        "econ.metering_mode": state.metering.mode,
                        "econ.metered_units": metered_units,
                    }
                )

            # Meter actual execution units and clamp actual_cost <= max_call_cost
            with obs.start_span("amortia.proxy.receipt.sign") as sign_span:
                actual_cost = metered.actual_cost_wei

                try:
                    committed_entry = await state.commit_channel_call(
                        chan_key, voucher, actual_cost, existing
                    )
                except ChannelConflictError as exc:
                    state.metrics.record_request(upstream_path, method, 402, "402_conflict")
                    return JSONResponse(
                        status_code=402,
                        content=state.build_402_payload(
                            f"channel conflict ({exc.code}): {exc}",
                            client_id=client_addr,
                            tool_name=tool_name,
                            priority_lane=priority_lane,
                        ),
                    )
                new_metered = committed_entry.cumulative_metered_wei
                state.record_call_utilization(
                    float(metered_units),
                    elapsed_s,
                    client_id=client_addr,
                )

                output_hash = "0x" + hashlib.sha256(
                    json.dumps(resp_json, sort_keys=True, separators=(",", ":")).encode("utf-8")
                ).hexdigest()
                receipt = sign_metered_receipt(
                    MeteredReceipt(
                        request_id=str(body.get("id", "0")),
                        client=Web3.to_checksum_address(voucher.client),
                        provider=state.provider_address,
                        actual_cost=actual_cost,
                        completed_at=int(time.time()),
                        output_hash=output_hash,
                    ),
                    state.provider_private_key,
                )
                if state.audit_ledger is not None:
                    mcp_attr = _extract_attribution(request)
                    state.audit_ledger.append(
                        protocol="mcp" if upstream_path == "/mcp" else "a2a",
                        endpoint=f"{state.upstream_url}{upstream_path}",
                        agent_did=state.agent_did,
                        chain_id=state.chain_id,
                        settlement_contract=state.settlement_contract,
                        request_payload=body,
                        response_payload=resp_json,
                        voucher=voucher,
                        receipt=receipt,
                        metadata=mcp_attr or None,
                    )

                resp_headers = {"X-PAYMENT-RESPONSE": encode_receipt_header(receipt)}
                for h_key, h_out in (
                    ("mcp-session-id", "Mcp-Session-Id"),
                    ("mcp-protocol-version", "MCP-Protocol-Version"),
                ):
                    for rk, rv in upstream_resp_headers.items():
                        if rk.lower() == h_key:
                            resp_headers[h_out] = rv
                            break
                if metered.outcome is not None:
                    resp_headers["X-Amortia-Outcome"] = (
                        "OK" if metered.outcome.passed else f"SLA_BREACH:{metered.outcome.reason}"
                    )
                if isinstance(state.pricing_engine, PriorityLaneController):
                    resp_headers["X-Amortia-Priority-Lane"] = state.pricing_engine.resolve_lane(
                        priority_lane
                    ).name
                sla_signed = False
                if state.sla_contract is not None:
                    req_id_bytes32 = "0x" + hashlib.sha256(
                        f"{voucher.client}:{voucher.channel_id}:{voucher.nonce}:{body.get('id', '0')}".encode()
                    ).hexdigest()
                    schema_hash = "0x" + hashlib.sha256(f"schema:{upstream_path}".encode()).hexdigest()
                    signed_sla = sign_sla_commitment(
                        SLACommitment(
                            request_id=req_id_bytes32,
                            client=Web3.to_checksum_address(voucher.client),
                            provider=state.provider_address,
                            agent_id=state.erc8004_agent_id,
                            deadline_ts=now + state.sla_deadline_seconds,
                            expected_schema_hash=schema_hash,
                        ),
                        provider_private_key=state.provider_private_key,
                        chain_id=state.chain_id,
                        verifying_contract=state.sla_contract,
                    )
                    resp_headers["X-SLA-COMMITMENT"] = encode_sla_header(signed_sla)
                    sla_signed = True

                sign_span.set_attributes(
                    {
                        "econ.actual_cost_wei": actual_cost,
                        "econ.cumulative_metered_wei": new_metered,
                        "econ.sla_signed": sla_signed,
                    }
                )

            if state.policy_engine is not None:
                actual_policy_usd = state.estimate_call_usd(
                    raw_amount_wei=actual_cost,
                    metered_units=float(metered_units),
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                )
                _record_policy_usage(
                    cloud_agent_id or client_addr,
                    actual_usd=actual_policy_usd,
                    actual_tokens=input_tokens + output_tokens,
                )

            if state.cloud_client is not None:
                actual_usd = state.cloud_client.estimate_usd(
                    metered_units=float(metered_units),
                    raw_amount=actual_cost,
                    is_usdc_token=state.settlement_token is not None,
                )
                await state.cloud_client.ingest_receipt(
                    provider_did=state.agent_did,
                    receipt=receipt,
                    actual_cost_usd=actual_usd,
                    agent_id=cloud_agent_id,
                )

            total_ms = (time.perf_counter() - req_t0) * 1000.0
            upstream_ms = elapsed_s * 1000.0
            proxy_overhead_ms = max(0.0, total_ms - upstream_ms)
            state.metrics.record_request(upstream_path, method, upstream_status, "ok")
            state.metrics.record_paid_call(
                path=upstream_path,
                pricing_mode=state.pricing_mode,
                settlement_token=state.settlement_token or "native",
                actual_cost_wei=actual_cost,
                output_tokens=output_tokens,
                overhead_ms=proxy_overhead_ms,
                upstream_ms=upstream_ms,
            )
            root_span.set_attributes(
                {
                    "http.status_code": upstream_status,
                    "gen_ai.usage.output_tokens": output_tokens,
                    "econ.client": chan_key[0],
                    "econ.channel_id": voucher.channel_id,
                    "econ.unit_price_wei": unit_price,
                    "econ.actual_cost_wei": actual_cost,
                    "econ.utilization": float(state.calls_in_current_epoch),
                    "econ.epoch": state.eip1559.epoch,
                    "econ.upstream_latency_ms": round(upstream_ms, 3),
                    "econ.proxy_overhead_ms": round(proxy_overhead_ms, 3),
                }
            )
            obs.log_event(
                "paid_call_completed",
                path=upstream_path,
                method=method,
                tool=tool_name or None,
                status_code=upstream_status,
                pricing_mode=state.pricing_mode,
                unit_price_wei=unit_price,
                metered_units=metered_units,
                output_tokens=output_tokens,
                actual_cost_wei=actual_cost,
                channel_id=voucher.channel_id,
                epoch=state.eip1559.epoch,
                upstream_ms=round(upstream_ms, 2),
                proxy_overhead_ms=round(proxy_overhead_ms, 2),
            )

            return JSONResponse(
                status_code=upstream_status,
                content=resp_json,
                headers=resp_headers,
            )

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {
            "status": "draining" if state.draining else "ok",
            "draining": state.draining,
            "pricing_mode": state.pricing_mode,
            "metering_mode": state.metering.mode,
            "provider": state.provider_address,
            "agent_did": state.agent_did,
            "chain_id": state.chain_id,
            "unit_price_wei": state.current_unit_price_wei(),
            "storage_backend": state.store.backend_name,
            "distributed_storage": state.store.is_distributed,
            "shared_amm_coordination": state.store.supports_shared_amm,
            "settlement_token": state.settlement_token or "native",
            "audit_sink": state.audit_ledger.uri if state.audit_ledger is not None else None,
            "audit_hash_only": state.is_audit_hash_only(),
            "policy_enabled": state.policy_engine is not None,
            "policy_mode": state.policy_engine.config.mode if state.policy_engine is not None else None,
            "policy_distributed": (
                state.policy_engine.is_distributed if state.policy_engine is not None else False
            ),
            "admin_auth_enabled": state.effective_admin_token() is not None,
        }

    def _require_admin_auth(request: Request) -> JSONResponse | None:
        expected = state.effective_admin_token()
        if not expected:
            return None
        cand = request.headers.get("X-Amortia-Admin-Token", "").strip()
        if not cand:
            auth_h = request.headers.get("authorization", "").strip()
            if auth_h.lower().startswith("bearer "):
                cand = auth_h[7:].strip()
        if not cand or not hmac.compare_digest(cand, expected):
            return JSONResponse(
                status_code=401,
                content={
                    "error": "admin_unauthorized",
                    "reason": "Missing or invalid admin bearer token (Authorization: Bearer <token> or X-Amortia-Admin-Token)",
                },
            )
        return None

    def _extract_caller_api_key(request: Request) -> str | None:
        direct = request.headers.get("X-Amortia-Api-Key", "").strip()
        if direct:
            return direct
        auth_h = request.headers.get("authorization", "").strip()
        if auth_h.lower().startswith("bearer "):
            tok = auth_h[7:].strip()
            if tok:
                return tok
        for hdr in ("x-api-key", "x-goog-api-key"):
            val = request.headers.get(hdr, "").strip()
            if val:
                return val
        qkey = request.query_params.get("key", "").strip()
        return qkey or None

    def _resolve_caller_identity(
        request: Request,
        *,
        body_user: str | None = None,
        has_payment_voucher: bool = False,
    ) -> tuple[str, VirtualKeyBinding | None, JSONResponse | None]:
        """Resolve unspoofable caller identity from Virtual API Key (or header fallback)."""
        if state.policy_engine is not None:
            raw_key = _extract_caller_api_key(request)
            binding = state.policy_engine.resolve_api_key(raw_key)
            if binding is not None:
                return binding.agent_id, binding, None
            if state.policy_engine.config.require_api_key and not has_payment_voucher:
                return (
                    "anonymous",
                    None,
                    JSONResponse(
                        status_code=401,
                        content={
                            "error": "invalid_api_key",
                            "reason": "Valid Amortia Virtual API Key required (api_keys in amortia.yaml)",
                        },
                        headers={"X-Amortia-Decision": "BLOCK_INVALID_API_KEY"},
                    ),
                )
        fallback_agent = (
            request.headers.get("X-Agent-Id")
            or request.headers.get("X-Amortia-Agent-Id")
            or request.headers.get("X-Forwarded-User")
            or body_user
            or "default"
        )
        return str(fallback_agent), None, None

    def _apply_shadow_headers(
        headers: dict[str, str],
        dec: PolicyDecision | None,
        *,
        metric_path: str,
        metric_label: str,
    ) -> None:
        if dec is not None and dec.would_block:
            headers["X-Amortia-Would-Block"] = "true"
            headers["X-Amortia-Shadow-Decision"] = dec.blocked_decision or dec.decision
            headers["X-Amortia-Shadow-Reason"] = dec.reason
            state.metrics.record_request(metric_path, metric_label, 200, "shadow_would_block")
            if state.policy_engine is not None and state.policy_engine.config.webhooks:
                state.webhook_dispatcher.fire_and_forget(
                    state.policy_engine.config.webhooks,
                    [
                        WebhookAlert(
                            event="shadow_would_block",
                            agent_id=dec.agent_id,
                            severity="warning",
                            summary=f"[SHADOW] Agent {dec.agent_id!r} would be blocked ({dec.blocked_decision or dec.decision})",
                            reason=dec.reason,
                            decision=dec.blocked_decision or dec.decision,
                        )
                    ],
                )

    def _resolve_upstream_target(
        model_name: str, *, provider_hint: ProviderKind
    ) -> tuple[str, UpstreamRoute | None]:
        if state.policy_engine is not None:
            chain = state.policy_engine.resolve_upstream_chain(
                model_name, provider_hint=provider_hint
            )
            if chain:
                return chain[0].base_url, chain[0]
        return state.upstream_url, None

    def _resolve_upstream_chain(
        model_name: str, *, provider_hint: ProviderKind
    ) -> list[UpstreamRoute | None]:
        if state.policy_engine is not None:
            chain = state.policy_engine.resolve_upstream_chain(
                model_name, provider_hint=provider_hint
            )
            if chain:
                return list(chain)
        return [None]

    async def _post_json_with_failover(
        request: Request,
        *,
        endpoint_path: str,
        body: dict[str, Any],
        model_name: str,
        provider_hint: ProviderKind,
        key_binding: VirtualKeyBinding | None,
        gemini_action: str = "generateContent",
    ) -> tuple[httpx.Response, dict[str, Any], UpstreamRoute | None, str, str | None]:
        """Dispatch a JSON LLM request with automatic multi-upstream failover, circuit breaker & cloud IAM."""
        chain = _resolve_upstream_chain(model_name, provider_hint=provider_hint)
        last_exc: Exception | None = None
        last_resp: httpx.Response | None = None
        last_route: UpstreamRoute | None = None
        last_url = join_upstream_url(state.upstream_url, endpoint_path)
        primary_name: str | None = chain[0].name if chain and chain[0] is not None else None
        failed_over_from: str | None = None
        client = _get_upstream_client(streaming=False)

        for idx, route in enumerate(chain):
            eff_provider: ProviderKind = route.provider if route is not None else provider_hint
            rewritten_model = route.rewrite_model(model_name) if route is not None else model_name
            send_body = dict(body)
            if rewritten_model and "model" in send_body and rewritten_model != model_name:
                send_body["model"] = rewritten_model

            is_bedrock_converse = False
            raw_bytes: bytes | None = None

            if route is not None and eff_provider == "azure_openai":
                dep = route.resolve_deployment(model_name)
                target_url, query_params = build_azure_openai_url(
                    route.base_url, endpoint_path, deployment=dep, api_version=route.api_version
                )
                fwd_headers = dict(route.extra_headers)
                if request.headers.get("traceparent"):
                    fwd_headers["traceparent"] = request.headers["traceparent"]
                az_key = route.resolve_api_key()
                if az_key:
                    if route.use_bearer_auth:
                        fwd_headers["Authorization"] = f"Bearer {az_key}"
                    else:
                        fwd_headers["api-key"] = az_key
            elif route is not None and eff_provider == "vertex_ai":
                v_pub = "anthropic" if provider_hint == "anthropic" else "google"
                v_act = "rawPredict" if provider_hint == "anthropic" else gemini_action
                target_url = build_vertex_ai_url(
                    route.base_url,
                    project_id=route.project_id or "default-project",
                    location=route.location,
                    model_name=rewritten_model,
                    action=v_act,
                    publisher=v_pub,
                )
                query_params = {}
                fwd_headers = dict(route.extra_headers)
                if request.headers.get("traceparent"):
                    fwd_headers["traceparent"] = request.headers["traceparent"]
                v_tok = resolve_vertex_access_token(route.resolve_api_key())
                if v_tok:
                    fwd_headers["Authorization"] = f"Bearer {v_tok}"
                if provider_hint == "anthropic":
                    send_body.pop("model", None)
                    send_body.setdefault("anthropic_version", "vertex-2023-10-16")
            elif route is not None and eff_provider == "bedrock":
                if provider_hint == "anthropic":
                    send_body.pop("model", None)
                    send_body.setdefault("anthropic_version", "bedrock-2023-05-31")
                    target_url = f"{route.base_url.rstrip('/')}/model/{rewritten_model}/invoke"
                else:
                    is_bedrock_converse = True
                    send_body = openai_to_bedrock_converse(send_body)
                    target_url = f"{route.base_url.rstrip('/')}/model/{rewritten_model}/converse"
                query_params = {}
                raw_bytes = json.dumps(send_body, separators=(",", ":")).encode("utf-8")
                ak, sk, st = route.resolve_aws_credentials()
                base_hdrs = {"Content-Type": "application/json", **route.extra_headers}
                if request.headers.get("traceparent"):
                    base_hdrs["traceparent"] = request.headers["traceparent"]
                fwd_headers = sign_aws_sigv4(
                    method="POST",
                    url=target_url,
                    body=raw_bytes,
                    region=route.aws_region,
                    service="bedrock",
                    access_key=ak,
                    secret_key=sk,
                    session_token=st,
                    extra_headers=base_hdrs,
                )
            else:
                base_url = route.base_url if route is not None else state.upstream_url
                target_url = join_upstream_url(base_url, endpoint_path)
                fwd_headers, query_params = _build_upstream_headers(
                    request,
                    provider=eff_provider,
                    route=route,
                    key_binding=key_binding,
                    streaming=False,
                )

            last_route = route
            last_url = target_url
            has_next = idx + 1 < len(chain)

            try:
                if raw_bytes is not None:
                    up_resp = await client.post(
                        target_url,
                        content=raw_bytes,
                        headers=fwd_headers,
                        params=query_params or None,
                    )
                else:
                    up_resp = await client.post(
                        target_url,
                        json=send_body,
                        headers=fwd_headers,
                        params=query_params or None,
                    )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                last_exc = exc
                if route is not None and state.policy_engine is not None:
                    state.policy_engine.circuit_breaker.record_failure(
                        route.name,
                        threshold=route.circuit_breaker_threshold,
                        cooldown_s=route.circuit_breaker_cooldown_s,
                    )
                if has_next:
                    failed_over_from = failed_over_from or primary_name
                    continue
                raise

            last_resp = up_resp
            failover_codes = route.failover_statuses if route is not None else ()
            if route is not None and up_resp.status_code in failover_codes:
                if state.policy_engine is not None:
                    state.policy_engine.circuit_breaker.record_failure(
                        route.name,
                        threshold=route.circuit_breaker_threshold,
                        cooldown_s=route.circuit_breaker_cooldown_s,
                    )
                if has_next:
                    failed_over_from = failed_over_from or primary_name
                    continue

            if route is not None and state.policy_engine is not None and up_resp.status_code < 500:
                state.policy_engine.circuit_breaker.record_success(route.name)

            try:
                resp_json: dict[str, Any] = up_resp.json()
            except ValueError:
                resp_json = {"error": {"message": up_resp.text[:200], "type": "upstream_error"}}
            if is_bedrock_converse and 200 <= up_resp.status_code < 300:
                resp_json = bedrock_converse_to_openai(
                    resp_json,
                    model_name=model_name or rewritten_model,
                    req_id=f"bedrock-{int(time.time())}",
                )
            if failed_over_from and route is not None:
                state.metrics.record_failover(from_upstream=failed_over_from, to_upstream=route.name)
            return up_resp, resp_json, route, target_url, failed_over_from

        if last_resp is not None:
            try:
                resp_json = last_resp.json()
            except ValueError:
                resp_json = {"error": {"message": last_resp.text[:200], "type": "upstream_error"}}
            return last_resp, resp_json, last_route, last_url, failed_over_from
        raise last_exc or RuntimeError("No upstream candidates available")

    async def _open_stream_with_failover(
        request: Request,
        *,
        endpoint_path: str,
        body: dict[str, Any],
        model_name: str,
        provider_hint: ProviderKind,
        key_binding: VirtualKeyBinding | None,
        gemini_action: str = "streamGenerateContent",
        force_sse_query: bool = False,
    ) -> tuple[Any, httpx.Response, UpstreamRoute | None, str, str | None, bool]:
        """Open a streaming upstream response with pre-first-byte failover & Cloud IAM auth.

        Supports OpenAI SSE, Anthropic SSE, Gemini SSE, Azure OpenAI SSE, Google Vertex AI
        ``:streamGenerateContent?alt=sse`` / ``:streamRawPredict``, and AWS Bedrock
        ``/converse-stream`` (SigV4 signed). Returns
        ``(stream_cm, up_stream, route, target_url, failed_over_from, is_bedrock_converse_stream)``.
        """
        chain = _resolve_upstream_chain(model_name, provider_hint=provider_hint)
        last_exc: Exception | None = None
        last_cm: Any = None
        last_resp: httpx.Response | None = None
        last_route: UpstreamRoute | None = None
        last_url = join_upstream_url(state.upstream_url, endpoint_path)
        last_is_bedrock = False
        primary_name: str | None = chain[0].name if chain and chain[0] is not None else None
        failed_over_from: str | None = None
        sc = _get_upstream_client(streaming=True)

        for idx, route in enumerate(chain):
            eff_provider: ProviderKind = route.provider if route is not None else provider_hint
            rewritten_model = route.rewrite_model(model_name) if route is not None else model_name
            send_body = dict(body)
            if rewritten_model and "model" in send_body and rewritten_model != model_name:
                send_body["model"] = rewritten_model

            is_bedrock_converse_stream = False
            raw_bytes: bytes | None = None

            if route is not None and eff_provider == "azure_openai":
                dep = route.resolve_deployment(model_name)
                target_url, query_params = build_azure_openai_url(
                    route.base_url, endpoint_path, deployment=dep, api_version=route.api_version
                )
                fwd_headers = {"Accept": "text/event-stream", **route.extra_headers}
                if request.headers.get("traceparent"):
                    fwd_headers["traceparent"] = request.headers["traceparent"]
                az_key = route.resolve_api_key()
                if az_key:
                    if route.use_bearer_auth:
                        fwd_headers["Authorization"] = f"Bearer {az_key}"
                    else:
                        fwd_headers["api-key"] = az_key
            elif route is not None and eff_provider == "vertex_ai":
                v_pub = "anthropic" if provider_hint == "anthropic" else "google"
                v_act = "streamRawPredict" if provider_hint == "anthropic" else gemini_action
                target_url = build_vertex_ai_url(
                    route.base_url,
                    project_id=route.project_id or "default-project",
                    location=route.location,
                    model_name=rewritten_model,
                    action=v_act,
                    publisher=v_pub,
                )
                query_params = {"alt": "sse"} if (force_sse_query or provider_hint == "gemini") else {}
                fwd_headers = {"Accept": "text/event-stream", **route.extra_headers}
                if request.headers.get("traceparent"):
                    fwd_headers["traceparent"] = request.headers["traceparent"]
                v_tok = resolve_vertex_access_token(route.resolve_api_key())
                if v_tok:
                    fwd_headers["Authorization"] = f"Bearer {v_tok}"
                if provider_hint == "anthropic":
                    send_body.pop("model", None)
                    send_body.setdefault("anthropic_version", "vertex-2023-10-16")
            elif route is not None and eff_provider == "bedrock":
                if provider_hint == "anthropic":
                    send_body.pop("model", None)
                    send_body.setdefault("anthropic_version", "bedrock-2023-05-31")
                    target_url = f"{route.base_url.rstrip('/')}/model/{rewritten_model}/invoke-with-response-stream"
                else:
                    is_bedrock_converse_stream = True
                    send_body = openai_to_bedrock_converse(send_body)
                    target_url = f"{route.base_url.rstrip('/')}/model/{rewritten_model}/converse-stream"
                query_params = {}
                raw_bytes = json.dumps(send_body, separators=(",", ":")).encode("utf-8")
                ak, sk, st = route.resolve_aws_credentials()
                base_hdrs = {
                    "Content-Type": "application/json",
                    "Accept": "application/vnd.amazon.eventstream",
                    **route.extra_headers,
                }
                if request.headers.get("traceparent"):
                    base_hdrs["traceparent"] = request.headers["traceparent"]
                fwd_headers = sign_aws_sigv4(
                    method="POST",
                    url=target_url,
                    body=raw_bytes,
                    region=route.aws_region,
                    service="bedrock",
                    access_key=ak,
                    secret_key=sk,
                    session_token=st,
                    extra_headers=base_hdrs,
                )
            else:
                base_url = route.base_url if route is not None else state.upstream_url
                target_url = join_upstream_url(base_url, endpoint_path)
                fwd_headers, query_params = _build_upstream_headers(
                    request,
                    provider=eff_provider,
                    route=route,
                    key_binding=key_binding,
                    streaming=True,
                )
                if force_sse_query:
                    query_params.setdefault("alt", "sse")

            has_next = idx + 1 < len(chain)
            cm = (
                sc.stream(
                    "POST",
                    target_url,
                    content=raw_bytes,
                    headers=fwd_headers,
                    params=query_params or None,
                )
                if raw_bytes is not None
                else sc.stream(
                    "POST",
                    target_url,
                    json=send_body,
                    headers=fwd_headers,
                    params=query_params or None,
                )
            )
            try:
                up_stream = await cm.__aenter__()
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                last_exc = exc
                if route is not None and state.policy_engine is not None:
                    state.policy_engine.circuit_breaker.record_failure(
                        route.name,
                        threshold=route.circuit_breaker_threshold,
                        cooldown_s=route.circuit_breaker_cooldown_s,
                    )
                if has_next:
                    failed_over_from = failed_over_from or primary_name
                    continue
                raise

            failover_codes = route.failover_statuses if route is not None else ()
            if route is not None and up_stream.status_code in failover_codes:
                if state.policy_engine is not None:
                    state.policy_engine.circuit_breaker.record_failure(
                        route.name,
                        threshold=route.circuit_breaker_threshold,
                        cooldown_s=route.circuit_breaker_cooldown_s,
                    )
                if has_next:
                    with suppress(Exception):
                        await cm.__aexit__(None, None, None)
                    failed_over_from = failed_over_from or primary_name
                    continue

            if route is not None and state.policy_engine is not None and up_stream.status_code < 500:
                state.policy_engine.circuit_breaker.record_success(route.name)
            if failed_over_from and route is not None:
                state.metrics.record_failover(from_upstream=failed_over_from, to_upstream=route.name)
            return cm, up_stream, route, target_url, failed_over_from, is_bedrock_converse_stream

        if last_cm is not None and last_resp is not None:
            return last_cm, last_resp, last_route, last_url, failed_over_from, last_is_bedrock
        raise last_exc or RuntimeError("No streaming upstream candidates available")

    def _build_upstream_headers(
        request: Request,
        *,
        provider: ProviderKind,
        route: UpstreamRoute | None,
        key_binding: VirtualKeyBinding | None,
        streaming: bool = False,
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Build sanitized upstream headers & query params, injecting configured provider keys."""
        fwd_headers: dict[str, str] = {}
        query_params: dict[str, str] = {}
        if route is not None and route.extra_headers:
            fwd_headers.update(route.extra_headers)

        upstream_key = route.resolve_api_key() if route is not None else None
        strip_caller_key = key_binding is not None or upstream_key is not None

        if provider == "openai":
            if upstream_key:
                fwd_headers["Authorization"] = f"Bearer {upstream_key}"
            elif not strip_caller_key:
                auth_h = request.headers.get("authorization")
                if auth_h:
                    fwd_headers["Authorization"] = auth_h
        elif provider == "anthropic":
            if upstream_key:
                fwd_headers["x-api-key"] = upstream_key
            elif not strip_caller_key:
                ak = request.headers.get("x-api-key")
                if ak:
                    fwd_headers["x-api-key"] = ak
                else:
                    auth_h = request.headers.get("authorization", "")
                    if auth_h.lower().startswith("bearer "):
                        fwd_headers["x-api-key"] = auth_h[7:].strip()
            fwd_headers["anthropic-version"] = request.headers.get("anthropic-version", "2023-06-01")
            if request.headers.get("anthropic-beta"):
                fwd_headers["anthropic-beta"] = request.headers["anthropic-beta"]
        elif provider == "gemini":
            if upstream_key:
                fwd_headers["x-goog-api-key"] = upstream_key
            elif not strip_caller_key:
                gk = request.headers.get("x-goog-api-key")
                if gk:
                    fwd_headers["x-goog-api-key"] = gk
                elif request.query_params.get("key"):
                    query_params["key"] = request.query_params["key"]
            if request.headers.get("x-goog-api-client"):
                fwd_headers["x-goog-api-client"] = request.headers["x-goog-api-client"]
            for qk, qv in request.query_params.items():
                if qk.lower() == "key":
                    continue
                query_params[qk] = qv

        if request.headers.get("traceparent"):
            fwd_headers["traceparent"] = request.headers["traceparent"]
        if streaming:
            fwd_headers["Accept"] = "text/event-stream"
        return fwd_headers, query_params

    def _emit_llm_audit_receipt(
        *,
        protocol: str,
        endpoint_url: str,
        request_id: str,
        client_id: str,
        actual_cost: int,
        output_hash: str,
        request_payload: dict[str, Any],
        response_payload: dict[str, Any],
        voucher: CumulativeVoucher | None,
        model_name: str,
        in_tok: int,
        out_tok: int,
        cached_tok: int,
        reasoning_tok: int,
        actual_usd: float,
        key_binding: VirtualKeyBinding | None,
        output_hash_override: str | None = None,
        attribution: dict[str, str] | None = None,
    ) -> MeteredReceipt | None:
        """Sign an EIP-191 MeteredReceipt and append to AuditLedger for BOTH x402 and zero-crypto calls."""
        if voucher is None and state.audit_ledger is None:
            return None
        receipt = sign_metered_receipt(
            MeteredReceipt(
                request_id=request_id,
                client=client_id,
                provider=state.provider_address,
                actual_cost=actual_cost,
                completed_at=int(time.time()),
                output_hash=output_hash,
            ),
            state.provider_private_key,
        )
        state.metrics.record_spend_usd(
            agent_id=client_id,
            model=model_name,
            upstream=protocol,
            usd=actual_usd,
        )
        if state.audit_ledger is not None:
            hash_only = state.is_audit_hash_only()
            meta: dict[str, Any] = {
                "audit_mode": "x402" if voucher is not None else "policy_only",
                "hash_only": hash_only,
                "agent_id": client_id,
                "model": model_name,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "cached_tokens": cached_tok,
                "reasoning_tokens": reasoning_tok,
                "cost_usd": round(actual_usd, 6),
            }
            if attribution:
                meta.update(attribution)
            if key_binding is not None:
                if key_binding.team:
                    meta["team"] = key_binding.team
                if key_binding.cost_center:
                    meta["cost_center"] = key_binding.cost_center
            state.audit_ledger.append(
                protocol=protocol,
                endpoint=endpoint_url,
                agent_did=state.agent_did,
                chain_id=state.chain_id,
                settlement_contract=state.settlement_contract,
                request_payload=request_payload,
                response_payload={"hash_only": True} if hash_only else response_payload,
                voucher=voucher,
                receipt=receipt,
                output_hash_override=output_hash_override or output_hash,
                metadata=meta,
            )
        return receipt

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        """Kubernetes readiness probe — immediately flips to 503 during SIGTERM draining."""
        if state.draining:
            return JSONResponse(status_code=503, content={"ready": False, "draining": True})
        return JSONResponse(status_code=200, content={"ready": True, "draining": False})

    @app.get("/admin/policy")
    async def get_policy_status(request: Request) -> Response:
        auth_err = _require_admin_auth(request)
        if auth_err is not None:
            return auth_err
        if state.policy_engine is None:
            return JSONResponse(content={"enabled": False})
        return JSONResponse(content={"enabled": True, **state.policy_engine.summary()})

    @app.post("/admin/policy/reload")
    async def reload_policy(request: Request) -> Response:
        auth_err = _require_admin_auth(request)
        if auth_err is not None:
            return auth_err
        if state.policy_engine is None:
            return JSONResponse(content={"enabled": False, "reloaded": False})
        reloaded = state.policy_engine.reload_if_changed(force=True)
        return JSONResponse(content={"enabled": True, "reloaded": reloaded, **state.policy_engine.summary()})

    @app.post("/authz/report")
    async def gateway_authz_report(request: Request) -> JSONResponse:
        """Optional post-call usage callback for external gateways (Traefik / NGINX / LiteLLM)."""
        payload: dict[str, Any] = await request.json()
        agent_id = str(payload.get("agent_id") or request.headers.get("X-Agent-Id") or "default")
        actual_usd = float(payload.get("actual_usd", 0.0) or 0.0)
        actual_tokens = int(payload.get("actual_tokens", 0) or 0)
        if state.policy_engine is not None:
            _record_policy_usage(
                agent_id, actual_usd=actual_usd, actual_tokens=actual_tokens
            )
        return JSONResponse(
            status_code=200,
            content={"recorded": True, "agent_id": agent_id, "actual_usd": actual_usd, "actual_tokens": actual_tokens},
        )

    @app.api_route("/authz", methods=["GET", "POST", "HEAD"])
    @app.api_route("/authz/{rest:path}", methods=["GET", "POST", "HEAD"])
    async def gateway_authz(request: Request, rest: str = "") -> Response:
        """Universal gateway hook for Traefik ForwardAuth, NGINX auth_request, and Envoy ext_authz."""
        if state.draining:
            return JSONResponse(status_code=503, content={"error": "draining"})
        agent_id, key_binding, auth_err = _resolve_caller_identity(request)
        if auth_err is not None:
            state.metrics.record_request("/authz", "authz", 401, "invalid_api_key")
            return auth_err
        tool_name = request.headers.get("X-Amortia-Tool", "")
        model_name = request.headers.get("X-Amortia-Model", "")
        forwarded_uri = (
            request.headers.get("X-Forwarded-Uri")
            or request.headers.get("X-Original-URI")
            or (f"/{rest}" if rest else "/authz")
        )
        try:
            est_usd = float(request.headers.get("X-Amortia-Est-Usd", "0") or "0")
        except ValueError:
            est_usd = 0.0
        try:
            est_tokens = int(request.headers.get("X-Amortia-Est-Tokens", "0") or "0")
        except ValueError:
            est_tokens = 0

        resp_headers: dict[str, str] = {
            "X-Amortia-Decision": "ALLOW",
            "X-Amortia-Agent-Id": agent_id,
            "X-Amortia-Provider-Did": state.agent_did,
            "X-Amortia-Unit-Price-Wei": str(state.current_unit_price_wei(client_id=agent_id, tool_name=tool_name)),
        }

        authz_decision_label = "ALLOW"
        if state.policy_engine is not None:
            dec = state.policy_engine.authorize(
                agent_id,
                tool_name=tool_name,
                model=model_name,
                estimated_usd=est_usd,
                estimated_tokens=est_tokens,
                key_binding=key_binding,
            )
            if not dec.allowed:
                state.metrics.record_request("/authz", "authz", dec.http_status, dec.decision.lower())
                return _policy_block_response(dec)
            if dec.would_block:
                authz_decision_label = dec.decision
                resp_headers["X-Amortia-Decision"] = dec.decision
                _apply_shadow_headers(resp_headers, dec, metric_path="/authz", metric_label="authz")
            if dec.remaining_day_usd is not None:
                resp_headers["X-Amortia-Remaining-Day-Usd"] = f"{dec.remaining_day_usd:.6f}"
            if dec.remaining_hour_usd is not None:
                resp_headers["X-Amortia-Remaining-Hour-Usd"] = f"{dec.remaining_hour_usd:.6f}"
            if dec.priority_lane:
                resp_headers["X-Amortia-Priority-Lane"] = dec.priority_lane

        if state.cloud_client is not None:
            c_dec = await state.cloud_client.authorize(
                provider_did=state.agent_did,
                endpoint=forwarded_uri,
                requested_usd=est_usd,
                agent_id=agent_id,
            )
            if not c_dec.allowed:
                state.metrics.record_request("/authz", "authz", c_dec.http_status, c_dec.decision.lower())
                hdrs = {"X-Amortia-Decision": c_dec.decision, "X-Amortia-Reason": c_dec.reason}
                if c_dec.http_status == 429:
                    hdrs["Retry-After"] = "60"
                return JSONResponse(
                    status_code=c_dec.http_status,
                    content={"error": "amortia_cloud_blocked", "decision": c_dec.decision, "reason": c_dec.reason},
                    headers=hdrs,
                )

        state.metrics.record_request("/authz", "authz", 200, "allow")
        if request.method == "HEAD":
            return Response(status_code=200, headers=resp_headers)
        return JSONResponse(
            status_code=200,
            content={"allowed": True, "decision": authz_decision_label, "agent_id": agent_id},
            headers=resp_headers,
        )

    async def _proxy_openai_endpoint(request: Request, upstream_path: str) -> Response:
        """Native OpenAI-compatible passthrough (/v1/chat/completions & /v1/responses).

        Works seamlessly with OpenAI, DeepSeek, Kimi/Moonshot, Gemini OpenAI-compat, OpenRouter,
        Groq, vLLM, Ollama, SGLang, and LiteLLM in both x402 paid mode and zero-crypto policy mode.
        """
        req_t0 = time.perf_counter()
        body: dict[str, Any] = await request.json()
        model_name = str(body.get("model") or "")
        wants_stream = bool(body.get("stream", False))
        payment_hdr = request.headers.get("X-PAYMENT")
        agent_id, key_binding, auth_err = _resolve_caller_identity(
            request,
            body_user=str(body.get("user")) if body.get("user") else None,
            has_payment_voucher=bool(payment_hdr),
        )
        if auth_err is not None:
            state.metrics.record_request(upstream_path, model_name or "openai", 401, "invalid_api_key")
            return auth_err
        attribution = _extract_attribution(
            request,
            key_binding=key_binding,
            body_user=str(body.get("user")) if body.get("user") else None,
        )
        priority_lane = request.headers.get("X-Amortia-Priority") or None

        # 1. Local / Redis-distributed declarative policy check (supports mode: shadow | enforce)
        local_dec: PolicyDecision | None = None
        if state.policy_engine is not None:
            est_max_tok = int(
                body.get("max_tokens")
                or body.get("max_completion_tokens")
                or body.get("max_output_tokens")
                or 0
            )
            est_usd = state.estimate_call_usd(
                model=model_name,
                input_tokens=0,
                output_tokens=est_max_tok,
                raw_amount_wei=state.current_unit_price_wei(client_id=agent_id, tool_name=model_name),
            )
            local_dec = state.policy_engine.authorize(
                agent_id,
                tool_name=model_name,
                model=model_name,
                estimated_usd=est_usd,
                estimated_tokens=est_max_tok,
                key_binding=key_binding,
            )
            if not local_dec.allowed:
                state.metrics.record_request(
                    upstream_path, model_name or "openai", local_dec.http_status, local_dec.decision.lower()
                )
                return _policy_block_response(local_dec)
            if priority_lane is None and local_dec.priority_lane:
                priority_lane = local_dec.priority_lane

        # 2. Optional x402 EIP-712 voucher verification (required unless policy-only mode is active)
        voucher: CumulativeVoucher | None = None
        chan_key: tuple[str, int] | None = None
        existing: ChannelLedgerEntry | None = None
        client_addr = agent_id
        now = int(time.time())
        base_unit_price = state.base_unit_price_wei(client_id=client_addr, priority_lane=priority_lane)
        unit_price = state.metering.effective_unit_price_wei(base_unit_price, model_name)

        if payment_hdr:
            try:
                voucher = decode_payment_header(payment_hdr)
            except Exception as exc:  # noqa: BLE001
                return JSONResponse(status_code=402, content=state.build_402_payload(f"malformed voucher: {exc}", tool_name=model_name))
            if voucher.expiry < now:
                return JSONResponse(status_code=402, content=state.build_402_payload("voucher expired", tool_name=model_name))
            if Web3.to_checksum_address(voucher.provider) != state.provider_address:
                return JSONResponse(status_code=402, content=state.build_402_payload("provider mismatch", tool_name=model_name))
            if state.settlement_token:
                tok_v = TokenCumulativeVoucher(
                    client=voucher.client,
                    provider=voucher.provider,
                    token=state.settlement_token,
                    channel_id=voucher.channel_id,
                    cumulative_authorized=voucher.cumulative_authorized,
                    max_call_cost=voucher.max_call_cost,
                    nonce=voucher.nonce,
                    expiry=voucher.expiry,
                    signature=voucher.signature,
                )
                recovered = recover_token_voucher_signer(tok_v, state.chain_id, state.settlement_contract)
            else:
                recovered = recover_voucher_signer(voucher, state.chain_id, state.settlement_contract)
            client_addr = Web3.to_checksum_address(voucher.client)
            if Web3.to_checksum_address(recovered) != client_addr:
                return JSONResponse(status_code=402, content=state.build_402_payload("invalid EIP-712 signature", tool_name=model_name))
            base_unit_price = state.base_unit_price_wei(client_id=client_addr, priority_lane=priority_lane)
            unit_price = state.metering.effective_unit_price_wei(base_unit_price, model_name)
            if voucher.max_call_cost < unit_price:
                return JSONResponse(
                    status_code=402,
                    content=state.build_402_payload("max_call_cost below current dynamic unit price", client_id=client_addr, tool_name=model_name),
                )
            chan_key = (client_addr, voucher.channel_id)
            existing = await state.get_channel_entry(chan_key)
            if state.store.is_distributed and existing is not None and voucher.nonce <= existing.latest_voucher.nonce:
                return JSONResponse(
                    status_code=402,
                    content=state.build_402_payload("stale voucher nonce", client_id=client_addr, tool_name=model_name),
                )
            prev_metered = existing.cumulative_metered_wei if existing else 0
            if voucher.cumulative_authorized < prev_metered + voucher.max_call_cost:
                return JSONResponse(
                    status_code=402,
                    content=state.build_402_payload("insufficient cumulative authorization", client_id=client_addr, tool_name=model_name),
                )
        elif not state.openai_allow_policy_only:
            state.metrics.record_request(upstream_path, model_name or "openai", 402, "402_rejected")
            return JSONResponse(
                status_code=402,
                content=state.build_402_payload("missing X-PAYMENT header", tool_name=model_name, priority_lane=priority_lane),
            )

        if state.priority_gate is not None:
            if isinstance(state.pricing_engine, PriorityLaneController):
                resolved_lane = state.pricing_engine.resolve_lane(priority_lane)
                gate_cm: Any = state.priority_gate.acquire(
                    rank=resolved_lane.rank,
                    tip_wei=state.current_min_tip_wei(priority_lane=priority_lane),
                )
            else:
                gate_cm = state.priority_gate.acquire(rank=1, tip_wei=0)
        else:
            gate_cm = nullcontext()

        # 3a. Streaming SSE OpenAI-compatible passthrough (with pre-first-byte failover & Azure/Bedrock Cloud IAM)
        if wants_stream:
            upstream_body = dict(body)
            if upstream_path == "/v1/chat/completions" and "stream_options" not in upstream_body:
                upstream_body["stream_options"] = {"include_usage": True}
            stream_cm, up_stream, s_route, s_target_url, s_failed_over_from, is_bedrock_stream = (
                await _open_stream_with_failover(
                    request,
                    endpoint_path=upstream_path,
                    body=upstream_body,
                    model_name=model_name,
                    provider_hint="openai",
                    key_binding=key_binding,
                )
            )
            stream_resp_hdrs: dict[str, str] = {
                "Cache-Control": "no-cache",
                "X-Amortia-Streaming": "bedrock-converse-sse-v1" if is_bedrock_stream else "openai-sse-v1",
                "X-Amortia-Agent-Id": agent_id,
            }
            if s_route is not None:
                stream_resp_hdrs["X-Amortia-Upstream"] = s_route.name
            if s_failed_over_from:
                stream_resp_hdrs["X-Amortia-Failover-From"] = s_failed_over_from
            _apply_attribution_headers(stream_resp_hdrs, attribution)
            _apply_shadow_headers(
                stream_resp_hdrs, local_dec, metric_path=upstream_path, metric_label=model_name or "openai"
            )

            async def _stream_openai() -> AsyncIterator[bytes]:
                st0 = time.perf_counter()
                hasher = hashlib.sha256()
                in_tok = 0
                out_tok = 0
                cached_tok = 0
                reasoning_tok = 0
                est_chunks = 0
                status_code = up_stream.status_code
                s_headers = dict(up_stream.headers)
                ev_decoder = AWSEventStreamDecoder() if is_bedrock_stream else None
                bedrock_req_id = f"bedrock-{now}"
                try:
                    with state.amm_capacity_slot():
                        async with gate_cm:
                            async for chunk in up_stream.aiter_bytes():
                                if not chunk:
                                    continue
                                if is_bedrock_stream and ev_decoder is not None:
                                    for ev_hdrs, ev_payload in ev_decoder.feed(chunk):
                                        if not ev_payload:
                                            continue
                                        try:
                                            ev_obj = json.loads(ev_payload.decode("utf-8", errors="ignore"))
                                        except json.JSONDecodeError:
                                            continue
                                        ev_type = ev_hdrs.get(":event-type", "")
                                        if ev_type == "metadata" or "usage" in ev_obj:
                                            u = ev_obj.get("usage") if isinstance(ev_obj.get("usage"), dict) else {}
                                            in_tok = max(in_tok, int(u.get("inputTokens") or 0))
                                            out_tok = max(out_tok, int(u.get("outputTokens") or 0))
                                        sse_frame = bedrock_converse_stream_event_to_openai_sse(
                                            ev_type,
                                            ev_obj,
                                            model_name=model_name or "bedrock",
                                            req_id=bedrock_req_id,
                                        )
                                        if sse_frame:
                                            est_chunks += 1
                                            hasher.update(sse_frame)
                                            yield sse_frame
                                else:
                                    hasher.update(chunk)
                                    for raw_ln in chunk.decode("utf-8", errors="ignore").splitlines():
                                        ln = raw_ln.strip()
                                        if not ln.startswith("data:"):
                                            continue
                                        data_s = ln[5:].strip()
                                        if not data_s or data_s == "[DONE]":
                                            continue
                                        try:
                                            obj = json.loads(data_s)
                                        except json.JSONDecodeError:
                                            continue
                                        usage = obj.get("usage")
                                        if isinstance(usage, dict):
                                            in_tok = max(in_tok, int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0))
                                            out_tok = max(out_tok, int(usage.get("completion_tokens") or usage.get("output_tokens") or 0))
                                            p_det = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
                                            c_det = usage.get("completion_tokens_details") or usage.get("output_tokens_details") or {}
                                            cached_tok = max(
                                                cached_tok,
                                                int(usage.get("prompt_cache_hit_tokens") or p_det.get("cached_tokens") or 0),
                                            )
                                            reasoning_tok = max(reasoning_tok, int(c_det.get("reasoning_tokens") or 0))
                                        elif obj.get("choices"):
                                            est_chunks += 1
                                    yield chunk
                            if is_bedrock_stream:
                                done_frame = b"data: [DONE]\n\n"
                                hasher.update(done_frame)
                                yield done_frame
                finally:
                    with suppress(Exception):
                        await stream_cm.__aexit__(None, None, None)

                elapsed_s = time.perf_counter() - st0
                eff_out = out_tok if out_tok > 0 else max(1, est_chunks)
                eff_max = voucher.max_call_cost if voucher is not None else max(unit_price * 1000, 10**18)
                metered = state.metering.meter_call(
                    base_unit_price_wei=base_unit_price,
                    max_call_cost_wei=eff_max,
                    tool_name=model_name,
                    req_body=body,
                    resp_json={
                        "model": model_name,
                        "usage": {
                            "prompt_tokens": in_tok,
                            "completion_tokens": eff_out,
                            "prompt_tokens_details": {"cached_tokens": cached_tok},
                        },
                    },
                    upstream_headers=s_headers,
                    upstream_status=status_code,
                    observed_latency_ms=elapsed_s * 1000.0,
                    explicit_output_tokens=eff_out,
                    is_sse=True,
                )
                actual_cost = metered.actual_cost_wei
                actual_usd = state.estimate_call_usd(
                    raw_amount_wei=actual_cost,
                    metered_units=float(metered.billable_units),
                    model=model_name,
                    input_tokens=in_tok,
                    output_tokens=eff_out,
                    cached_tokens=cached_tok,
                )
                state.record_call_utilization(float(metered.billable_units), elapsed_s, client_id=client_addr)
                _record_policy_usage(
                    agent_id, actual_usd=actual_usd, actual_tokens=in_tok + eff_out
                )

                stream_hash = "0x" + hasher.hexdigest()
                if voucher is not None and chan_key is not None:
                    await state.commit_channel_call(chan_key, voucher, actual_cost, existing)
                s_receipt = _emit_llm_audit_receipt(
                    protocol="openai",
                    endpoint_url=s_target_url,
                    request_id=str(body.get("id") or f"oai-{now}"),
                    client_id=client_addr,
                    actual_cost=actual_cost,
                    output_hash=stream_hash,
                    request_payload=body,
                    response_payload={"stream_output_hash": stream_hash},
                    voucher=voucher,
                    model_name=model_name,
                    in_tok=in_tok,
                    out_tok=eff_out,
                    cached_tok=cached_tok,
                    reasoning_tok=reasoning_tok,
                    actual_usd=actual_usd,
                    key_binding=key_binding,
                    output_hash_override=stream_hash,
                    attribution=attribution,
                )
                if voucher is not None and s_receipt is not None:
                    trailer = {
                        **asdict(s_receipt),
                        "input_tokens": in_tok,
                        "output_tokens": eff_out,
                        "cached_tokens": cached_tok,
                        "metered_units": metered.billable_units,
                        "encoded": encode_receipt_header(s_receipt),
                    }
                    yield (
                        "event: econ-receipt\n"
                        f"data: {json.dumps(trailer, sort_keys=True, separators=(',', ':'))}\n\n"
                    ).encode()

                state.metrics.record_request(upstream_path, model_name or "openai", status_code, "stream_ok")

            return StreamingResponse(
                _stream_openai(),
                status_code=up_stream.status_code,
                media_type="text/event-stream",
                headers=stream_resp_hdrs,
            )

        # 3b. Non-streaming OpenAI-compatible JSON passthrough (with failover & Azure/Bedrock cloud IAM)
        t0 = time.perf_counter()
        with state.amm_capacity_slot():
            async with gate_cm:
                up_resp, resp_json, route, target_url, failed_over_from = await _post_json_with_failover(
                    request,
                    endpoint_path=upstream_path,
                    body=body,
                    model_name=model_name,
                    provider_hint="openai",
                    key_binding=key_binding,
                )
        elapsed_s = time.perf_counter() - t0

        eff_max = voucher.max_call_cost if voucher is not None else max(unit_price * 1000, 10**18)
        metered = state.metering.meter_call(
            base_unit_price_wei=base_unit_price,
            max_call_cost_wei=eff_max,
            tool_name=model_name,
            req_body=body,
            resp_json=resp_json,
            upstream_headers=dict(up_resp.headers),
            upstream_status=up_resp.status_code,
            observed_latency_ms=elapsed_s * 1000.0,
        )
        in_tok = metered.usage.input_tokens
        out_tok = metered.usage.output_tokens
        cached_tok = metered.usage.cached_tokens
        reasoning_tok = metered.usage.reasoning_tokens
        actual_cost = metered.actual_cost_wei
        actual_usd = state.estimate_call_usd(
            raw_amount_wei=actual_cost,
            metered_units=float(metered.billable_units),
            model=model_name or str(resp_json.get("model") or ""),
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_tokens=cached_tok,
        )

        state.record_call_utilization(float(metered.billable_units), elapsed_s, client_id=client_addr)
        _record_policy_usage(
            agent_id, actual_usd=actual_usd, actual_tokens=in_tok + out_tok
        )

        output_hash = "0x" + hashlib.sha256(
            json.dumps(resp_json, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        resp_headers: dict[str, str] = {
            "X-Amortia-Agent-Id": agent_id,
            "X-Amortia-Model": model_name or str(resp_json.get("model") or ""),
            "X-Amortia-Input-Tokens": str(in_tok),
            "X-Amortia-Output-Tokens": str(out_tok),
            "X-Amortia-Cached-Tokens": str(cached_tok),
            "X-Amortia-Cost-Usd": f"{actual_usd:.6f}",
            "X-Amortia-Output-Hash": output_hash,
        }
        if route is not None:
            resp_headers["X-Amortia-Upstream"] = route.name
        if failed_over_from:
            resp_headers["X-Amortia-Failover-From"] = failed_over_from
        _apply_attribution_headers(resp_headers, attribution)
        _apply_shadow_headers(
            resp_headers, local_dec, metric_path=upstream_path, metric_label=model_name or "openai"
        )

        if voucher is not None and chan_key is not None:
            try:
                await state.commit_channel_call(chan_key, voucher, actual_cost, existing)
            except ChannelConflictError as exc:
                state.metrics.record_request(upstream_path, model_name or "openai", 402, "402_conflict")
                return JSONResponse(
                    status_code=402,
                    content=state.build_402_payload(f"channel conflict ({exc.code}): {exc}", client_id=client_addr, tool_name=model_name),
                )

        receipt = _emit_llm_audit_receipt(
            protocol="openai",
            endpoint_url=target_url,
            request_id=str(resp_json.get("id") or f"oai-{now}"),
            client_id=client_addr,
            actual_cost=actual_cost,
            output_hash=output_hash,
            request_payload=body,
            response_payload=resp_json,
            voucher=voucher,
            model_name=model_name or str(resp_json.get("model") or ""),
            in_tok=in_tok,
            out_tok=out_tok,
            cached_tok=cached_tok,
            reasoning_tok=reasoning_tok,
            actual_usd=actual_usd,
            key_binding=key_binding,
            attribution=attribution,
        )
        if receipt is not None:
            resp_headers["X-PAYMENT-RESPONSE"] = encode_receipt_header(receipt)

        total_ms = (time.perf_counter() - req_t0) * 1000.0
        upstream_ms = elapsed_s * 1000.0
        state.metrics.record_request(upstream_path, model_name or "openai", up_resp.status_code, "ok")
        state.metrics.record_paid_call(
            path=upstream_path,
            pricing_mode=state.pricing_mode,
            settlement_token=state.settlement_token or "native",
            actual_cost_wei=actual_cost,
            output_tokens=out_tok,
            overhead_ms=max(0.0, total_ms - upstream_ms),
            upstream_ms=upstream_ms,
        )
        return JSONResponse(status_code=up_resp.status_code, content=resp_json, headers=resp_headers)

    @app.get("/v1/models")
    async def proxy_openai_models(request: Request) -> Response:
        _, key_binding, auth_err = _resolve_caller_identity(request)
        if auth_err is not None:
            return auth_err
        base_url, route = _resolve_upstream_target("", provider_hint="openai")
        target_url = join_upstream_url(base_url, "/v1/models")
        fwd_headers, _ = _build_upstream_headers(
            request, provider="openai", route=route, key_binding=key_binding
        )
        up_resp = await _get_upstream_client().get(target_url, headers=fwd_headers)
        return JSONResponse(status_code=up_resp.status_code, content=up_resp.json())

    @app.post("/v1/chat/completions")
    async def proxy_openai_chat_completions(request: Request) -> Response:
        return await _proxy_openai_endpoint(request, "/v1/chat/completions")

    @app.post("/v1/responses")
    async def proxy_openai_responses(request: Request) -> Response:
        return await _proxy_openai_endpoint(request, "/v1/responses")

    @app.post("/v1/embeddings")
    async def proxy_openai_embeddings(request: Request) -> Response:
        """OpenAI-compatible embeddings passthrough for LangChain, LlamaIndex, CrewAI & RAG pipelines."""
        return await _proxy_openai_endpoint(request, "/v1/embeddings")

    @app.post("/v1/images/generations")
    async def proxy_openai_images_generations(request: Request) -> Response:
        """OpenAI-compatible image generation passthrough (/v1/images/generations) with policy & audit."""
        req_t0 = time.perf_counter()
        body: dict[str, Any] = await request.json()
        model_name = str(body.get("model") or "dall-e-3")
        n_images = max(1, int(body.get("n") or 1))
        payment_hdr = request.headers.get("X-PAYMENT")
        agent_id, key_binding, auth_err = _resolve_caller_identity(
            request,
            body_user=str(body.get("user")) if body.get("user") else None,
            has_payment_voucher=bool(payment_hdr),
        )
        if auth_err is not None:
            state.metrics.record_request("/v1/images/generations", model_name, 401, "invalid_api_key")
            return auth_err
        attribution = _extract_attribution(
            request,
            key_binding=key_binding,
            body_user=str(body.get("user")) if body.get("user") else None,
        )
        priority_lane = request.headers.get("X-Amortia-Priority") or None

        img_unit_usd = DEFAULT_IMAGE_RATES_USD.get(model_name.lower(), 0.04)
        for prefix, rate in DEFAULT_IMAGE_RATES_USD.items():
            if model_name.lower().startswith(prefix):
                img_unit_usd = rate
                break

        local_dec: PolicyDecision | None = None
        if state.policy_engine is not None:
            local_dec = state.policy_engine.authorize(
                agent_id,
                tool_name=model_name,
                model=model_name,
                estimated_usd=img_unit_usd * n_images,
                key_binding=key_binding,
            )
            if not local_dec.allowed:
                state.metrics.record_request(
                    "/v1/images/generations", model_name, local_dec.http_status, local_dec.decision.lower()
                )
                return _policy_block_response(local_dec)
            if priority_lane is None and local_dec.priority_lane:
                priority_lane = local_dec.priority_lane
        elif not payment_hdr and not state.openai_allow_policy_only:
            return JSONResponse(
                status_code=402,
                content=state.build_402_payload("missing X-PAYMENT header", tool_name=model_name),
            )

        base_url, route = _resolve_upstream_target(model_name, provider_hint="openai")
        target_url = join_upstream_url(base_url, "/v1/images/generations")
        fwd_headers, query_params = _build_upstream_headers(
            request, provider="openai", route=route, key_binding=key_binding
        )

        t0 = time.perf_counter()
        with state.amm_capacity_slot():
            up_resp = await _get_upstream_client(streaming=False).post(
                target_url, json=body, headers=fwd_headers, params=query_params or None
            )
        elapsed_s = time.perf_counter() - t0
        try:
            resp_json = up_resp.json()
        except ValueError:
            resp_json = {"error": {"message": up_resp.text[:200], "type": "upstream_error"}}

        returned_n = len(resp_json.get("data")) if isinstance(resp_json.get("data"), list) else n_images
        usage_blk = resp_json.get("usage") if isinstance(resp_json.get("usage"), dict) else {}
        in_tok = int(usage_blk.get("input_tokens") or usage_blk.get("prompt_tokens") or 0)
        out_tok = int(usage_blk.get("output_tokens") or usage_blk.get("completion_tokens") or 0)
        if in_tok > 0 or out_tok > 0:
            actual_usd = state.estimate_call_usd(model=model_name, input_tokens=in_tok, output_tokens=out_tok)
        else:
            actual_usd = round(img_unit_usd * max(1, returned_n), 6) if 200 <= up_resp.status_code < 300 else 0.0
        actual_cost = round(actual_usd * state.metering.usd_to_wei_rate)
        _record_policy_usage(agent_id, actual_usd=actual_usd, actual_tokens=in_tok + out_tok)

        output_hash = "0x" + hashlib.sha256(
            json.dumps(resp_json, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        resp_headers: dict[str, str] = {
            "X-Amortia-Agent-Id": agent_id,
            "X-Amortia-Model": model_name,
            "X-Amortia-Cost-Usd": f"{actual_usd:.6f}",
            "X-Amortia-Output-Hash": output_hash,
        }
        if route is not None:
            resp_headers["X-Amortia-Upstream"] = route.name
        _apply_attribution_headers(resp_headers, attribution)
        _apply_shadow_headers(
            resp_headers, local_dec, metric_path="/v1/images/generations", metric_label=model_name
        )
        now = int(time.time())
        receipt = _emit_llm_audit_receipt(
            protocol="openai",
            endpoint_url=target_url,
            request_id=f"img-{now}",
            client_id=agent_id,
            actual_cost=actual_cost,
            output_hash=output_hash,
            request_payload=body,
            response_payload=resp_json,
            voucher=None,
            model_name=model_name,
            in_tok=in_tok,
            out_tok=out_tok,
            cached_tok=0,
            reasoning_tok=0,
            actual_usd=actual_usd,
            key_binding=key_binding,
            attribution=attribution,
        )
        if receipt is not None:
            resp_headers["X-PAYMENT-RESPONSE"] = encode_receipt_header(receipt)
        state.metrics.record_request("/v1/images/generations", model_name, up_resp.status_code, "ok")
        state.metrics.record_paid_call(
            path="/v1/images/generations",
            pricing_mode=state.pricing_mode,
            settlement_token=state.settlement_token or "native",
            actual_cost_wei=actual_cost,
            output_tokens=out_tok,
            overhead_ms=max(0.0, (time.perf_counter() - req_t0 - elapsed_s) * 1000.0),
            upstream_ms=elapsed_s * 1000.0,
        )
        return JSONResponse(status_code=up_resp.status_code, content=resp_json, headers=resp_headers)

    @app.post("/v1/audio/speech")
    async def proxy_openai_audio_speech(request: Request) -> Response:
        """OpenAI-compatible TTS passthrough (/v1/audio/speech) metering input chars & signing audio hash."""
        req_t0 = time.perf_counter()
        body: dict[str, Any] = await request.json()
        model_name = str(body.get("model") or "tts-1")
        input_text = str(body.get("input") or "")
        char_count = len(input_text)
        payment_hdr = request.headers.get("X-PAYMENT")
        agent_id, key_binding, auth_err = _resolve_caller_identity(
            request, has_payment_voucher=bool(payment_hdr)
        )
        if auth_err is not None:
            state.metrics.record_request("/v1/audio/speech", model_name, 401, "invalid_api_key")
            return auth_err
        attribution = _extract_attribution(request, key_binding=key_binding)

        tts_rate = DEFAULT_TTS_USD_PER_1M_CHARS.get(model_name.lower(), 15.0)
        for prefix, rate in DEFAULT_TTS_USD_PER_1M_CHARS.items():
            if model_name.lower().startswith(prefix):
                tts_rate = rate
                break
        est_usd = (char_count * tts_rate) / 1_000_000.0

        local_dec: PolicyDecision | None = None
        if state.policy_engine is not None:
            local_dec = state.policy_engine.authorize(
                agent_id,
                tool_name=model_name,
                model=model_name,
                estimated_usd=est_usd,
                key_binding=key_binding,
            )
            if not local_dec.allowed:
                state.metrics.record_request(
                    "/v1/audio/speech", model_name, local_dec.http_status, local_dec.decision.lower()
                )
                return _policy_block_response(local_dec)
        elif not payment_hdr and not state.openai_allow_policy_only:
            return JSONResponse(
                status_code=402,
                content=state.build_402_payload("missing X-PAYMENT header", tool_name=model_name),
            )

        base_url, route = _resolve_upstream_target(model_name, provider_hint="openai")
        target_url = join_upstream_url(base_url, "/v1/audio/speech")
        fwd_headers, query_params = _build_upstream_headers(
            request, provider="openai", route=route, key_binding=key_binding
        )

        t0 = time.perf_counter()
        with state.amm_capacity_slot():
            up_resp = await _get_upstream_client(streaming=False).post(
                target_url, json=body, headers=fwd_headers, params=query_params or None
            )
        elapsed_s = time.perf_counter() - t0
        raw_audio = up_resp.content
        actual_usd = est_usd if 200 <= up_resp.status_code < 300 else 0.0
        actual_cost = round(actual_usd * state.metering.usd_to_wei_rate)
        _record_policy_usage(agent_id, actual_usd=actual_usd, actual_tokens=char_count)

        output_hash = "0x" + hashlib.sha256(raw_audio).hexdigest()
        resp_headers: dict[str, str] = {
            "X-Amortia-Agent-Id": agent_id,
            "X-Amortia-Model": model_name,
            "X-Amortia-Input-Chars": str(char_count),
            "X-Amortia-Cost-Usd": f"{actual_usd:.6f}",
            "X-Amortia-Output-Hash": output_hash,
        }
        if route is not None:
            resp_headers["X-Amortia-Upstream"] = route.name
        _apply_attribution_headers(resp_headers, attribution)
        _apply_shadow_headers(
            resp_headers, local_dec, metric_path="/v1/audio/speech", metric_label=model_name
        )
        now = int(time.time())
        receipt = _emit_llm_audit_receipt(
            protocol="openai",
            endpoint_url=target_url,
            request_id=f"tts-{now}",
            client_id=agent_id,
            actual_cost=actual_cost,
            output_hash=output_hash,
            request_payload=body,
            response_payload={"audio_bytes": len(raw_audio), "output_hash": output_hash},
            voucher=None,
            model_name=model_name,
            in_tok=char_count,
            out_tok=0,
            cached_tok=0,
            reasoning_tok=0,
            actual_usd=actual_usd,
            key_binding=key_binding,
            output_hash_override=output_hash,
            attribution=attribution,
        )
        if receipt is not None:
            resp_headers["X-PAYMENT-RESPONSE"] = encode_receipt_header(receipt)
        state.metrics.record_request("/v1/audio/speech", model_name, up_resp.status_code, "ok")
        state.metrics.record_paid_call(
            path="/v1/audio/speech",
            pricing_mode=state.pricing_mode,
            settlement_token=state.settlement_token or "native",
            actual_cost_wei=actual_cost,
            output_tokens=0,
            overhead_ms=max(0.0, (time.perf_counter() - req_t0 - elapsed_s) * 1000.0),
            upstream_ms=elapsed_s * 1000.0,
        )
        media_type = up_resp.headers.get("content-type", "audio/mpeg")
        return Response(content=raw_audio, status_code=up_resp.status_code, media_type=media_type, headers=resp_headers)

    async def _proxy_openai_audio_multipart(request: Request, upstream_path: str) -> Response:
        """OpenAI-compatible STT passthrough (/v1/audio/transcriptions & /v1/audio/translations)."""
        req_t0 = time.perf_counter()
        raw_body = await request.body()
        content_type = request.headers.get("content-type", "")
        # Extract `model` from multipart form bytes cleanly without requiring python-multipart
        model_name = "whisper-1"
        decoded_probe = raw_body[:8192].decode("latin-1", errors="ignore")
        marker = 'name="model"'
        pos = decoded_probe.find(marker)
        if pos != -1:
            after = decoded_probe[pos + len(marker) :]
            for sep in ("\r\n\r\n", "\n\n"):
                idx = after.find(sep)
                if idx != -1:
                    val_line = after[idx + len(sep) :].splitlines()[0].strip()
                    if val_line and not val_line.startswith("--"):
                        model_name = val_line
                    break

        payment_hdr = request.headers.get("X-PAYMENT")
        agent_id, key_binding, auth_err = _resolve_caller_identity(
            request, has_payment_voucher=bool(payment_hdr)
        )
        if auth_err is not None:
            state.metrics.record_request(upstream_path, model_name, 401, "invalid_api_key")
            return auth_err
        attribution = _extract_attribution(request, key_binding=key_binding)

        local_dec: PolicyDecision | None = None
        if state.policy_engine is not None:
            local_dec = state.policy_engine.authorize(
                agent_id,
                tool_name=model_name,
                model=model_name,
                estimated_usd=0.0,
                key_binding=key_binding,
            )
            if not local_dec.allowed:
                state.metrics.record_request(
                    upstream_path, model_name, local_dec.http_status, local_dec.decision.lower()
                )
                return _policy_block_response(local_dec)
        elif not payment_hdr and not state.openai_allow_policy_only:
            return JSONResponse(
                status_code=402,
                content=state.build_402_payload("missing X-PAYMENT header", tool_name=model_name),
            )

        base_url, route = _resolve_upstream_target(model_name, provider_hint="openai")
        target_url = join_upstream_url(base_url, upstream_path)
        fwd_headers, query_params = _build_upstream_headers(
            request, provider="openai", route=route, key_binding=key_binding
        )
        if content_type:
            fwd_headers["Content-Type"] = content_type

        t0 = time.perf_counter()
        with state.amm_capacity_slot():
            up_resp = await _get_upstream_client(streaming=False).post(
                target_url, content=raw_body, headers=fwd_headers, params=query_params or None
            )
        elapsed_s = time.perf_counter() - t0
        try:
            resp_json: dict[str, Any] | None = up_resp.json()
        except ValueError:
            resp_json = None

        in_tok = 0
        out_tok = 0
        actual_usd = 0.0
        if isinstance(resp_json, dict) and isinstance(resp_json.get("usage"), dict):
            u = resp_json["usage"]
            in_tok = int(u.get("input_tokens") or u.get("prompt_tokens") or 0)
            out_tok = int(u.get("output_tokens") or u.get("completion_tokens") or 0)
            if in_tok > 0 or out_tok > 0:
                actual_usd = state.estimate_call_usd(model=model_name, input_tokens=in_tok, output_tokens=out_tok)
        if actual_usd == 0.0 and 200 <= up_resp.status_code < 300:
            duration_s = float(resp_json.get("duration") or 0.0) if isinstance(resp_json, dict) else 0.0
            stt_rate = DEFAULT_STT_USD_PER_MIN.get(model_name.lower(), 0.006)
            for prefix, rate in DEFAULT_STT_USD_PER_MIN.items():
                if model_name.lower().startswith(prefix):
                    stt_rate = rate
                    break
            # Default minimum 10s audio chunk if duration omitted (verbose_json includes exact duration)
            actual_usd = round(((duration_s if duration_s > 0 else 10.0) / 60.0) * stt_rate, 6)

        actual_cost = round(actual_usd * state.metering.usd_to_wei_rate)
        _record_policy_usage(agent_id, actual_usd=actual_usd, actual_tokens=in_tok + out_tok)

        req_hash = "0x" + hashlib.sha256(raw_body).hexdigest()
        output_hash = "0x" + hashlib.sha256(up_resp.content).hexdigest()
        resp_headers: dict[str, str] = {
            "X-Amortia-Agent-Id": agent_id,
            "X-Amortia-Model": model_name,
            "X-Amortia-Cost-Usd": f"{actual_usd:.6f}",
            "X-Amortia-Output-Hash": output_hash,
        }
        if route is not None:
            resp_headers["X-Amortia-Upstream"] = route.name
        _apply_attribution_headers(resp_headers, attribution)
        _apply_shadow_headers(resp_headers, local_dec, metric_path=upstream_path, metric_label=model_name)
        now = int(time.time())
        receipt = _emit_llm_audit_receipt(
            protocol="openai",
            endpoint_url=target_url,
            request_id=f"stt-{now}",
            client_id=agent_id,
            actual_cost=actual_cost,
            output_hash=output_hash,
            request_payload={"audio_request_hash": req_hash, "model": model_name, "bytes": len(raw_body)},
            response_payload=resp_json if isinstance(resp_json, dict) else {"output_hash": output_hash},
            voucher=None,
            model_name=model_name,
            in_tok=in_tok,
            out_tok=out_tok,
            cached_tok=0,
            reasoning_tok=0,
            actual_usd=actual_usd,
            key_binding=key_binding,
            output_hash_override=output_hash,
            attribution=attribution,
        )
        if receipt is not None:
            resp_headers["X-PAYMENT-RESPONSE"] = encode_receipt_header(receipt)
        state.metrics.record_request(upstream_path, model_name, up_resp.status_code, "ok")
        state.metrics.record_paid_call(
            path=upstream_path,
            pricing_mode=state.pricing_mode,
            settlement_token=state.settlement_token or "native",
            actual_cost_wei=actual_cost,
            output_tokens=out_tok,
            overhead_ms=max(0.0, (time.perf_counter() - req_t0 - elapsed_s) * 1000.0),
            upstream_ms=elapsed_s * 1000.0,
        )
        if resp_json is not None:
            return JSONResponse(status_code=up_resp.status_code, content=resp_json, headers=resp_headers)
        return Response(
            content=up_resp.content,
            status_code=up_resp.status_code,
            media_type=up_resp.headers.get("content-type", "text/plain"),
            headers=resp_headers,
        )

    @app.post("/v1/audio/transcriptions")
    async def proxy_openai_audio_transcriptions(request: Request) -> Response:
        return await _proxy_openai_audio_multipart(request, "/v1/audio/transcriptions")

    @app.post("/v1/audio/translations")
    async def proxy_openai_audio_translations(request: Request) -> Response:
        return await _proxy_openai_audio_multipart(request, "/v1/audio/translations")

    @app.post("/v1/messages/count_tokens")
    async def proxy_anthropic_count_tokens(request: Request) -> Response:
        """Native Anthropic Messages token-counting passthrough."""
        body: dict[str, Any] = await request.json()
        model_name = str(body.get("model") or "")
        _, key_binding, auth_err = _resolve_caller_identity(request)
        if auth_err is not None:
            return auth_err
        base_url, route = _resolve_upstream_target(model_name, provider_hint="anthropic")
        target_url = join_upstream_url(base_url, "/v1/messages/count_tokens")
        fwd_headers, _ = _build_upstream_headers(
            request, provider="anthropic", route=route, key_binding=key_binding
        )
        up_resp = await _get_upstream_client().post(target_url, json=body, headers=fwd_headers)
        return JSONResponse(status_code=up_resp.status_code, content=up_resp.json())

    @app.post("/v1/messages")
    async def proxy_anthropic_messages(request: Request) -> Response:
        """Native Anthropic Claude Messages API passthrough (Claude Code & Anthropic SDKs).

        Point ``ANTHROPIC_BASE_URL=http://localhost:8080`` to enforce spend caps, model allowlists,
        Virtual API Keys, upstream ``ANTHROPIC_API_KEY`` injection, prompt-cache token accounting,
        and signed SHA-256 / Parquet / S3 WORM audit trails with zero client changes.
        """
        req_t0 = time.perf_counter()
        body: dict[str, Any] = await request.json()
        model_name = str(body.get("model") or "")
        wants_stream = bool(body.get("stream", False))
        payment_hdr = request.headers.get("X-PAYMENT")
        meta_user = (
            str(body["metadata"].get("user_id"))
            if isinstance(body.get("metadata"), dict) and body["metadata"].get("user_id")
            else None
        )
        agent_id, key_binding, auth_err = _resolve_caller_identity(
            request, body_user=meta_user, has_payment_voucher=bool(payment_hdr)
        )
        if auth_err is not None:
            state.metrics.record_request("/v1/messages", model_name or "anthropic", 401, "invalid_api_key")
            return auth_err
        attribution = _extract_attribution(request, key_binding=key_binding, body_user=meta_user)
        priority_lane = request.headers.get("X-Amortia-Priority") or None

        local_dec: PolicyDecision | None = None
        if state.policy_engine is not None:
            est_max_tok = int(body.get("max_tokens") or 0)
            est_usd = state.estimate_call_usd(
                model=model_name,
                input_tokens=0,
                output_tokens=est_max_tok,
                raw_amount_wei=state.current_unit_price_wei(client_id=agent_id, tool_name=model_name),
            )
            local_dec = state.policy_engine.authorize(
                agent_id,
                tool_name=model_name,
                model=model_name,
                estimated_usd=est_usd,
                estimated_tokens=est_max_tok,
                key_binding=key_binding,
            )
            if not local_dec.allowed:
                state.metrics.record_request(
                    "/v1/messages", model_name or "anthropic", local_dec.http_status, local_dec.decision.lower()
                )
                return _policy_block_response(local_dec)
            if priority_lane is None and local_dec.priority_lane:
                priority_lane = local_dec.priority_lane
        elif not payment_hdr and not state.openai_allow_policy_only:
            return JSONResponse(
                status_code=402,
                content=state.build_402_payload("missing X-PAYMENT header", tool_name=model_name),
            )

        now = int(time.time())
        base_unit_price = state.base_unit_price_wei(client_id=agent_id, priority_lane=priority_lane)
        unit_price = state.metering.effective_unit_price_wei(base_unit_price, model_name)

        if state.priority_gate is not None:
            if isinstance(state.pricing_engine, PriorityLaneController):
                resolved_lane = state.pricing_engine.resolve_lane(priority_lane)
                gate_cm: Any = state.priority_gate.acquire(
                    rank=resolved_lane.rank,
                    tip_wei=state.current_min_tip_wei(priority_lane=priority_lane),
                )
            else:
                gate_cm = state.priority_gate.acquire(rank=1, tip_wei=0)
        else:
            gate_cm = nullcontext()

        if wants_stream:
            stream_cm, up_stream, s_route, s_target_url, s_failed_over_from, _ = (
                await _open_stream_with_failover(
                    request,
                    endpoint_path="/v1/messages",
                    body=body,
                    model_name=model_name,
                    provider_hint="anthropic",
                    key_binding=key_binding,
                )
            )
            stream_hdrs: dict[str, str] = {
                "Cache-Control": "no-cache",
                "X-Amortia-Streaming": "anthropic-sse-v1",
                "X-Amortia-Agent-Id": agent_id,
            }
            if s_route is not None:
                stream_hdrs["X-Amortia-Upstream"] = s_route.name
            if s_failed_over_from:
                stream_hdrs["X-Amortia-Failover-From"] = s_failed_over_from
            _apply_attribution_headers(stream_hdrs, attribution)
            _apply_shadow_headers(
                stream_hdrs, local_dec, metric_path="/v1/messages", metric_label=model_name or "anthropic"
            )

            async def _stream_anthropic() -> AsyncIterator[bytes]:
                st0 = time.perf_counter()
                hasher = hashlib.sha256()
                in_tok = 0
                out_tok = 0
                cached_tok = 0
                msg_id = f"msg-{now}"
                status_code = up_stream.status_code
                s_headers = dict(up_stream.headers)
                try:
                    with state.amm_capacity_slot():
                        async with gate_cm:
                            async for chunk in up_stream.aiter_bytes():
                                if not chunk:
                                    continue
                                hasher.update(chunk)
                                for raw_ln in chunk.decode("utf-8", errors="ignore").splitlines():
                                    ln = raw_ln.strip()
                                    if not ln.startswith("data:"):
                                        continue
                                    data_s = ln[5:].strip()
                                    if not data_s:
                                        continue
                                    try:
                                        obj = json.loads(data_s)
                                    except json.JSONDecodeError:
                                        continue
                                    ev_type = obj.get("type")
                                    if ev_type == "message_start" and isinstance(obj.get("message"), dict):
                                        msg = obj["message"]
                                        if msg.get("id"):
                                            msg_id = str(msg["id"])
                                        u = msg.get("usage")
                                        if isinstance(u, dict):
                                            c_read = int(u.get("cache_read_input_tokens") or 0)
                                            c_create = int(u.get("cache_creation_input_tokens") or 0)
                                            in_tok = max(in_tok, int(u.get("input_tokens") or 0) + c_read + c_create)
                                            cached_tok = max(cached_tok, c_read)
                                            out_tok = max(out_tok, int(u.get("output_tokens") or 0))
                                    elif ev_type == "message_delta" and isinstance(obj.get("usage"), dict):
                                        out_tok = max(out_tok, int(obj["usage"].get("output_tokens") or 0))
                                yield chunk
                finally:
                    with suppress(Exception):
                        await stream_cm.__aexit__(None, None, None)

                elapsed_s = time.perf_counter() - st0
                eff_max = max(unit_price * 1000, 10**18)
                metered = state.metering.meter_call(
                    base_unit_price_wei=base_unit_price,
                    max_call_cost_wei=eff_max,
                    tool_name=model_name,
                    req_body=body,
                    resp_json={
                        "model": model_name,
                        "usage": {
                            "input_tokens": in_tok,
                            "cache_read_input_tokens": cached_tok,
                            "output_tokens": out_tok,
                        },
                    },
                    upstream_headers=s_headers,
                    upstream_status=status_code,
                    observed_latency_ms=elapsed_s * 1000.0,
                    explicit_output_tokens=max(1, out_tok),
                    is_sse=True,
                )
                actual_usd = state.estimate_call_usd(
                    raw_amount_wei=metered.actual_cost_wei,
                    metered_units=float(metered.billable_units),
                    model=model_name,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    cached_tokens=cached_tok,
                )
                state.record_call_utilization(float(metered.billable_units), elapsed_s, client_id=agent_id)
                _record_policy_usage(
                    agent_id, actual_usd=actual_usd, actual_tokens=in_tok + out_tok
                )
                stream_hash = "0x" + hasher.hexdigest()
                _emit_llm_audit_receipt(
                    protocol="anthropic",
                    endpoint_url=s_target_url,
                    request_id=msg_id,
                    client_id=agent_id,
                    actual_cost=metered.actual_cost_wei,
                    output_hash=stream_hash,
                    request_payload=body,
                    response_payload={"stream_output_hash": stream_hash},
                    voucher=None,
                    model_name=model_name,
                    in_tok=in_tok,
                    out_tok=out_tok,
                    cached_tok=cached_tok,
                    reasoning_tok=0,
                    actual_usd=actual_usd,
                    key_binding=key_binding,
                    output_hash_override=stream_hash,
                    attribution=attribution,
                )
                state.metrics.record_request("/v1/messages", model_name or "anthropic", status_code, "stream_ok")

            return StreamingResponse(
                _stream_anthropic(),
                status_code=up_stream.status_code,
                media_type="text/event-stream",
                headers=stream_hdrs,
            )

        t0 = time.perf_counter()
        with state.amm_capacity_slot():
            async with gate_cm:
                up_resp, resp_json, route, target_url, failed_over_from = await _post_json_with_failover(
                    request,
                    endpoint_path="/v1/messages",
                    body=body,
                    model_name=model_name,
                    provider_hint="anthropic",
                    key_binding=key_binding,
                )
        elapsed_s = time.perf_counter() - t0

        eff_max = max(unit_price * 1000, 10**18)
        # Normalize Anthropic native usage (where input_tokens excludes cache_read/cache_creation)
        norm_anth_resp = dict(resp_json) if isinstance(resp_json, dict) else {}
        if isinstance(norm_anth_resp.get("usage"), dict):
            u_raw = dict(norm_anth_resp["usage"])
            c_read = max(0, int(u_raw.get("cache_read_input_tokens") or 0))
            c_create = max(0, int(u_raw.get("cache_creation_input_tokens") or 0))
            if c_read > 0 or c_create > 0:
                u_raw["input_tokens"] = max(0, int(u_raw.get("input_tokens") or 0)) + c_read + c_create
                norm_anth_resp["usage"] = u_raw
        metered = state.metering.meter_call(
            base_unit_price_wei=base_unit_price,
            max_call_cost_wei=eff_max,
            tool_name=model_name,
            req_body=body,
            resp_json=norm_anth_resp,
            upstream_headers=dict(up_resp.headers),
            upstream_status=up_resp.status_code,
            observed_latency_ms=elapsed_s * 1000.0,
        )
        in_tok = metered.usage.input_tokens
        out_tok = metered.usage.output_tokens
        cached_tok = metered.usage.cached_tokens
        actual_usd = state.estimate_call_usd(
            raw_amount_wei=metered.actual_cost_wei,
            metered_units=float(metered.billable_units),
            model=model_name or str(resp_json.get("model") or ""),
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_tokens=cached_tok,
        )
        state.record_call_utilization(float(metered.billable_units), elapsed_s, client_id=agent_id)
        _record_policy_usage(
            agent_id, actual_usd=actual_usd, actual_tokens=in_tok + out_tok
        )

        output_hash = "0x" + hashlib.sha256(
            json.dumps(resp_json, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        resp_headers: dict[str, str] = {
            "X-Amortia-Agent-Id": agent_id,
            "X-Amortia-Model": model_name or str(resp_json.get("model") or ""),
            "X-Amortia-Input-Tokens": str(in_tok),
            "X-Amortia-Output-Tokens": str(out_tok),
            "X-Amortia-Cached-Tokens": str(cached_tok),
            "X-Amortia-Cost-Usd": f"{actual_usd:.6f}",
            "X-Amortia-Output-Hash": output_hash,
        }
        if route is not None:
            resp_headers["X-Amortia-Upstream"] = route.name
        if failed_over_from:
            resp_headers["X-Amortia-Failover-From"] = failed_over_from
        _apply_attribution_headers(resp_headers, attribution)
        _apply_shadow_headers(
            resp_headers, local_dec, metric_path="/v1/messages", metric_label=model_name or "anthropic"
        )
        receipt = _emit_llm_audit_receipt(
            protocol="anthropic",
            endpoint_url=target_url,
            request_id=str(resp_json.get("id") or f"msg-{now}"),
            client_id=agent_id,
            actual_cost=metered.actual_cost_wei,
            output_hash=output_hash,
            request_payload=body,
            response_payload=resp_json,
            voucher=None,
            model_name=model_name or str(resp_json.get("model") or ""),
            in_tok=in_tok,
            out_tok=out_tok,
            cached_tok=cached_tok,
            reasoning_tok=0,
            actual_usd=actual_usd,
            key_binding=key_binding,
            attribution=attribution,
        )
        if receipt is not None:
            resp_headers["X-PAYMENT-RESPONSE"] = encode_receipt_header(receipt)

        total_ms = (time.perf_counter() - req_t0) * 1000.0
        upstream_ms = elapsed_s * 1000.0
        state.metrics.record_request("/v1/messages", model_name or "anthropic", up_resp.status_code, "ok")
        state.metrics.record_paid_call(
            path="/v1/messages",
            pricing_mode=state.pricing_mode,
            settlement_token=state.settlement_token or "native",
            actual_cost_wei=metered.actual_cost_wei,
            output_tokens=out_tok,
            overhead_ms=max(0.0, total_ms - upstream_ms),
            upstream_ms=upstream_ms,
        )
        return JSONResponse(status_code=up_resp.status_code, content=resp_json, headers=resp_headers)

    @app.post("/v1beta/models/{model_and_action:path}")
    async def proxy_gemini_generate(request: Request, model_and_action: str) -> Response:
        """Native Google Gemini API passthrough (:generateContent & :streamGenerateContent).

        Works out of the box with ``google-genai`` SDKs via
        ``Client(http_options={'base_url': 'http://localhost:8080'})``, parsing
        ``usageMetadata.{promptTokenCount, candidatesTokenCount, cachedContentTokenCount, thoughtsTokenCount}``.
        """
        req_t0 = time.perf_counter()
        body: dict[str, Any] = await request.json()
        model_name, _, action = model_and_action.partition(":")
        wants_stream = action == "streamGenerateContent"
        payment_hdr = request.headers.get("X-PAYMENT")
        agent_id, key_binding, auth_err = _resolve_caller_identity(
            request, has_payment_voucher=bool(payment_hdr)
        )
        if auth_err is not None:
            state.metrics.record_request("/v1beta/models", model_name or "gemini", 401, "invalid_api_key")
            return auth_err
        attribution = _extract_attribution(request, key_binding=key_binding)
        priority_lane = request.headers.get("X-Amortia-Priority") or None

        local_dec: PolicyDecision | None = None
        if state.policy_engine is not None:
            gen_cfg = body.get("generationConfig") if isinstance(body.get("generationConfig"), dict) else {}
            est_max_tok = int(gen_cfg.get("maxOutputTokens") or 0)
            est_usd = state.estimate_call_usd(
                model=model_name,
                input_tokens=0,
                output_tokens=est_max_tok,
                raw_amount_wei=state.current_unit_price_wei(client_id=agent_id, tool_name=model_name),
            )
            local_dec = state.policy_engine.authorize(
                agent_id,
                tool_name=model_name,
                model=model_name,
                estimated_usd=est_usd,
                estimated_tokens=est_max_tok,
                key_binding=key_binding,
            )
            if not local_dec.allowed:
                state.metrics.record_request(
                    "/v1beta/models", model_name or "gemini", local_dec.http_status, local_dec.decision.lower()
                )
                return _policy_block_response(local_dec)
            if priority_lane is None and local_dec.priority_lane:
                priority_lane = local_dec.priority_lane
        elif not payment_hdr and not state.openai_allow_policy_only:
            return JSONResponse(
                status_code=402,
                content=state.build_402_payload("missing X-PAYMENT header", tool_name=model_name),
            )

        upstream_path = f"/v1beta/models/{model_and_action}"
        now = int(time.time())
        base_unit_price = state.base_unit_price_wei(client_id=agent_id, priority_lane=priority_lane)
        unit_price = state.metering.effective_unit_price_wei(base_unit_price, model_name)

        if state.priority_gate is not None:
            if isinstance(state.pricing_engine, PriorityLaneController):
                resolved_lane = state.pricing_engine.resolve_lane(priority_lane)
                gate_cm: Any = state.priority_gate.acquire(
                    rank=resolved_lane.rank,
                    tip_wei=state.current_min_tip_wei(priority_lane=priority_lane),
                )
            else:
                gate_cm = state.priority_gate.acquire(rank=1, tip_wei=0)
        else:
            gate_cm = nullcontext()

        if wants_stream:
            is_sse = request.query_params.get("alt", "").lower() == "sse"
            stream_cm, up_stream, s_route, s_target_url, s_failed_over_from, _ = (
                await _open_stream_with_failover(
                    request,
                    endpoint_path=upstream_path,
                    body=body,
                    model_name=model_name,
                    provider_hint="gemini",
                    key_binding=key_binding,
                    gemini_action=action or "streamGenerateContent",
                    force_sse_query=is_sse,
                )
            )
            stream_hdrs: dict[str, str] = {
                "Cache-Control": "no-cache",
                "X-Amortia-Streaming": "gemini-sse-v1" if is_sse else "gemini-json-stream-v1",
                "X-Amortia-Agent-Id": agent_id,
            }
            if s_route is not None:
                stream_hdrs["X-Amortia-Upstream"] = s_route.name
            if s_failed_over_from:
                stream_hdrs["X-Amortia-Failover-From"] = s_failed_over_from
            _apply_attribution_headers(stream_hdrs, attribution)
            _apply_shadow_headers(
                stream_hdrs, local_dec, metric_path="/v1beta/models", metric_label=model_name or "gemini"
            )

            async def _stream_gemini() -> AsyncIterator[bytes]:
                st0 = time.perf_counter()
                hasher = hashlib.sha256()
                in_tok = 0
                out_tok = 0
                cached_tok = 0
                thoughts_tok = 0
                status_code = up_stream.status_code
                s_headers = dict(up_stream.headers)
                try:
                    with state.amm_capacity_slot():
                        async with gate_cm:
                            async for chunk in up_stream.aiter_bytes():
                                if not chunk:
                                    continue
                                hasher.update(chunk)
                                for raw_ln in chunk.decode("utf-8", errors="ignore").splitlines():
                                    ln = raw_ln.strip()
                                    if ln.startswith("data:"):
                                        ln = ln[5:].strip()
                                    if not ln or not ln.startswith("{"):
                                        continue
                                    try:
                                        obj = json.loads(ln)
                                    except json.JSONDecodeError:
                                        continue
                                    um = obj.get("usageMetadata")
                                    if isinstance(um, dict):
                                        in_tok = max(in_tok, int(um.get("promptTokenCount") or 0))
                                        cand_t = int(um.get("candidatesTokenCount") or 0)
                                        th_t = int(um.get("thoughtsTokenCount") or 0)
                                        thoughts_tok = max(thoughts_tok, th_t)
                                        out_tok = max(out_tok, cand_t + th_t)
                                        cached_tok = max(cached_tok, int(um.get("cachedContentTokenCount") or 0))
                                yield chunk
                finally:
                    with suppress(Exception):
                        await stream_cm.__aexit__(None, None, None)

                elapsed_s = time.perf_counter() - st0
                eff_max = max(unit_price * 1000, 10**18)
                metered = state.metering.meter_call(
                    base_unit_price_wei=base_unit_price,
                    max_call_cost_wei=eff_max,
                    tool_name=model_name,
                    req_body=body,
                    resp_json={
                        "model": model_name,
                        "usageMetadata": {
                            "promptTokenCount": in_tok,
                            "candidatesTokenCount": max(0, out_tok - thoughts_tok),
                            "thoughtsTokenCount": thoughts_tok,
                            "cachedContentTokenCount": cached_tok,
                        },
                    },
                    upstream_headers=s_headers,
                    upstream_status=status_code,
                    observed_latency_ms=elapsed_s * 1000.0,
                    explicit_output_tokens=max(1, out_tok),
                    is_sse=True,
                )
                actual_usd = state.estimate_call_usd(
                    raw_amount_wei=metered.actual_cost_wei,
                    metered_units=float(metered.billable_units),
                    model=model_name,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    cached_tokens=cached_tok,
                )
                state.record_call_utilization(float(metered.billable_units), elapsed_s, client_id=agent_id)
                _record_policy_usage(
                    agent_id, actual_usd=actual_usd, actual_tokens=in_tok + out_tok
                )
                stream_hash = "0x" + hasher.hexdigest()
                _emit_llm_audit_receipt(
                    protocol="gemini",
                    endpoint_url=s_target_url,
                    request_id=f"gem-{now}",
                    client_id=agent_id,
                    actual_cost=metered.actual_cost_wei,
                    output_hash=stream_hash,
                    request_payload=body,
                    response_payload={"stream_output_hash": stream_hash},
                    voucher=None,
                    model_name=model_name,
                    in_tok=in_tok,
                    out_tok=out_tok,
                    cached_tok=cached_tok,
                    reasoning_tok=thoughts_tok,
                    actual_usd=actual_usd,
                    key_binding=key_binding,
                    output_hash_override=stream_hash,
                    attribution=attribution,
                )
                state.metrics.record_request("/v1beta/models", model_name or "gemini", status_code, "stream_ok")

            return StreamingResponse(
                _stream_gemini(),
                status_code=up_stream.status_code,
                media_type="text/event-stream" if is_sse else "application/json",
                headers=stream_hdrs,
            )

        t0 = time.perf_counter()
        with state.amm_capacity_slot():
            async with gate_cm:
                up_resp, resp_json, route, target_url, failed_over_from = await _post_json_with_failover(
                    request,
                    endpoint_path=upstream_path,
                    body=body,
                    model_name=model_name,
                    provider_hint="gemini",
                    key_binding=key_binding,
                    gemini_action=action or "generateContent",
                )
        elapsed_s = time.perf_counter() - t0

        eff_max = max(unit_price * 1000, 10**18)
        metered_resp = dict(resp_json) if isinstance(resp_json, dict) else {}
        if "model" not in metered_resp and model_name:
            metered_resp["model"] = model_name
        metered = state.metering.meter_call(
            base_unit_price_wei=base_unit_price,
            max_call_cost_wei=eff_max,
            tool_name=model_name,
            req_body=body,
            resp_json=metered_resp,
            upstream_headers=dict(up_resp.headers),
            upstream_status=up_resp.status_code,
            observed_latency_ms=elapsed_s * 1000.0,
        )
        in_tok = metered.usage.input_tokens
        out_tok = metered.usage.output_tokens
        cached_tok = metered.usage.cached_tokens
        reasoning_tok = metered.usage.reasoning_tokens
        actual_usd = state.estimate_call_usd(
            raw_amount_wei=metered.actual_cost_wei,
            metered_units=float(metered.billable_units),
            model=model_name,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_tokens=cached_tok,
        )
        state.record_call_utilization(float(metered.billable_units), elapsed_s, client_id=agent_id)
        _record_policy_usage(
            agent_id, actual_usd=actual_usd, actual_tokens=in_tok + out_tok
        )

        output_hash = "0x" + hashlib.sha256(
            json.dumps(resp_json, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        resp_headers: dict[str, str] = {
            "X-Amortia-Agent-Id": agent_id,
            "X-Amortia-Model": model_name,
            "X-Amortia-Input-Tokens": str(in_tok),
            "X-Amortia-Output-Tokens": str(out_tok),
            "X-Amortia-Cached-Tokens": str(cached_tok),
            "X-Amortia-Reasoning-Tokens": str(reasoning_tok),
            "X-Amortia-Cost-Usd": f"{actual_usd:.6f}",
            "X-Amortia-Output-Hash": output_hash,
        }
        if route is not None:
            resp_headers["X-Amortia-Upstream"] = route.name
        if failed_over_from:
            resp_headers["X-Amortia-Failover-From"] = failed_over_from
        _apply_attribution_headers(resp_headers, attribution)
        _apply_shadow_headers(
            resp_headers, local_dec, metric_path="/v1beta/models", metric_label=model_name or "gemini"
        )
        receipt = _emit_llm_audit_receipt(
            protocol="gemini",
            endpoint_url=target_url,
            request_id=str((resp_json.get("responseId") if isinstance(resp_json, dict) else None) or f"gem-{now}"),
            client_id=agent_id,
            actual_cost=metered.actual_cost_wei,
            output_hash=output_hash,
            request_payload=body,
            response_payload=resp_json if isinstance(resp_json, dict) else {"raw": str(resp_json)},
            voucher=None,
            model_name=model_name,
            in_tok=in_tok,
            out_tok=out_tok,
            cached_tok=cached_tok,
            reasoning_tok=reasoning_tok,
            actual_usd=actual_usd,
            key_binding=key_binding,
            attribution=attribution,
        )
        if receipt is not None:
            resp_headers["X-PAYMENT-RESPONSE"] = encode_receipt_header(receipt)

        total_ms = (time.perf_counter() - req_t0) * 1000.0
        upstream_ms = elapsed_s * 1000.0
        state.metrics.record_request("/v1beta/models", model_name or "gemini", up_resp.status_code, "ok")
        state.metrics.record_paid_call(
            path="/v1beta/models",
            pricing_mode=state.pricing_mode,
            settlement_token=state.settlement_token or "native",
            actual_cost_wei=metered.actual_cost_wei,
            output_tokens=out_tok,
            overhead_ms=max(0.0, total_ms - upstream_ms),
            upstream_ms=upstream_ms,
        )
        return JSONResponse(status_code=up_resp.status_code, content=resp_json, headers=resp_headers)

    @app.get("/metrics")
    async def prometheus_metrics() -> PlainTextResponse:
        """Expose Prometheus / OpenMetrics text-format telemetry for Grafana & Alertmanager."""
        return PlainTextResponse(
            content=state.metrics.render_prometheus(state),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    @app.get("/.well-known/did.json")
    async def well_known_did(request: Request) -> dict[str, Any]:
        """Expose a W3C DID Core v1.0 document binding the agent's ERC-8004 DID to its EVM key."""
        base = str(request.base_url).rstrip("/")
        return build_did_document(
            did=state.agent_did,
            owner_address=state.provider_address,
            service_endpoint=base,
            agent_card_uri=f"{base}/.well-known/agent.json",
        )

    @app.get("/econ/status")
    async def econ_status() -> dict[str, Any]:
        return {
            **state.build_x_econ_metadata(),
            "storage_backend": state.store.backend_name,
            "distributed_storage": state.store.is_distributed,
            "shared_amm_coordination": state.store.supports_shared_amm,
            "postgres_pooled": (
                state.store.pooled if isinstance(state.store, PostgresVoucherStore) else False
            ),
            "audit_sink": state.audit_ledger.uri if state.audit_ledger is not None else None,
            "active_channels": len(state.channels),
            "total_metered_wei": sum(c.cumulative_metered_wei for c in state.channels.values()),
            "total_settled_wei": sum(c.last_settled_wei for c in state.channels.values()),
        }

    @app.get("/.well-known/agent.json")
    async def proxy_agent_card() -> Response:
        """Non-invasively inject live x-econ pricing/trust metadata into an upstream A2A Agent Card."""
        upstream_resp = await _get_upstream_client().get(f"{state.upstream_url}/.well-known/agent.json")
        card = upstream_resp.json()
        card["x-econ"] = state.build_x_econ_metadata()
        return JSONResponse(status_code=upstream_resp.status_code, content=card)

    def _extract_mcp_headers(request: Request) -> dict[str, str]:
        out: dict[str, str] = {}
        for h_in, h_out in (
            ("mcp-session-id", "Mcp-Session-Id"),
            ("mcp-protocol-version", "MCP-Protocol-Version"),
            ("last-event-id", "Last-Event-ID"),
            ("authorization", "Authorization"),
            ("accept", "Accept"),
            ("traceparent", "traceparent"),
        ):
            val = request.headers.get(h_in)
            if val:
                out[h_out] = val
        return out

    def _copy_mcp_response_headers(upstream_headers: Any) -> dict[str, str]:
        out: dict[str, str] = {}
        for h_in, h_out in (
            ("mcp-session-id", "Mcp-Session-Id"),
            ("mcp-protocol-version", "MCP-Protocol-Version"),
        ):
            val = upstream_headers.get(h_in)
            if val:
                out[h_out] = val
        return out

    @app.get("/mcp")
    async def proxy_mcp_sse_stream(request: Request) -> Response:
        """MCP Streamable HTTP (2025-03-26) server-initiated SSE stream passthrough."""
        fwd_headers = _extract_mcp_headers(request)
        if "Accept" not in fwd_headers:
            fwd_headers["Accept"] = "text/event-stream"

        sc = _get_upstream_client(streaming=True)
        req_cm = sc.stream("GET", f"{state.upstream_url}/mcp", headers=fwd_headers)
        up_stream = await req_cm.__aenter__()
        resp_hdrs = _copy_mcp_response_headers(up_stream.headers)
        ctype = up_stream.headers.get("content-type", "")
        if "text/event-stream" not in ctype.lower():
            raw_body = await up_stream.aread()
            status_code = up_stream.status_code
            await req_cm.__aexit__(None, None, None)
            return Response(
                content=raw_body,
                status_code=status_code,
                media_type=ctype or "application/json",
                headers=resp_hdrs,
            )

        async def _relay_mcp_sse() -> AsyncIterator[bytes]:
            try:
                async for chunk in up_stream.aiter_bytes():
                    if chunk:
                        yield chunk
            finally:
                await req_cm.__aexit__(None, None, None)

        return StreamingResponse(
            _relay_mcp_sse(),
            status_code=up_stream.status_code,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", **resp_hdrs},
        )

    @app.delete("/mcp")
    async def proxy_mcp_delete_session(request: Request) -> Response:
        """MCP Streamable HTTP (2025-03-26) session teardown passthrough."""
        fwd_headers = _extract_mcp_headers(request)
        upstream_resp = await _get_upstream_client().delete(
            f"{state.upstream_url}/mcp", headers=fwd_headers or None
        )
        resp_hdrs = _copy_mcp_response_headers(upstream_resp.headers)
        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            media_type=upstream_resp.headers.get("content-type") or None,
            headers=resp_hdrs,
        )

    @app.post("/mcp")
    async def proxy_mcp(request: Request) -> Response:
        body: dict[str, Any] = await request.json()
        if body.get("method", "") != "tools/call":
            fwd_headers = _extract_mcp_headers(request)
            upstream_resp = await _get_upstream_client().post(
                f"{state.upstream_url}/mcp", json=body, headers=fwd_headers or None
            )
            resp_hdrs = _copy_mcp_response_headers(upstream_resp.headers)
            if not upstream_resp.content:
                return Response(
                    content=b"",
                    status_code=upstream_resp.status_code,
                    headers=resp_hdrs,
                )
            try:
                return JSONResponse(
                    status_code=upstream_resp.status_code,
                    content=upstream_resp.json(),
                    headers=resp_hdrs,
                )
            except ValueError:
                return Response(
                    content=upstream_resp.content,
                    status_code=upstream_resp.status_code,
                    media_type=upstream_resp.headers.get("content-type") or "text/plain",
                    headers=resp_hdrs,
                )
        return await _proxy_paid_jsonrpc(request, "/mcp")

    @app.post("/a2a")
    async def proxy_a2a(request: Request) -> Response:
        body: dict[str, Any] = await request.json()
        if body.get("method", "") not in ("tasks/send", "tasks/sendSubscribe", "message/stream"):
            upstream_resp = await _get_upstream_client().post(f"{state.upstream_url}/a2a", json=body)
            return JSONResponse(status_code=upstream_resp.status_code, content=upstream_resp.json())
        return await _proxy_paid_jsonrpc(request, "/a2a")

    @app.post("/admin/settle")
    async def settle_on_chain(request: Request) -> Any:
        auth_err = _require_admin_auth(request)
        if auth_err is not None:
            return auth_err
        with obs.start_span(
            "amortia.proxy.admin.settle",
            attributes={"econ.chain_id": state.chain_id, "econ.provider": state.provider_address},
        ) as settle_span:
            if not state.rpc_url:
                settle_span.set_attribute("econ.settled", False)
                obs.log_event("admin_settle", settled=False, error="rpc_url not configured")
                return {"settled": False, "error": "rpc_url not configured"}

            pending = [
                entry
                for entry in state.channels.values()
                if entry.cumulative_metered_wei > entry.last_settled_wei
            ]
            if not pending:
                settle_span.set_attributes({"econ.settled": True, "econ.channels_settled": 0, "econ.delta_wei": 0})
                obs.log_event("admin_settle", settled=True, channels_settled=0, delta_wei=0)
                return {"settled": True, "channels_settled": 0, "delta_wei": 0}

            w3 = Web3(Web3.HTTPProvider(state.rpc_url))
            contract = w3.eth.contract(address=state.settlement_contract, abi=ESCROW_SETTLE_ABI)

            actual_totals = [e.cumulative_metered_wei for e in pending]
            signatures = [bytes.fromhex(e.latest_voucher.signature.removeprefix("0x")) for e in pending]

            if state.settlement_token:
                token_voucher_tuples = [
                    (
                        Web3.to_checksum_address(e.latest_voucher.client),
                        Web3.to_checksum_address(e.latest_voucher.provider),
                        state.settlement_token,
                        e.latest_voucher.channel_id,
                        e.latest_voucher.cumulative_authorized,
                        e.latest_voucher.max_call_cost,
                        e.latest_voucher.nonce,
                        e.latest_voucher.expiry,
                    )
                    for e in pending
                ]
                settle_fn = contract.functions.settleBatchToken(
                    token_voucher_tuples, actual_totals, signatures
                )
            else:
                voucher_tuples = [
                    (
                        Web3.to_checksum_address(e.latest_voucher.client),
                        Web3.to_checksum_address(e.latest_voucher.provider),
                        e.latest_voucher.channel_id,
                        e.latest_voucher.cumulative_authorized,
                        e.latest_voucher.max_call_cost,
                        e.latest_voucher.nonce,
                        e.latest_voucher.expiry,
                    )
                    for e in pending
                ]
                settle_fn = contract.functions.settleBatch(voucher_tuples, actual_totals, signatures)

            tx = settle_fn.build_transaction(
                {
                    "from": state.provider_address,
                    "nonce": w3.eth.get_transaction_count(state.provider_address),
                    "gas": 500_000,
                    "gasPrice": w3.eth.gas_price,
                    "chainId": state.chain_id,
                }
            )
            signed_tx = w3.eth.account.sign_transaction(tx, private_key=state.provider_private_key)
            tx_hash = w3.eth.send_raw_transaction(signed_tx.raw_transaction)
            tx_receipt = w3.eth.wait_for_transaction_receipt(tx_hash)
            if tx_receipt.status != 1:
                state.metrics.record_settlement(status="reverted", gas_used=tx_receipt.gasUsed)
                raise RuntimeError(f"settleBatch reverted: {tx_hash.hex()}")

            state.metrics.record_settlement(status="ok", gas_used=tx_receipt.gasUsed)
            total_delta = 0
            for e in pending:
                total_delta += e.cumulative_metered_wei - e.last_settled_wei
                chan_key = (
                    Web3.to_checksum_address(e.latest_voucher.client),
                    e.latest_voucher.channel_id,
                )
                state.mark_channel_settled(chan_key, e.cumulative_metered_wei)

            settle_span.set_attributes(
                {
                    "econ.settled": True,
                    "econ.tx_hash": tx_hash.hex(),
                    "econ.gas_used": tx_receipt.gasUsed,
                    "econ.channels_settled": len(pending),
                    "econ.delta_wei": total_delta,
                }
            )
            obs.log_event(
                "admin_settle",
                settled=True,
                tx_hash=tx_hash.hex(),
                gas_used=tx_receipt.gasUsed,
                channels_settled=len(pending),
                delta_wei=total_delta,
            )
            return {
                "settled": True,
                "tx_hash": tx_hash.hex(),
                "gas_used": tx_receipt.gasUsed,
                "channels_settled": len(pending),
                "delta_wei": total_delta,
            }

    return app

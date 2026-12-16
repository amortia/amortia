"""1-Line FastMCP / ASGI Middleware Wrapper for Amortia (`amortia.proxy`).

Wrap any existing Python FastMCP, FastAPI, Starlette, or ASGI MCP/A2A application in-process—
zero Docker sidecar required—to instantly add:
  - W3C DID Core v1.0 identity (`GET /.well-known/did.json`)
  - Dynamic EIP-1559 or Virtual-AMM HTTP 402 pricing quotes
  - EIP-712 cumulative voucher verification & durable SQLite/Postgres persistence
  - Signed SHA-256 `X-PAYMENT-RESPONSE` receipts (JSON-RPC + SSE streaming)
  - Prometheus `GET /metrics` & OpenTelemetry / MLflow 3 GenAI tracing

Example:
    from amortia import wrap_asgi_app

    app = wrap_asgi_app(
        my_fastmcp_or_fastapi_app,
        network="base-sepolia",
        pricing_mode="eip1559",
        storage_url="sqlite:///./data/vouchers.db",
    )
"""

from __future__ import annotations

from typing import Any, Literal

import httpx
from fastapi import FastAPI

from amortia.core.cloud import CloudControlPlaneClient
from amortia.core.env import get_env
from amortia.core.metering import MeteringSchedule
from amortia.core.pricing import PriceTier, PricingEngine, PriorityLane
from amortia.core.schemas import MeteringMode, PricingMode
from amortia.proxy.app import EconProxyState, create_proxy_app
from amortia.proxy.cli import DEFAULT_DEV_PK, NETWORK_PRESETS
from amortia.proxy.telemetry import ProxyTelemetry, TelemetryConfig


def wrap_asgi_app(
    upstream_app: Any,
    *,
    provider_private_key: str | None = None,
    network: str = "base-sepolia",
    pricing_mode: PricingMode = "eip1559",
    initial_unit_price_wei: int = 10**14,
    max_capacity: float = 8.0,
    epoch_calls_window: int = 4,
    chain_id: int | None = None,
    settlement_contract: str | None = None,
    settlement_token: str | None = None,
    erc8004_agent_id: int = 1,
    erc8004_registry: str | None = None,
    sla_contract: str | None = None,
    rpc_url: str | None = None,
    storage_url: str | None = None,
    audit_sink_url: str | None = None,
    audit_hash_only: bool = False,
    admin_token: str | None = None,
    policy_file: str | None = None,
    policy_engine: Any | None = None,
    openai_allow_policy_only: bool | None = None,
    mlflow_tracking_uri: str | None = None,
    mlflow_experiment: str = "amortia-proxy",
    otlp_endpoint: str | None = None,
    log_format: Literal["text", "json"] = "json",
    telemetry: ProxyTelemetry | None = None,
    cloud_url: str | None = None,
    cloud_api_key: str | None = None,
    cloud_agent_id: str | None = None,
    cloud_fail_mode: str = "closed",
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
) -> FastAPI:
    """Wrap any unmodified ASGI MCP/A2A app in-process with the full Amortia sidecar."""
    if network not in NETWORK_PRESETS:
        raise ValueError(
            f"Unknown network preset {network!r}. Choose from: {', '.join(sorted(NETWORK_PRESETS))}"
        )
    preset = NETWORK_PRESETS[network]
    eff_key = provider_private_key or get_env("AMORTIA_PROVIDER_KEY") or DEFAULT_DEV_PK
    eff_chain_id = int(chain_id if chain_id is not None else preset["chain_id"])
    eff_settlement = str(settlement_contract or preset["settlement_contract"])
    eff_registry = str(erc8004_registry or preset["erc8004_registry"])
    eff_sla = sla_contract if sla_contract is not None else preset["sla_contract"]
    eff_rpc = rpc_url if rpc_url is not None else preset["rpc_url"]

    eff_cloud = cloud_client or CloudControlPlaneClient.from_env(
        cloud_url=cloud_url,
        api_key=cloud_api_key,
        agent_id=cloud_agent_id,
        fail_mode=cloud_fail_mode,
    )
    state = EconProxyState(
        upstream_url="http://inprocess-mcp.local",
        provider_private_key=eff_key,
        settlement_contract=eff_settlement,
        chain_id=eff_chain_id,
        pricing_mode=pricing_mode,
        initial_unit_price_wei=initial_unit_price_wei,
        max_capacity=max_capacity,
        epoch_calls_window=epoch_calls_window,
        rpc_url=str(eff_rpc) if eff_rpc else None,
        erc8004_agent_id=erc8004_agent_id,
        erc8004_registry=eff_registry,
        sla_contract=str(eff_sla) if eff_sla else None,
        storage_url=storage_url or get_env("AMORTIA_STORAGE_URL"),
        audit_sink_url=audit_sink_url or get_env("AMORTIA_AUDIT_SINK"),
        audit_hash_only=audit_hash_only or (get_env("AMORTIA_AUDIT_HASH_ONLY", "").lower() in ("1", "true", "yes")),
        admin_token=admin_token or get_env("AMORTIA_ADMIN_TOKEN"),
        policy_file=policy_file or get_env("AMORTIA_POLICY_FILE"),
        policy_engine=policy_engine,
        openai_allow_policy_only=openai_allow_policy_only,
        settlement_token=settlement_token or get_env("AMORTIA_SETTLEMENT_TOKEN"),
        cloud_client=eff_cloud,
        pricing_engine=pricing_engine,
        tiers=tiers,
        tier_scope=tier_scope,
        metering_mode=metering_mode,
        metering_schedule=metering_schedule,
        tool_multipliers=tool_multipliers,
        tool_fixed_prices=tool_fixed_prices,
        input_token_weight=input_token_weight,
        output_token_weight=output_token_weight,
        cached_token_weight=cached_token_weight,
        tokens_per_unit=tokens_per_unit,
        target_latency_ms=target_latency_ms,
        pid_kp=pid_kp,
        pid_ki=pid_ki,
        pid_kd=pid_kd,
        pid_window=pid_window,
        pid_epoch_seconds=pid_epoch_seconds,
        pid_idle_decay=pid_idle_decay,
        pid_headroom=pid_headroom,
        cost_plus_margin=cost_plus_margin,
        usd_to_wei_rate=usd_to_wei_rate,
        cost_plus_floor_wei=cost_plus_floor_wei,
        model_rates_usd_per_1m=model_rates_usd_per_1m,
        priority_lanes=priority_lanes,
        default_priority_lane=default_priority_lane,
        max_concurrent=max_concurrent,
        outcome_deadline_ms=outcome_deadline_ms,
        outcome_failure_floor_wei=outcome_failure_floor_wei,
        outcome_required_keys=outcome_required_keys,
        upstream_timeout_s=upstream_timeout_s,
    )
    obs = telemetry or ProxyTelemetry(
        TelemetryConfig(
            mlflow_tracking_uri=mlflow_tracking_uri or get_env("AMORTIA_MLFLOW_TRACKING_URI"),
            mlflow_experiment=mlflow_experiment,
            otlp_endpoint=otlp_endpoint or get_env("AMORTIA_OTLP_ENDPOINT"),
            log_format=log_format,
        )
    )
    wrapped = create_proxy_app(
        state,
        upstream_transport=httpx.ASGITransport(app=upstream_app),
        telemetry=obs,
    )
    wrapped.state.econ_state = state
    return wrapped


def wrap_fastmcp(mcp_server: Any, **kwargs: Any) -> FastAPI:
    """Wrap a FastMCP / official Python MCP server instance or ASGI app in one call.

    Auto-detects `.http_app()`, `.streamable_http_app()`, or `.sse_app()` on FastMCP objects;
    falls back to treating `mcp_server` directly as an ASGI callable.
    """
    asgi_app = mcp_server
    for method_name in ("http_app", "streamable_http_app", "sse_app"):
        factory = getattr(mcp_server, method_name, None)
        if callable(factory):
            asgi_app = factory()
            break
    return wrap_asgi_app(asgi_app, **kwargs)

# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Julius Lhamo Landes (Amortia)
"""Amortia — Economic, Identity & Audit Middleware for Unmodified MCP Servers and A2A Agents.

Top-level convenience facade re-exporting the core symbols from ``amortia.core``,
``amortia.proxy``, and ``amortia.router`` so ``import amortia`` works out of the box.
"""

from __future__ import annotations

from amortia.core.audit import AuditLedger, summarize_audit_ledger, verify_audit_ledger
from amortia.core.audit_sinks import (
    AuditSink,
    GCSAuditSink,
    LocalFileAuditSink,
    S3AuditSink,
    create_audit_sink,
)
from amortia.core.cloud import CloudControlPlaneClient, CloudPolicyBlockedError
from amortia.core.cloud_auth import sign_aws_sigv4
from amortia.core.identity import build_did_document, format_agent_did, parse_agent_did
from amortia.core.metering import (
    DEFAULT_MODEL_RATES_USD_PER_1M,
    MeteringSchedule,
    OutcomeEvaluation,
    UsageBreakdown,
    evaluate_outcome,
    extract_upstream_cost_wei,
    parse_tool_map,
)
from amortia.core.policy import (
    AgentPolicy,
    LocalPolicyEngine,
    PolicyConfig,
    PolicyDecision,
    UpstreamCircuitBreaker,
    UpstreamRoute,
    VirtualKeyBinding,
    join_upstream_url,
    load_policy_file,
)
from amortia.core.pricing import (
    DEFAULT_PRIORITY_LANES,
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
    parse_price_tiers,
    parse_priority_lanes,
)
from amortia.core.storage import (
    ChannelConflictError,
    ChannelLedgerRecord,
    InMemoryVoucherStore,
    PostgresVoucherStore,
    RedisVoucherStore,
    SQLiteVoucherStore,
    VoucherStore,
    create_voucher_store,
)
from amortia.core.webhooks import WebhookAlert, WebhookConfig, WebhookDispatcher
from amortia.proxy.app import EconProxyState, create_proxy_app
from amortia.proxy.middleware import wrap_asgi_app, wrap_fastmcp
from amortia.router.client import BudgetExceededError, EconomicMCPClient
from amortia.router.router import MultiProviderA2ARouter

__version__ = "1.0.0"

__all__ = [
    "DEFAULT_MODEL_RATES_USD_PER_1M",
    "DEFAULT_PRIORITY_LANES",
    "AgentPolicy",
    "AsyncPriorityGate",
    "AuditLedger",
    "AuditSink",
    "BudgetExceededError",
    "ChannelConflictError",
    "ChannelLedgerRecord",
    "CloudControlPlaneClient",
    "CloudPolicyBlockedError",
    "EIP1559Controller",
    "EconProxyState",
    "EconomicMCPClient",
    "FixedPricingEngine",
    "GCSAuditSink",
    "InMemoryVoucherStore",
    "LatencyPIDController",
    "LocalFileAuditSink",
    "LocalPolicyEngine",
    "MeteringSchedule",
    "MultiProviderA2ARouter",
    "OutcomeEvaluation",
    "PolicyConfig",
    "PolicyDecision",
    "PostgresVoucherStore",
    "PriceTier",
    "PricingEngine",
    "PriorityLane",
    "PriorityLaneController",
    "RedisVoucherStore",
    "S3AuditSink",
    "SQLiteVoucherStore",
    "TieredPricingEngine",
    "UpstreamCircuitBreaker",
    "UpstreamRoute",
    "UsageBreakdown",
    "VirtualAMMPool",
    "VirtualKeyBinding",
    "VoucherStore",
    "WebhookAlert",
    "WebhookConfig",
    "WebhookDispatcher",
    "__version__",
    "build_did_document",
    "create_audit_sink",
    "create_proxy_app",
    "create_voucher_store",
    "evaluate_outcome",
    "extract_upstream_cost_wei",
    "format_agent_did",
    "join_upstream_url",
    "load_policy_file",
    "parse_agent_did",
    "parse_price_tiers",
    "parse_priority_lanes",
    "parse_tool_map",
    "sign_aws_sigv4",
    "summarize_audit_ledger",
    "verify_audit_ledger",
    "wrap_asgi_app",
    "wrap_fastmcp",
]

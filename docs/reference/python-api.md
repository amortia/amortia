---
description: "Auto-generated Python API reference for amortia.core, amortia.proxy, and amortia.router classes, middleware helpers, and audit verification functions."
---

# Python API Reference (Auto-Generated)

Complete typed signatures, defaults, and docstrings generated directly from the `amortia` Python source code via `mkdocstrings`.

---

## 1. ASGI / FastMCP Middleware & Sidecar State

::: amortia.proxy.middleware.wrap_asgi_app
    options:
      heading_level: 3

::: amortia.proxy.app.EconProxyState
    options:
      heading_level: 3
      members:
        - __init__
        - estimate_call_usd
        - graceful_shutdown
        - effective_admin_token
        - is_audit_hash_only
        - base_unit_price_wei
        - current_unit_price_wei
        - amm_capacity_slot

::: amortia.proxy.app.create_proxy_app
    options:
      heading_level: 3

---

## 2. Declarative Policy, Virtual API Keys & Multi-Provider Routing

::: amortia.core.policy.LocalPolicyEngine
    options:
      heading_level: 3
      members:
        - __init__
        - attach_redis
        - attach_postgres
        - reload_if_changed
        - resolve_api_key
        - resolve_upstream
        - resolve_upstream_chain
        - authorize
        - record_usage
        - evaluate_threshold_alerts
        - summary

::: amortia.core.policy.PolicyConfig
    options:
      heading_level: 3

::: amortia.core.policy.AgentPolicy
    options:
      heading_level: 3

::: amortia.core.policy.VirtualKeyBinding
    options:
      heading_level: 3

::: amortia.core.policy.UpstreamRoute
    options:
      heading_level: 3

::: amortia.core.policy.UpstreamCircuitBreaker
    options:
      heading_level: 3

::: amortia.core.policy.PolicyDecision
    options:
      heading_level: 3

::: amortia.core.policy.join_upstream_url
    options:
      heading_level: 3

::: amortia.core.webhooks.WebhookConfig
    options:
      heading_level: 3

::: amortia.core.webhooks.WebhookAlert
    options:
      heading_level: 3

::: amortia.core.webhooks.WebhookDispatcher
    options:
      heading_level: 3

::: amortia.core.cloud_auth.sign_aws_sigv4
    options:
      heading_level: 3

::: amortia.core.cloud_auth.AWSEventStreamDecoder
    options:
      heading_level: 3

::: amortia.core.cloud_auth.bedrock_converse_stream_event_to_openai_sse
    options:
      heading_level: 3

---

## 3. Composable Pricing Engines

::: amortia.core.pricing.EIP1559Controller
    options:
      heading_level: 3

::: amortia.core.pricing.VirtualAMMPool
    options:
      heading_level: 3

::: amortia.core.pricing.LatencyPIDController
    options:
      heading_level: 3

::: amortia.core.pricing.PriorityLaneController
    options:
      heading_level: 3

::: amortia.core.pricing.TieredPricingEngine
    options:
      heading_level: 3

::: amortia.core.pricing.FixedPricingEngine
    options:
      heading_level: 3

---

## 4. Metering Schedules & Model Cost Extraction

::: amortia.core.metering.MeteringSchedule
    options:
      heading_level: 3

::: amortia.core.metering.UsageBreakdown
    options:
      heading_level: 3

::: amortia.core.metering.extract_usage
    options:
      heading_level: 3

::: amortia.core.metering.extract_upstream_cost_wei
    options:
      heading_level: 3

::: amortia.core.metering.evaluate_outcome
    options:
      heading_level: 3

---

## 5. Cryptographic Audit Ledger & WORM Sinks

::: amortia.core.audit.AuditLedger
    options:
      heading_level: 3

::: amortia.core.audit.AuditRecord
    options:
      heading_level: 3

::: amortia.core.audit.verify_audit_ledger
    options:
      heading_level: 3

::: amortia.core.audit.summarize_audit_ledger
    options:
      heading_level: 3

::: amortia.core.audit_sinks.create_audit_sink
    options:
      heading_level: 3

---

## 6. Durable Multi-Replica Voucher Storage

::: amortia.core.storage.create_voucher_store
    options:
      heading_level: 3

::: amortia.core.storage.RedisVoucherStore
    options:
      heading_level: 3
      members:
        - __init__
        - get
        - commit_call
        - mark_settled
        - acquire_amm_slot
        - release_amm_slot
        - get_amm_in_flight

::: amortia.core.storage.PostgresVoucherStore
    options:
      heading_level: 3
      members:
        - __init__
        - get
        - commit_call
        - mark_settled

::: amortia.core.storage.SQLiteVoucherStore
    options:
      heading_level: 3
      members:
        - __init__
        - get
        - commit_call
        - mark_settled

---

## 7. Client SDK & Multi-Provider A2A Router

::: amortia.router.client.EconomicMCPClient
    options:
      heading_level: 3
      members:
        - __init__
        - call_tool
        - discover_provider

::: amortia.router.router.MultiProviderA2ARouter
    options:
      heading_level: 3
      members:
        - __init__
        - discover_providers
        - select_provider
        - route_task

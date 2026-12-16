"""Tests for v0.7.0 enterprise gateway & OpenAI passthrough upgrades:

1. Declarative ``amortia.yaml`` local spend-firewall policy engine + live file hot-reload.
2. Universal gateway ``/authz`` (Traefik ForwardAuth / NGINX auth_request / Envoy ext_authz) + ``/authz/report``.
3. Native OpenAI-compatible ``/v1/models``, ``/v1/chat/completions`` (JSON + SSE), and ``/v1/responses``
   in both Zero-Crypto Policy Firewall mode and full ``x402`` EIP-712 + Parquet Audit mode.
4. Graceful ``SIGTERM`` draining (``/readyz`` -> 503, immediate Redis AMM lease release, Parquet flush).
5. ``amortia-proxy init --policy`` CLI scaffolding.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from eth_account import Account
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

from amortia.core.audit import verify_audit_ledger
from amortia.core.policy import AgentPolicy, LocalPolicyEngine, PolicyConfig
from amortia.core.schemas import CumulativeVoucher
from amortia.core.storage import RedisVoucherStore
from amortia.core.vouchers import (
    decode_receipt_header,
    encode_payment_header,
    sign_cumulative_voucher,
)
from amortia.proxy.app import EconProxyState, create_proxy_app
from amortia.proxy.cli import run_init

PROVIDER_PK = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
CLIENT_PK = "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"
PROVIDER_ADDR = Account.from_key(PROVIDER_PK).address
CLIENT_ADDR = Account.from_key(CLIENT_PK).address
CONTRACT_ADDR = "0x82120fFb9F3e073Cc34e7829E2a59295313D9417"
CHAIN_ID = 84532


def _make_stub_openai_vllm_server() -> FastAPI:
    up = FastAPI()
    up.state.seen_auth_headers = []
    up.state.seen_stream_options = []

    @up.get("/v1/models")
    async def list_models(request: Request) -> dict[str, Any]:
        up.state.seen_auth_headers.append(request.headers.get("authorization"))
        return {"object": "list", "data": [{"id": "gpt-4o-mini"}, {"id": "Qwen/Qwen2.5-14B-Instruct-AWQ"}]}

    @up.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> Any:
        up.state.seen_auth_headers.append(request.headers.get("authorization"))
        body = await request.json()
        model = body.get("model", "gpt-4o-mini")
        if body.get("stream"):
            up.state.seen_stream_options.append(body.get("stream_options"))

            async def _sse() -> AsyncIterator[bytes]:
                chunk1 = {"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": model, "choices": [{"delta": {"content": "Hello "}}]}
                chunk2 = {"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": model, "choices": [{"delta": {"content": "world"}}]}
                chunk3 = {
                    "id": "chatcmpl-1",
                    "object": "chat.completion.chunk",
                    "model": model,
                    "choices": [],
                    "usage": {"prompt_tokens": 200, "completion_tokens": 50, "total_tokens": 250},
                }
                for obj in (chunk1, chunk2, chunk3):
                    yield f"data: {json.dumps(obj)}\n\n".encode()
                yield b"data: [DONE]\n\n"

            return StreamingResponse(_sse(), media_type="text/event-stream")

        return {
            "id": "chatcmpl-test-1",
            "object": "chat.completion",
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "Paris"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1_000, "completion_tokens": 500, "total_tokens": 1_500},
        }

    @up.post("/v1/responses")
    async def responses_api(request: Request) -> dict[str, Any]:
        body = await request.json()
        return {
            "id": "resp-test-1",
            "object": "response",
            "model": body.get("model", "gpt-4o-mini"),
            "output_text": "Verified.",
            "usage": {"input_tokens": 400, "output_tokens": 100, "total_tokens": 500},
        }

    return up


def _sign_voucher(channel_id: int, nonce: int, auth: int = 10**18, max_cost: int = 10**15) -> CumulativeVoucher:
    return sign_cumulative_voucher(
        CumulativeVoucher(
            client=CLIENT_ADDR,
            provider=PROVIDER_ADDR,
            channel_id=channel_id,
            cumulative_authorized=auth,
            max_call_cost=max_cost,
            nonce=nonce,
            expiry=int(time.time()) + 3600,
        ),
        private_key=CLIENT_PK,
        chain_id=CHAIN_ID,
        verifying_contract=CONTRACT_ADDR,
    )


# ---------------------------------------------------------------------------
# 1. Declarative amortia.yaml Policy Engine & Hot-Reload
# ---------------------------------------------------------------------------


def test_local_policy_engine_rules_and_hot_reload(tmp_path: Path) -> None:
    pfile = tmp_path / "amortia.yaml"
    pfile.write_text(
        "default_action: deny\n"
        "global_kill_switch: false\n"
        "agents:\n"
        "  trader-1:\n"
        "    max_spend_usd_per_hour: 1.0\n"
        "    max_spend_usd_per_day: 2.0\n"
        "    max_tokens_per_hour: 5000\n"
        "    max_calls_per_minute: 2\n"
        "    max_call_cost_usd: 0.75\n"
        "    allowed_tools: [quote, digest]\n"
        "    denied_tools: [delete_db]\n"
        "    allowed_models: [gpt-4o-mini]\n",
        encoding="utf-8",
    )
    eng = LocalPolicyEngine(policy_path=pfile)

    # Unregistered agent blocked under default_action: deny
    d_unknown = eng.authorize("unknown-bot", tool_name="quote")
    assert not d_unknown.allowed and d_unknown.http_status == 403 and d_unknown.decision == "BLOCK_UNREGISTERED_AGENT"

    # Denied tool / disallowed model / per-call cap
    assert eng.authorize("trader-1", tool_name="delete_db").decision == "BLOCK_TOOL_DENIED"
    assert eng.authorize("trader-1", tool_name="exec").decision == "BLOCK_TOOL_NOT_ALLOWED"
    assert eng.authorize("trader-1", model="gpt-4o").decision == "BLOCK_MODEL_DENIED"
    assert eng.authorize("trader-1", estimated_usd=0.90).decision == "BLOCK_MAX_CALL_COST"

    # Allowed calls + rolling budget & rate limits
    ok = eng.authorize("trader-1", tool_name="quote", model="gpt-4o-mini", estimated_usd=0.40)
    assert ok.allowed and ok.remaining_hour_usd == pytest.approx(1.0)
    eng.record_usage("trader-1", actual_usd=0.60, actual_tokens=3000)

    # Hourly USD cap tripped on second call requesting 0.50 (0.60 + 0.50 > 1.0)
    d_budget = eng.authorize("trader-1", tool_name="quote", estimated_usd=0.50)
    assert not d_budget.allowed and d_budget.http_status == 402 and d_budget.decision == "BLOCK_HOURLY_BUDGET"

    # Token budget tripped (3000 + 2500 > 5000)
    d_tok = eng.authorize("trader-1", tool_name="quote", estimated_usd=0.10, estimated_tokens=2500)
    assert not d_tok.allowed and d_tok.http_status == 429 and d_tok.decision == "BLOCK_TOKEN_BUDGET"

    # Rate limit tripped after 2 recorded calls/min
    eng.record_usage("trader-1", actual_usd=0.05, actual_tokens=100)
    d_rate = eng.authorize("trader-1", tool_name="quote", estimated_usd=0.01)
    assert not d_rate.allowed and d_rate.http_status == 429 and d_rate.decision == "BLOCK_RATE_LIMIT"

    # Live file hot-reload: flip global_kill_switch -> true
    pfile.write_text("default_action: allow\nglobal_kill_switch: true\nagents: {}\n", encoding="utf-8")
    os.utime(pfile, (time.time() + 5, time.time() + 5))
    d_kill = eng.authorize("trader-1", tool_name="quote")
    assert not d_kill.allowed and d_kill.decision == "BLOCK_GLOBAL_KILL_SWITCH"


# ---------------------------------------------------------------------------
# 2. Universal Gateway /authz (ForwardAuth / NGINX / Envoy ext_authz)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gateway_authz_and_report_budget_enforcement() -> None:
    policy = LocalPolicyEngine(
        PolicyConfig(
            agents={
                "agent-alpha": AgentPolicy(
                    max_spend_usd_per_day=1.0,
                    denied_tools=("drop_table",),
                    priority_lane="urgent",
                ),
            }
        )
    )
    state = EconProxyState(
        "http://up",
        PROVIDER_PK,
        CONTRACT_ADDR,
        CHAIN_ID,
        policy_engine=policy,
    )
    app = create_proxy_app(state)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as c:
        # Allowed ForwardAuth check (including Envoy path suffix /authz/v1/chat)
        r_ok = await c.get(
            "/authz/v1/chat",
            headers={"X-Agent-Id": "agent-alpha", "X-Amortia-Tool": "search", "X-Amortia-Est-Usd": "0.25"},
        )
        assert r_ok.status_code == 200
        assert r_ok.headers["X-Amortia-Decision"] == "ALLOW"
        assert r_ok.headers["X-Amortia-Priority-Lane"] == "urgent"
        assert float(r_ok.headers["X-Amortia-Remaining-Day-Usd"]) == pytest.approx(1.0)

        # HEAD request works for NGINX auth_request
        r_head = await c.head("/authz", headers={"X-Agent-Id": "agent-alpha", "X-Amortia-Tool": "search"})
        assert r_head.status_code == 200

        # Denied tool immediately returns 403
        r_deny = await c.get("/authz", headers={"X-Agent-Id": "agent-alpha", "X-Amortia-Tool": "drop_table"})
        assert r_deny.status_code == 403
        assert r_deny.headers["X-Amortia-Decision"] == "BLOCK_TOOL_DENIED"

        # Report $0.90 actual spend via /authz/report -> next $0.20 request blocked with 402!
        r_rep = await c.post("/authz/report", json={"agent_id": "agent-alpha", "actual_usd": 0.90, "actual_tokens": 1200})
        assert r_rep.status_code == 200

        r_over = await c.get("/authz", headers={"X-Agent-Id": "agent-alpha", "X-Amortia-Est-Usd": "0.20"})
        assert r_over.status_code == 402
        assert r_over.headers["X-Amortia-Decision"] == "BLOCK_DAILY_BUDGET"

        # Inspect /admin/policy
        pol_json = (await c.get("/admin/policy")).json()
        assert pol_json["enabled"] is True
        assert pol_json["agents"]["agent-alpha"]["spent_day_usd"] == pytest.approx(0.90)


# ---------------------------------------------------------------------------
# 3. Native OpenAI /v1/chat/completions & /v1/responses (Policy-Only + x402 Paid + SSE)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_openai_passthrough_zero_crypto_policy_mode_and_sse() -> None:
    up = _make_stub_openai_vllm_server()
    policy = LocalPolicyEngine(
        PolicyConfig(
            agents={
                "bot-1": AgentPolicy(
                    allowed_models=("gpt-4o-mini",),
                    max_tokens_per_hour=2_000,
                )
            }
        )
    )
    state = EconProxyState(
        "http://vllm.local",
        PROVIDER_PK,
        CONTRACT_ADDR,
        CHAIN_ID,
        metering_mode="cost_plus",
        policy_engine=policy,
    )
    app = create_proxy_app(state, upstream_transport=httpx.ASGITransport(app=up))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as c:
        # 1. GET /v1/models forwards Authorization header transparently
        r_m = await c.get("/v1/models", headers={"Authorization": "Bearer sk-test-key"})
        assert r_m.status_code == 200
        assert up.state.seen_auth_headers[-1] == "Bearer sk-test-key"

        # 2. Disallowed model blocked before hitting upstream vLLM
        r_blk = await c.post(
            "/v1/chat/completions",
            headers={"X-Agent-Id": "bot-1"},
            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r_blk.status_code == 403
        assert r_blk.headers["X-Amortia-Decision"] == "BLOCK_MODEL_DENIED"

        # 3. Allowed non-streaming /v1/chat/completions (1,000 in + 500 out = 1,500 tokens)
        r_chat = await c.post(
            "/v1/chat/completions",
            headers={"X-Agent-Id": "bot-1", "Authorization": "Bearer sk-test-key"},
            json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "Capital of France?"}]},
        )
        assert r_chat.status_code == 200
        assert r_chat.json()["choices"][0]["message"]["content"] == "Paris"
        assert r_chat.headers["X-Amortia-Input-Tokens"] == "1000"
        assert r_chat.headers["X-Amortia-Output-Tokens"] == "500"
        assert float(r_chat.headers["X-Amortia-Cost-Usd"]) > 0.0
        assert r_chat.headers["X-Amortia-Output-Hash"].startswith("0x")

        # 4. Streaming SSE auto-injects stream_options.include_usage=True and keeps standard OpenAI format
        r_sse = await c.post(
            "/v1/chat/completions",
            headers={"X-Agent-Id": "bot-1"},
            json={"model": "gpt-4o-mini", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r_sse.status_code == 200
        assert up.state.seen_stream_options[-1] == {"include_usage": True}
        assert "data: [DONE]" in r_sse.text
        assert "event: econ-receipt" not in r_sse.text  # pure OpenAI SSE compatibility in policy-only mode

        # 5. Hourly token budget (1500 + 250 = 1750; requesting max_tokens=500 -> 2250 > 2000 -> 429!)
        r_lim = await c.post(
            "/v1/responses",
            headers={"X-Agent-Id": "bot-1"},
            json={"model": "gpt-4o-mini", "input": "hello", "max_output_tokens": 500},
        )
        assert r_lim.status_code == 429
        assert r_lim.headers["X-Amortia-Decision"] == "BLOCK_TOKEN_BUDGET"


@pytest.mark.asyncio
async def test_openai_passthrough_x402_paid_mode_and_parquet_audit(tmp_path: Path) -> None:
    pytest.importorskip("pyarrow.parquet")
    pq_path = tmp_path / "openai_audit.parquet"
    up = _make_stub_openai_vllm_server()
    state = EconProxyState(
        "http://vllm.local",
        PROVIDER_PK,
        CONTRACT_ADDR,
        CHAIN_ID,
        pricing_mode="fixed",
        initial_unit_price_wei=1_000,
        metering_mode="token_asymmetric",
        audit_sink_url=str(pq_path),
    )
    app = create_proxy_app(state, upstream_transport=httpx.ASGITransport(app=up))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as c:
        # Without policy engine, missing X-PAYMENT returns 402 quote
        r402 = await c.post(
            "/v1/chat/completions",
            json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r402.status_code == 402

        # With valid EIP-712 voucher -> 200 + signed X-PAYMENT-RESPONSE + Parquet audit record!
        v1 = _sign_voucher(channel_id=303, nonce=1)
        r1 = await c.post(
            "/v1/chat/completions",
            json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
            headers={"X-PAYMENT": encode_payment_header(v1)},
        )
        assert r1.status_code == 200
        rec1 = decode_receipt_header(r1.headers["X-PAYMENT-RESPONSE"])
        assert rec1.actual_cost > 0

        # Paid streaming SSE -> appends signed event: econ-receipt trailer + Parquet audit record!
        v2 = _sign_voucher(channel_id=303, nonce=2)
        r2 = await c.post(
            "/v1/chat/completions",
            json={"model": "gpt-4o-mini", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
            headers={"X-PAYMENT": encode_payment_header(v2)},
        )
        assert r2.status_code == 200
        assert "event: econ-receipt" in r2.text

    # Graceful shutdown flushes Parquet audit ledger automatically!
    drain_info = state.graceful_shutdown()
    assert drain_info["draining"] is True
    assert pq_path.exists()
    report = verify_audit_ledger(pq_path)
    assert report.valid is True, f"Parquet verification failed: {report.errors}"
    assert report.total_records == 2
    assert report.verified_vouchers == 2
    assert report.verified_receipts == 2


# ---------------------------------------------------------------------------
# 4. Graceful SIGTERM Draining (/readyz -> 503 + Immediate Shared AMM Lease Release)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_graceful_sigterm_draining_releases_amm_leases_and_flips_readyz(tmp_path: Path) -> None:
    from test_v060_distributed_storage_and_audit_sinks import _FakeRedisClient

    fake_redis = _FakeRedisClient()
    store = RedisVoucherStore("valkey://fake:6379/0", client=fake_redis)
    state = EconProxyState(
        "http://up",
        PROVIDER_PK,
        CONTRACT_ADDR,
        CHAIN_ID,
        pricing_mode="amm",
        initial_unit_price_wei=1_000,
        max_capacity=2.0,
        voucher_store=store,
    )
    app = create_proxy_app(state)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as c:
        assert (await c.get("/readyz")).status_code == 200

        # Simulate an active in-flight lease tracked during SIGTERM
        lease_id, n_before = store.acquire_amm_slot(state._amm_pool_key, units=6.0, lease_ttl_s=60.0)
        assert n_before == pytest.approx(6.0)
        state._active_amm_leases.add(lease_id)

        res = state.graceful_shutdown()
        assert res["released_amm_leases"] == 1
        assert store.get_amm_in_flight(state._amm_pool_key) == pytest.approx(0.0)

        # /readyz immediately returns 503 Service Unavailable for Kubernetes rolling deploys
        r_ready = await c.get("/readyz")
        assert r_ready.status_code == 503
        assert r_ready.json()["draining"] is True


def test_cli_init_scaffolds_amortia_yaml_policy(tmp_path: Path) -> None:
    out_dir = tmp_path / "policy-sidecar"
    run_init(["--target", "http://vllm:8000", "--storage", "valkey", "--policy", "--out-dir", str(out_dir)])
    assert "AMORTIA_POLICY_FILE=/data/amortia.yaml" in (out_dir / ".env.amortia").read_text()
    assert (out_dir / "data" / "amortia.yaml").exists()
    eng = LocalPolicyEngine(policy_path=out_dir / "data" / "amortia.yaml")
    assert eng.authorize("default", tool_name="delete_database").decision == "BLOCK_TOOL_DENIED"

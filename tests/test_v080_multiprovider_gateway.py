"""Tests for Amortia v0.8.0 Universal Multi-Provider Enterprise Gateway.

Covers:
1. Smart upstream URL normalization (no double /v1 or /v1beta on OpenRouter, Gemini, DeepSeek, Kimi/Moonshot)
2. 2026 model pricing table + cached & reasoning token accounting across OpenAI, Claude, Gemini, DeepSeek, Kimi
3. Native Anthropic /v1/messages (JSON + SSE streaming + /v1/messages/count_tokens)
4. Native Google Gemini /v1beta/models/{model}:generateContent & :streamGenerateContent
5. Single-proxy multi-provider model-prefix routing + Virtual API Keys (amk_ / sha256:) + upstream key injection
6. Unspoofable X-Agent-Id binding + /admin/* bearer token protection
7. mode: shadow (dry-run rollout headers) + zero-crypto signed AuditLedger + --audit-hash-only GDPR/FADP mode
8. Distributed Redis/Valkey sliding-window policy spend counters across multiple replicas
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from amortia.core.audit import verify_audit_ledger
from amortia.core.metering import (
    DEFAULT_MODEL_RATES_USD_PER_1M,
    extract_upstream_cost_wei,
    extract_usage,
)
from amortia.core.policy import (
    LocalPolicyEngine,
    PolicyConfig,
    join_upstream_url,
    load_policy_file,
)
from amortia.proxy.app import EconProxyState, create_proxy_app
from amortia.proxy.cli import build_parser

PROVIDER_PK = "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"
DUMMY_CONTRACT = "0x0000000000000000000000000000000000001234"


# ---------------------------------------------------------------------------
# 1. URL Normalization & 2026 Model Pricing / Usage Extraction
# ---------------------------------------------------------------------------


def test_join_upstream_url_eliminates_double_version_paths() -> None:
    assert (
        join_upstream_url("https://api.openai.com/v1", "/v1/chat/completions")
        == "https://api.openai.com/v1/chat/completions"
    )
    assert (
        join_upstream_url("https://api.moonshot.ai/v1/", "/v1/chat/completions")
        == "https://api.moonshot.ai/v1/chat/completions"
    )
    assert (
        join_upstream_url("https://api.deepseek.com/v1", "/v1/chat/completions")
        == "https://api.deepseek.com/v1/chat/completions"
    )
    assert (
        join_upstream_url("https://openrouter.ai/api/v1", "/v1/chat/completions")
        == "https://openrouter.ai/api/v1/chat/completions"
    )
    assert (
        join_upstream_url(
            "https://generativelanguage.googleapis.com/v1beta/openai",
            "/v1/chat/completions",
        )
        == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    )
    assert (
        join_upstream_url(
            "https://generativelanguage.googleapis.com/v1beta",
            "/v1beta/models/gemini-2.5-pro:generateContent",
        )
        == "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-pro:generateContent"
    )
    assert (
        join_upstream_url("http://localhost:8000", "/v1/chat/completions")
        == "http://localhost:8000/v1/chat/completions"
    )


def test_2026_model_rates_and_provider_usage_extraction() -> None:
    for prefix in (
        "gpt-5",
        "gpt-4.1",
        "o3",
        "claude-sonnet-4",
        "claude-opus-4",
        "gemini-2.5-pro",
        "gemini-3-pro",
        "deepseek-chat",
        "deepseek-reasoner",
        "kimi-k2",
        "kimi-k3",
        "qwen3",
    ):
        assert prefix in DEFAULT_MODEL_RATES_USD_PER_1M

    # Anthropic / total-input cached token discount (1000 total input, 800 cached -> 200 uncached + 800*0.25 = 400 eff)
    anth_resp = {
        "model": "claude-sonnet-4-5-20260101",
        "usage": {
            "input_tokens": 1000,
            "cache_read_input_tokens": 800,
            "output_tokens": 100,
        },
    }
    u_anth = extract_usage({}, anth_resp)
    assert u_anth.input_tokens == 1000
    assert u_anth.cached_tokens == 800
    assert u_anth.output_tokens == 100
    cost_cached = extract_upstream_cost_wei(upstream_headers={}, resp_json=anth_resp, usage=u_anth)
    # Effective input = 200 + 800*0.25 = 400 tokens @ $3/1M = $0.0012; output = 100 @ $15/1M = $0.0015 => $0.0027 = 2700 micro-USDC
    assert cost_cached == 2700

    # Google Gemini usageMetadata with thoughtsTokenCount & cachedContentTokenCount
    gem_resp = {
        "model": "gemini-2.5-pro",
        "usageMetadata": {
            "promptTokenCount": 1000,
            "candidatesTokenCount": 200,
            "thoughtsTokenCount": 300,
            "cachedContentTokenCount": 400,
        },
    }
    u_gem = extract_usage({}, gem_resp)
    assert u_gem.input_tokens == 1000
    assert u_gem.cached_tokens == 400
    assert u_gem.reasoning_tokens == 300
    assert u_gem.output_tokens == 500  # candidatesTokenCount + thoughtsTokenCount

    # DeepSeek prompt_cache_hit_tokens + reasoning_tokens
    ds_resp = {
        "model": "deepseek-reasoner",
        "usage": {
            "prompt_tokens": 1000,
            "prompt_cache_hit_tokens": 600,
            "completion_tokens": 400,
            "completion_tokens_details": {"reasoning_tokens": 250},
        },
    }
    u_ds = extract_usage({}, ds_resp)
    assert u_ds.input_tokens == 1000
    assert u_ds.cached_tokens == 600
    assert u_ds.output_tokens == 400
    assert u_ds.reasoning_tokens == 250


# ---------------------------------------------------------------------------
# 2. Multi-Provider Routing (Anthropic, Gemini, DeepSeek, Kimi), Virtual Keys,
#    Zero-Crypto Signed Audit (JSONL + Parquet + Hash-Only), Shadow Mode, Admin Auth
# ---------------------------------------------------------------------------


def _build_multi_provider_mock() -> tuple[FastAPI, list[dict[str, Any]]]:
    """Single ASGI app acting as distinct Anthropic, Gemini, DeepSeek, and Kimi mock endpoints."""
    captured: list[dict[str, Any]] = []
    upstream = FastAPI()

    @upstream.post("/anthropic/v1/messages")
    async def mock_anthropic(request: Request) -> Any:
        body = await request.json()
        captured.append(
            {
                "route": "anthropic",
                "x-api-key": request.headers.get("x-api-key"),
                "anthropic-version": request.headers.get("anthropic-version"),
                "model": body.get("model"),
                "stream": bool(body.get("stream", False)),
            }
        )
        if body.get("stream"):
            async def _sse():
                ev1 = {
                    "type": "message_start",
                    "message": {
                        "id": "msg_stream_1",
                        "model": body["model"],
                        "usage": {"input_tokens": 100, "cache_read_input_tokens": 400, "output_tokens": 1},
                    },
                }
                ev2 = {
                    "type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": "Hello from Claude!"},
                }
                ev3 = {"type": "message_delta", "usage": {"output_tokens": 60}}
                yield f"event: message_start\ndata: {json.dumps(ev1)}\n\n".encode()
                yield f"event: content_block_delta\ndata: {json.dumps(ev2)}\n\n".encode()
                yield f"event: message_delta\ndata: {json.dumps(ev3)}\n\n".encode()

            return StreamingResponse(_sse(), media_type="text/event-stream")

        return JSONResponse(
            {
                "id": "msg_sync_1",
                "type": "message",
                "role": "assistant",
                "model": body["model"],
                "content": [{"type": "text", "text": "Secret response from Claude"}],
                "usage": {"input_tokens": 200, "cache_read_input_tokens": 800, "output_tokens": 100},
            }
        )

    @upstream.post("/anthropic/v1/messages/count_tokens")
    async def mock_anthropic_count(request: Request) -> JSONResponse:
        return JSONResponse({"input_tokens": 42})

    @upstream.post("/gemini/v1beta/models/{model_and_action:path}")
    async def mock_gemini(request: Request, model_and_action: str) -> Any:
        await request.json()
        captured.append(
            {
                "route": "gemini",
                "x-goog-api-key": request.headers.get("x-goog-api-key"),
                "query_key": request.query_params.get("key"),
                "alt": request.query_params.get("alt"),
                "path": model_and_action,
            }
        )
        if model_and_action.endswith(":streamGenerateContent"):
            async def _gem_sse():
                chunk1 = {
                    "candidates": [{"content": {"parts": [{"text": "Thinking..."}]}}],
                    "usageMetadata": {
                        "promptTokenCount": 500,
                        "candidatesTokenCount": 120,
                        "thoughtsTokenCount": 80,
                        "cachedContentTokenCount": 200,
                    },
                }
                yield f"data: {json.dumps(chunk1)}\n\n".encode()

            return StreamingResponse(_gem_sse(), media_type="text/event-stream")

        return JSONResponse(
            {
                "responseId": "gem_sync_1",
                "candidates": [{"content": {"parts": [{"text": "Hello from Gemini!"}]}}],
                "usageMetadata": {
                    "promptTokenCount": 1000,
                    "candidatesTokenCount": 200,
                    "thoughtsTokenCount": 300,
                    "cachedContentTokenCount": 400,
                },
            }
        )

    @upstream.post("/deepseek/v1/chat/completions")
    async def mock_deepseek(request: Request) -> JSONResponse:
        body = await request.json()
        captured.append(
            {
                "route": "deepseek",
                "authorization": request.headers.get("authorization"),
                "model": body.get("model"),
            }
        )
        return JSONResponse(
            {
                "id": "ds_1",
                "model": body["model"],
                "choices": [{"message": {"role": "assistant", "content": "DeepSeek answer"}}],
                "usage": {
                    "prompt_tokens": 1000,
                    "prompt_cache_hit_tokens": 500,
                    "completion_tokens": 300,
                },
            }
        )

    @upstream.post("/moonshot/v1/chat/completions")
    async def mock_moonshot(request: Request) -> JSONResponse:
        body = await request.json()
        captured.append(
            {
                "route": "moonshot",
                "authorization": request.headers.get("authorization"),
                "model": body.get("model"),
            }
        )
        return JSONResponse(
            {
                "id": "kimi_1",
                "model": body["model"],
                "choices": [{"message": {"role": "assistant", "content": "Kimi K3 answer"}}],
                "usage": {"prompt_tokens": 800, "completion_tokens": 200},
            }
        )

    return upstream, captured


@pytest.mark.asyncio
async def test_multiprovider_routing_virtual_keys_and_zero_crypto_signed_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_ANTHROPIC_KEY", "sk-ant-real-secret")
    monkeypatch.setenv("TEST_GEMINI_KEY", "AIza-real-gemini-secret")
    monkeypatch.setenv("TEST_DEEPSEEK_KEY", "sk-ds-real-secret")
    monkeypatch.setenv("TEST_MOONSHOT_KEY", "sk-kimi-real-secret")
    monkeypatch.setenv("TEST_ADMIN_TOK", "adm_super_secret_token")

    virtual_key_plain = "amk_live_platform_01"
    virtual_key_hashed_raw = "amk_live_hashed_02"
    virtual_key_hash_spec = "sha256:" + hashlib.sha256(virtual_key_hashed_raw.encode()).hexdigest()

    policy_file = tmp_path / "amortia.yaml"
    policy_file.write_text(
        f"""
mode: enforce
default_action: deny
require_api_key: true
audit_hash_only: true
admin_token_env: TEST_ADMIN_TOK
api_keys:
  {virtual_key_plain}:
    agent_id: eng-claude-bot
    team: platform
    cost_center: cc-420
  "{virtual_key_hash_spec}":
    agent_id: research-bot
    team: ml-research
upstreams:
  anthropic:
    provider: anthropic
    base_url: http://mock-upstream.local/anthropic
    api_key_env: TEST_ANTHROPIC_KEY
    models: ["claude-*"]
  gemini:
    provider: gemini
    base_url: http://mock-upstream.local/gemini/v1beta
    api_key_env: TEST_GEMINI_KEY
    models: ["gemini-*"]
  deepseek:
    provider: openai
    base_url: http://mock-upstream.local/deepseek/v1
    api_key_env: TEST_DEEPSEEK_KEY
    models: ["deepseek-*"]
  moonshot:
    provider: openai
    base_url: http://mock-upstream.local/moonshot/v1
    api_key_env: TEST_MOONSHOT_KEY
    models: ["kimi-*", "moonshot-*"]
agents:
  eng-claude-bot:
    max_spend_usd_per_hour: 5.0
    allowed_models: ["claude-*", "gemini-*", "deepseek-*", "kimi-*"]
  research-bot:
    max_spend_usd_per_hour: 1.0
    allowed_models: ["kimi-*"]
""",
        encoding="utf-8",
    )

    upstream_app, captured = _build_multi_provider_mock()
    audit_path = tmp_path / "zero_crypto_audit.jsonl"

    state = EconProxyState(
        upstream_url="http://mock-upstream.local",
        provider_private_key=PROVIDER_PK,
        settlement_contract=DUMMY_CONTRACT,
        chain_id=84532,
        metering_mode="cost_plus",
        policy_file=str(policy_file),
        audit_sink_url=str(audit_path),
    )
    proxy_app = create_proxy_app(state, upstream_transport=httpx.ASGITransport(app=upstream_app))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy.local") as client:
        # 1. Admin auth protection
        r_unauth = await client.get("/admin/policy")
        assert r_unauth.status_code == 401
        r_auth = await client.get("/admin/policy", headers={"Authorization": "Bearer adm_super_secret_token"})
        assert r_auth.status_code == 200
        assert r_auth.json()["virtual_key_count"] == 2
        assert r_auth.json()["audit_hash_only"] is True

        # 2. require_api_key rejects missing/invalid keys with 401
        r_no_key = await client.post(
            "/v1/messages",
            json={"model": "claude-sonnet-4-5", "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r_no_key.status_code == 401

        # 3. Native Anthropic /v1/messages (non-streaming) with spoofed X-Agent-Id -> Virtual Key wins!
        r_anth = await client.post(
            "/v1/messages",
            headers={
                "x-api-key": virtual_key_plain,
                "X-Agent-Id": "SPOOFED-BOSS-AGENT",
                "anthropic-version": "2023-06-01",
            },
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 200,
                "messages": [{"role": "user", "content": "TOP_SECRET_CUSTOMER_PII_PROMPT"}],
            },
        )
        assert r_anth.status_code == 200
        assert r_anth.headers["X-Amortia-Agent-Id"] == "eng-claude-bot"  # Spoof blocked!
        assert r_anth.headers["X-Amortia-Upstream"] == "anthropic"
        assert r_anth.headers["X-Amortia-Input-Tokens"] == "1000"
        assert r_anth.headers["X-Amortia-Cached-Tokens"] == "800"
        assert "X-PAYMENT-RESPONSE" in r_anth.headers
        assert captured[-1]["x-api-key"] == "sk-ant-real-secret"  # Real key injected, virtual key stripped!

        # 4. Native Anthropic /v1/messages (SSE streaming)
        r_anth_s = await client.post(
            "/v1/messages",
            headers={"x-api-key": virtual_key_plain},
            json={"model": "claude-sonnet-4-5", "max_tokens": 200, "stream": True, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r_anth_s.status_code == 200
        assert "Hello from Claude!" in r_anth_s.text

        # 5. Native Anthropic /v1/messages/count_tokens
        r_cnt = await client.post(
            "/v1/messages/count_tokens",
            headers={"x-api-key": virtual_key_plain},
            json={"model": "claude-sonnet-4-5", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r_cnt.status_code == 200 and r_cnt.json()["input_tokens"] == 42

        # 6. Native Google Gemini :generateContent + :streamGenerateContent?alt=sse
        r_gem = await client.post(
            "/v1beta/models/gemini-2.5-pro:generateContent",
            headers={"x-goog-api-key": virtual_key_plain},
            json={"contents": [{"parts": [{"text": "Explain PagedAttention"}]}]},
        )
        assert r_gem.status_code == 200
        assert r_gem.headers["X-Amortia-Upstream"] == "gemini"
        assert r_gem.headers["X-Amortia-Output-Tokens"] == "500"
        assert r_gem.headers["X-Amortia-Reasoning-Tokens"] == "300"
        assert captured[-1]["x-goog-api-key"] == "AIza-real-gemini-secret"

        r_gem_s = await client.post(
            "/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse&key=" + virtual_key_plain,
            json={"contents": [{"parts": [{"text": "Stream test"}]}]},
        )
        assert r_gem_s.status_code == 200
        assert "Thinking..." in r_gem_s.text
        assert captured[-1]["x-goog-api-key"] == "AIza-real-gemini-secret"
        assert captured[-1]["query_key"] is None  # Virtual query key stripped!
        assert captured[-1]["alt"] == "sse"

        # 7. Multi-provider OpenAI-compat routing: DeepSeek + Kimi K3 (via sha256-hashed virtual key!)
        r_ds = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {virtual_key_plain}"},
            json={"model": "deepseek-reasoner", "messages": [{"role": "user", "content": "solve"}]},
        )
        assert r_ds.status_code == 200
        assert r_ds.headers["X-Amortia-Upstream"] == "deepseek"
        assert captured[-1]["authorization"] == "Bearer sk-ds-real-secret"

        r_kimi = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {virtual_key_hashed_raw}"},
            json={"model": "kimi-k3", "messages": [{"role": "user", "content": "hello kimi"}]},
        )
        assert r_kimi.status_code == 200
        assert r_kimi.headers["X-Amortia-Agent-Id"] == "research-bot"
        assert r_kimi.headers["X-Amortia-Upstream"] == "moonshot"
        assert captured[-1]["authorization"] == "Bearer sk-kimi-real-secret"

        # research-bot is only allowed kimi-* -> calling deepseek-chat blocked with 403!
        r_blocked_model = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {virtual_key_hashed_raw}"},
            json={"model": "deepseek-chat", "messages": [{"role": "user", "content": "nope"}]},
        )
        assert r_blocked_model.status_code == 403
        assert r_blocked_model.headers["X-Amortia-Decision"] == "BLOCK_MODEL_DENIED"

    # 8. Verify zero-crypto signed audit ledger offline + GDPR/FADP zero-PII check!
    raw_audit_text = audit_path.read_text(encoding="utf-8")
    assert "TOP_SECRET_CUSTOMER_PII_PROMPT" not in raw_audit_text
    assert "Secret response from Claude" not in raw_audit_text

    report = verify_audit_ledger(audit_path)
    assert report.valid, f"Zero-crypto audit verification failed: {report.errors}"
    assert report.total_records == 6  # anth sync, anth stream, gem sync, gem stream, deepseek, kimi
    assert report.verified_vouchers == 0  # Zero-crypto policy mode!
    assert report.verified_receipts == 6  # All 6 EIP-191 ECDSA signatures verified!
    first_rec = json.loads(raw_audit_text.splitlines()[0])
    assert first_rec["metadata"]["hash_only"] is True
    assert first_rec["metadata"]["audit_mode"] == "policy_only"
    assert first_rec["metadata"]["team"] == "platform"
    assert first_rec["metadata"]["cost_center"] == "cc-420"


@pytest.mark.asyncio
async def test_shadow_mode_and_parquet_zero_crypto_audit(tmp_path: Path) -> None:
    pytest.importorskip("pyarrow.parquet")
    upstream_app, _ = _build_multi_provider_mock()

    policy = LocalPolicyEngine(
        PolicyConfig.from_dict(
            {
                "mode": "shadow",
                "audit_hash_only": True,
                "agents": {
                    "shadow-agent": {
                        "kill_switch": True,  # Would block in enforce mode!
                    }
                },
                "upstreams": {
                    "moonshot": {
                        "provider": "openai",
                        "base_url": "http://mock-upstream.local/moonshot/v1",
                        "models": ["kimi-*"],
                    }
                },
            }
        )
    )
    pq_path = tmp_path / "shadow_audit.parquet"
    state = EconProxyState(
        upstream_url="http://mock-upstream.local",
        provider_private_key=PROVIDER_PK,
        settlement_contract=DUMMY_CONTRACT,
        chain_id=84532,
        policy_engine=policy,
        audit_sink_url=str(pq_path),
    )
    proxy_app = create_proxy_app(state, upstream_transport=httpx.ASGITransport(app=upstream_app))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy.local") as client:
        # /authz allows in shadow mode with explicit X-Amortia-Would-Block headers
        r_az = await client.get("/authz", headers={"X-Agent-Id": "shadow-agent"})
        assert r_az.status_code == 200
        assert r_az.headers["X-Amortia-Would-Block"] == "true"
        assert r_az.headers["X-Amortia-Shadow-Decision"] == "BLOCK_KILL_SWITCH"

        # /v1/chat/completions also passes through in shadow mode + writes Parquet signed audit!
        r_llm = await client.post(
            "/v1/chat/completions",
            headers={"X-Agent-Id": "shadow-agent"},
            json={"model": "kimi-k3", "messages": [{"role": "user", "content": "dry run"}]},
        )
        assert r_llm.status_code == 200
        assert r_llm.headers["X-Amortia-Would-Block"] == "true"
        assert r_llm.headers["X-Amortia-Shadow-Decision"] == "BLOCK_KILL_SWITCH"

    state.graceful_shutdown()
    rep = verify_audit_ledger(pq_path)
    assert rep.valid, f"Parquet zero-crypto audit failed: {rep.errors}"
    assert rep.total_records == 1
    assert rep.verified_receipts == 1


# ---------------------------------------------------------------------------
# 3. Distributed Redis/Valkey Policy Counters Across Replicas (Lua Mock)
# ---------------------------------------------------------------------------


class _MiniRedisPolicyMock:
    """In-memory emulator of the two Redis Lua sliding-window policy scripts."""

    def __init__(self) -> None:
        self.zsets: dict[str, dict[str, float]] = {}

    def eval(self, script: str, numkeys: int, *args: Any) -> Any:
        key = str(args[0])
        argv = args[numkeys:]
        zs = self.zsets.setdefault(key, {})
        if "ZADD" in script:
            now_ms = float(argv[0])
            cutoff_day = float(argv[1])
            member = str(argv[2])
            for m in [k for k, sc in zs.items() if sc <= cutoff_day]:
                del zs[m]
            zs[member] = now_ms
            return 1
        # Sum script
        cutoff_day = float(argv[0])
        cutoff_hour = float(argv[1])
        cutoff_min = float(argv[2])
        for m in [k for k, sc in zs.items() if sc <= cutoff_day]:
            del zs[m]
        day_u = hour_u = hour_t = min_c = 0
        for m, sc in zs.items():
            _, u_s, t_s = m.split(":")
            u_i, t_i = int(u_s), int(t_s)
            day_u += u_i
            if sc >= cutoff_hour:
                hour_u += u_i
                hour_t += t_i
            if sc >= cutoff_min:
                min_c += 1
        return [str(day_u), str(hour_u), str(hour_t), str(min_c)]


def test_distributed_redis_policy_counters_shared_across_replicas() -> None:
    shared_redis = _MiniRedisPolicyMock()
    cfg = PolicyConfig.from_dict(
        {
            "agents": {
                "fleet-agent": {
                    "max_spend_usd_per_hour": 1.00,
                    "max_calls_per_minute": 3,
                }
            }
        }
    )
    pod_a = LocalPolicyEngine(cfg, redis_client=shared_redis, redis_key_prefix="test")
    pod_b = LocalPolicyEngine(cfg, redis_client=shared_redis, redis_key_prefix="test")
    assert pod_a.is_distributed and pod_b.is_distributed

    # Pod A spends $0.60, Pod B spends $0.50 -> shared total is $1.10 > $1.00 cap!
    assert pod_a.authorize("fleet-agent", estimated_usd=0.60).allowed is True
    pod_a.record_usage("fleet-agent", actual_usd=0.60, actual_tokens=1000)

    # Pod B sees Pod A's spend immediately and blocks a $0.50 request!
    dec_b = pod_b.authorize("fleet-agent", estimated_usd=0.50)
    assert dec_b.allowed is False
    assert dec_b.decision == "BLOCK_HOURLY_BUDGET"
    assert dec_b.http_status == 402
    assert dec_b.remaining_hour_usd == pytest.approx(0.40, abs=1e-4)

    # Pod B admits two $0.10 calls -> total 3 calls/min -> Pod A hits RPM limit!
    pod_b.record_usage("fleet-agent", actual_usd=0.10, actual_tokens=200)
    pod_b.record_usage("fleet-agent", actual_usd=0.10, actual_tokens=200)
    dec_a_rpm = pod_a.authorize("fleet-agent", estimated_usd=0.05)
    assert dec_a_rpm.allowed is False
    assert dec_a_rpm.decision == "BLOCK_RATE_LIMIT"
    assert dec_a_rpm.http_status == 429


def test_cli_v080_flags_and_policy_file_loader(tmp_path: Path) -> None:
    parser = build_parser()
    args = parser.parse_args(
        [
            "--target",
            "https://api.moonshot.ai/v1",
            "--audit-hash-only",
            "--admin-token",
            "tok_123",
        ]
    )
    assert args.audit_hash_only is True
    assert args.admin_token == "tok_123"

    # Verify YAML parser loads all new v0.8.0 sections cleanly
    p = tmp_path / "p.yaml"
    p.write_text(
        "mode: shadow\nrequire_api_key: true\naudit_hash_only: true\nagents:\n  default:\n    max_calls_per_minute: 10\n",
        encoding="utf-8",
    )
    loaded = load_policy_file(p)
    assert loaded.mode == "shadow"
    assert loaded.require_api_key is True
    assert loaded.audit_hash_only is True

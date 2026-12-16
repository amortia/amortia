"""Tests for REQ-02 (MCP Streamable HTTP 2025-03-26), REQ-03 (Webhooks) & REQ-04 (Attribution Parquet)."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from eth_account import Account
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from amortia.core.audit import verify_audit_ledger
from amortia.core.schemas import CumulativeVoucher
from amortia.core.vouchers import encode_payment_header, sign_cumulative_voucher
from amortia.core.webhooks import WebhookDispatcher
from amortia.proxy.app import EconProxyState, create_proxy_app

PROVIDER_PK = "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"
CLIENT_PK = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
PROVIDER_ADDR = Account.from_key(PROVIDER_PK).address
CLIENT_ADDR = Account.from_key(CLIENT_PK).address
DUMMY_CONTRACT = "0x0000000000000000000000000000000000001234"


# ---------------------------------------------------------------------------
# REQ-02: Full MCP Streamable HTTP (2025-03-26 Spec)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_req02_mcp_streamable_http_session_sse_and_delete() -> None:
    seen: list[dict[str, Any]] = []
    mcp_upstream = FastAPI()

    @mcp_upstream.post("/mcp")
    async def mcp_post(req: Request) -> Response:
        body = await req.json()
        method = body.get("method")
        seen.append(
            {
                "verb": "POST",
                "method": method,
                "session": req.headers.get("mcp-session-id"),
                "proto": req.headers.get("mcp-protocol-version"),
            }
        )
        if method == "initialize":
            return JSONResponse(
                {"jsonrpc": "2.0", "id": body["id"], "result": {"protocolVersion": "2025-03-26"}},
                headers={"Mcp-Session-Id": "sess-mcp-999", "MCP-Protocol-Version": "2025-03-26"},
            )
        if method == "notifications/initialized":
            return Response(status_code=202, headers={"Mcp-Session-Id": "sess-mcp-999"})
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"content": [{"type": "text", "text": "tool-ok"}], "meta": {"output_tokens": 10}},
            },
            headers={"Mcp-Session-Id": "sess-mcp-999", "MCP-Protocol-Version": "2025-03-26"},
        )

    @mcp_upstream.get("/mcp")
    async def mcp_get(req: Request) -> StreamingResponse:
        seen.append(
            {
                "verb": "GET",
                "session": req.headers.get("mcp-session-id"),
                "last_event_id": req.headers.get("last-event-id"),
            }
        )

        async def _events():
            yield b"id: 42\nevent: message\ndata: {\"jsonrpc\":\"2.0\",\"method\":\"notifications/progress\"}\n\n"

        return StreamingResponse(
            _events(),
            media_type="text/event-stream",
            headers={"Mcp-Session-Id": "sess-mcp-999"},
        )

    @mcp_upstream.delete("/mcp")
    async def mcp_delete(req: Request) -> Response:
        seen.append({"verb": "DELETE", "session": req.headers.get("mcp-session-id")})
        return Response(status_code=204)

    state = EconProxyState(
        upstream_url="http://mcp-up.local",
        provider_private_key=PROVIDER_PK,
        settlement_contract=DUMMY_CONTRACT,
        chain_id=31337,
        pricing_mode="fixed",
        initial_unit_price_wei=1_000,
    )
    proxy_app = create_proxy_app(state, upstream_transport=httpx.ASGITransport(app=mcp_upstream))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy.local") as client:
        # 1. initialize returns Mcp-Session-Id & MCP-Protocol-Version
        r_init = await client.post(
            "/mcp",
            headers={"MCP-Protocol-Version": "2025-03-26"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        assert r_init.status_code == 200
        assert r_init.headers["mcp-session-id"] == "sess-mcp-999"
        assert r_init.headers["mcp-protocol-version"] == "2025-03-26"

        # 2. notifications/initialized returns 202 Accepted with empty body cleanly!
        r_notif = await client.post(
            "/mcp",
            headers={"Mcp-Session-Id": "sess-mcp-999", "MCP-Protocol-Version": "2025-03-26"},
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        assert r_notif.status_code == 202
        assert r_notif.content == b""

        # 3. Paid tools/call forwards Mcp-Session-Id bidirectionally
        voucher = sign_cumulative_voucher(
            CumulativeVoucher(
                client=CLIENT_ADDR,
                provider=PROVIDER_ADDR,
                channel_id=77,
                cumulative_authorized=10_000,
                max_call_cost=5_000,
                nonce=1,
                expiry=int(time.time()) + 300,
            ),
            private_key=CLIENT_PK,
            chain_id=31337,
            verifying_contract=DUMMY_CONTRACT,
        )
        r_call = await client.post(
            "/mcp",
            headers={
                "Mcp-Session-Id": "sess-mcp-999",
                "MCP-Protocol-Version": "2025-03-26",
                "X-PAYMENT": encode_payment_header(voucher),
            },
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "search"}},
        )
        assert r_call.status_code == 200
        assert r_call.headers["mcp-session-id"] == "sess-mcp-999"
        assert "X-PAYMENT-RESPONSE" in r_call.headers
        assert seen[-1]["session"] == "sess-mcp-999"

        # 4. GET /mcp server-initiated SSE stream with Last-Event-ID
        r_sse = await client.get(
            "/mcp",
            headers={"Mcp-Session-Id": "sess-mcp-999", "Last-Event-ID": "41"},
        )
        assert r_sse.status_code == 200
        assert "notifications/progress" in r_sse.text
        assert seen[-1] == {"verb": "GET", "session": "sess-mcp-999", "last_event_id": "41"}

        # 5. DELETE /mcp session teardown -> 204 No Content
        r_del = await client.delete("/mcp", headers={"Mcp-Session-Id": "sess-mcp-999"})
        assert r_del.status_code == 204
        assert seen[-1] == {"verb": "DELETE", "session": "sess-mcp-999"}


# ---------------------------------------------------------------------------
# REQ-03: Budget Threshold Webhooks (50%/80%/100%, Kill-Switch, Shadow, HMAC)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_req03_budget_webhooks_slack_pagerduty_hmac_and_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_WH_SECRET", "whsec_hmac_key_123")
    monkeypatch.setenv("TEST_PD_KEY", "pd_routing_key_abc")

    received: list[dict[str, Any]] = []
    webhook_sink = FastAPI()

    @webhook_sink.post("/services/slack")
    async def slack_hook(req: Request) -> JSONResponse:
        received.append({"dest": "slack", "body": await req.json()})
        return JSONResponse({"ok": True})

    @webhook_sink.post("/v2/enqueue")
    async def pd_hook(req: Request) -> JSONResponse:
        received.append({"dest": "pagerduty", "body": await req.json()})
        return JSONResponse({"status": "success"})

    @webhook_sink.post("/generic")
    async def generic_hook(req: Request) -> JSONResponse:
        raw = await req.body()
        sig = req.headers.get("x-amortia-signature", "")
        expected = "sha256=" + hmac.new(b"whsec_hmac_key_123", raw, hashlib.sha256).hexdigest()
        received.append({"dest": "generic", "sig_valid": hmac.compare_digest(sig, expected), "body": json.loads(raw)})
        return JSONResponse({"ok": True})

    llm_mock = FastAPI()

    @llm_mock.post("/v1/chat/completions")
    async def mock_llm(req: Request) -> JSONResponse:
        # gpt-4o: $2.50/1M in, $10.00/1M out -> 0 in + 30_000 out = $0.30/call
        return JSONResponse(
            {
                "id": "chat_wh",
                "model": "gpt-4o",
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 30_000},
            }
        )

    policy_file = tmp_path / "amortia.yaml"
    policy_file.write_text(
        """
mode: enforce
agents:
  alert-bot:
    max_spend_usd_per_hour: 1.00
webhooks:
  - url: http://hooks.slack.com/services/slack
    events: ["budget_warning", "budget_exceeded", "kill_switch", "shadow_would_block"]
    thresholds: [0.5, 0.8, 1.0]
    cooldown_seconds: 300
  - url: http://events.pagerduty.com/v2/enqueue
    routing_key_env: TEST_PD_KEY
    events: ["budget_exceeded", "kill_switch"]
    thresholds: [1.0]
    cooldown_seconds: 300
  - url: http://alerts.internal/generic
    secret_env: TEST_WH_SECRET
    events: ["budget_warning", "budget_exceeded", "kill_switch", "shadow_would_block"]
    thresholds: [0.5, 0.8, 1.0]
    cooldown_seconds: 300
""",
        encoding="utf-8",
    )

    dispatcher = WebhookDispatcher(transport=httpx.ASGITransport(app=webhook_sink))
    state = EconProxyState(
        upstream_url="http://llm.local",
        provider_private_key=PROVIDER_PK,
        settlement_contract=DUMMY_CONTRACT,
        chain_id=84532,
        metering_mode="cost_plus",
        policy_file=str(policy_file),
        webhook_dispatcher=dispatcher,
    )
    proxy_app = create_proxy_app(state, upstream_transport=httpx.ASGITransport(app=llm_mock))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy.local") as client:
        hdr = {"X-Agent-Id": "alert-bot"}
        payload = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}

        # Call 1: $0.30 (30%) -> below 50% threshold -> 0 alerts
        assert (await client.post("/v1/chat/completions", headers=hdr, json=payload)).status_code == 200
        await dispatcher.drain()
        assert len(received) == 0

        # Call 2: $0.60 (60%) -> crosses 50% -> Slack + HMAC Generic fire (NOT PagerDuty)
        assert (await client.post("/v1/chat/completions", headers=hdr, json=payload)).status_code == 200
        await dispatcher.drain()
        assert len(received) == 2
        slack_50 = next(r for r in received if r["dest"] == "slack")
        gen_50 = next(r for r in received if r["dest"] == "generic")
        assert "blocks" in slack_50["body"]
        assert gen_50["sig_valid"] is True
        assert gen_50["body"]["event"] == "budget_warning"
        assert gen_50["body"]["threshold"] == 0.5

        # Call 3: $0.90 (90%) -> crosses 80% -> Slack + Generic fire 80% warning
        assert (await client.post("/v1/chat/completions", headers=hdr, json=payload)).status_code == 200
        await dispatcher.drain()
        assert len(received) == 4
        assert received[-1]["body"]["threshold"] == 0.8

        # Call 4: $1.20 (120%) -> crosses 100% -> budget_exceeded fires to Slack + PagerDuty + Generic!
        assert (await client.post("/v1/chat/completions", headers=hdr, json=payload)).status_code == 200
        await dispatcher.drain()
        pd_events = [r for r in received if r["dest"] == "pagerduty"]
        assert len(pd_events) == 1
        assert pd_events[0]["body"]["routing_key"] == "pd_routing_key_abc"
        assert pd_events[0]["body"]["event_action"] == "trigger"

        # Call 5: now blocked at pre-call with 402 BLOCK_HOURLY_BUDGET; cooldown prevents duplicate spam
        r5 = await client.post("/v1/chat/completions", headers=hdr, json=payload)
        assert r5.status_code == 402
        await dispatcher.drain()
        count_before_repeat = len(received)
        r6 = await client.post("/v1/chat/completions", headers=hdr, json=payload)
        assert r6.status_code == 402
        await dispatcher.drain()
        assert len(received) == count_before_repeat  # Cooldown deduplicated!


# ---------------------------------------------------------------------------
# REQ-04: Per-Session / Per-User / W3C Traceparent Chargeback Parquet Columns
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_req04_chargeback_attribution_headers_and_flat_parquet_columns(
    tmp_path: Path,
) -> None:
    pq = pytest.importorskip("pyarrow.parquet")
    upstream_traceparents: list[str | None] = []
    llm_mock = FastAPI()

    @llm_mock.post("/v1/chat/completions")
    async def mock_llm(req: Request) -> JSONResponse:
        upstream_traceparents.append(req.headers.get("traceparent"))
        return JSONResponse(
            {
                "id": "chat_attr_1",
                "model": "gpt-4o-mini",
                "choices": [{"message": {"role": "assistant", "content": "hi"}}],
                "usage": {"prompt_tokens": 2000, "completion_tokens": 500},
            }
        )

    policy_file = tmp_path / "amortia.yaml"
    policy_file.write_text(
        """
mode: enforce
audit_hash_only: true
api_keys:
  amk_tenant_01:
    agent_id: wealth-advisor
    team: wealth-mgmt
    cost_center: cc-zurich-01
agents:
  wealth-advisor:
    max_spend_usd_per_hour: 10.0
""",
        encoding="utf-8",
    )

    pq_path = tmp_path / "chargeback.parquet"
    state = EconProxyState(
        upstream_url="http://llm.local",
        provider_private_key=PROVIDER_PK,
        settlement_contract=DUMMY_CONTRACT,
        chain_id=84532,
        metering_mode="cost_plus",
        policy_file=str(policy_file),
        audit_sink_url=str(pq_path),
    )
    proxy_app = create_proxy_app(state, upstream_transport=httpx.ASGITransport(app=llm_mock))
    traceparent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy.local") as client:
        r = await client.post(
            "/v1/chat/completions",
            headers={
                "Authorization": "Bearer amk_tenant_01",
                "X-Amortia-Session-Id": "sess_thread_42",
                "X-Amortia-User-Id": "tenant_zurich_client_7",
                "traceparent": traceparent,
            },
            json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "portfolio check"}]},
        )
        assert r.status_code == 200
        assert upstream_traceparents == [traceparent]
        assert r.headers["X-Amortia-Session-Id"] == "sess_thread_42"
        assert r.headers["X-Amortia-User-Id"] == "tenant_zurich_client_7"
        assert r.headers["X-Amortia-Trace-Id"] == "4bf92f3577b34da6a3ce929d0e0e4736"

    state.graceful_shutdown()

    # 1. Cryptographic verification still passes 100%
    rep = verify_audit_ledger(pq_path)
    assert rep.valid, f"Chargeback Parquet audit failed: {rep.errors}"
    assert rep.total_records == 1

    # 2. First-class flat Parquet columns ready for DuckDB / BigQuery / Snowflake SQL chargeback!
    table = pq.read_table(pq_path)
    row = table.to_pylist()[0]
    assert row["agent_id"] == "wealth-advisor"
    assert row["team"] == "wealth-mgmt"
    assert row["cost_center"] == "cc-zurich-01"
    assert row["session_id"] == "sess_thread_42"
    assert row["user_id"] == "tenant_zurich_client_7"
    assert row["trace_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert row["model"] == "gpt-4o-mini"
    assert row["input_tokens"] == 2000
    assert row["output_tokens"] == 500
    assert row["cost_usd"] == pytest.approx(0.0006, abs=1e-6)

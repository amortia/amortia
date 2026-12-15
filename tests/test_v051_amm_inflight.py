# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Julius Lhamo Landes (Amortia)
"""Unit and live concurrent ASGI tests for v0.5.1 in-flight VirtualAMMPool slot reservation (TN-09 Prop. 1)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse

from amortia.core.pricing import VirtualAMMPool
from amortia.proxy.app import EconProxyState, create_proxy_app
from amortia.router.client import EconomicMCPClient

PROVIDER_PK = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
CLIENT_PK = "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"
DUMMY_CONTRACT = "0x5FbDB2315678afecb367f032d93F642f64180aa3"


def test_virtual_amm_proposition1_closed_form_and_zero_drift() -> None:
    """Verify exact p(N) = p_0 * (R_0 / (R_0 - N))^2, V*R=k, and zero drift across 500 cycles."""
    r0 = 60.0
    p0 = 50.0
    pool = VirtualAMMPool(capacity_reserve=r0, virtual_usd_reserve=r0 * p0)
    k0 = pool.invariant_k

    # Nested reservations match Proposition 1 closed-form formula
    with pool.hold_capacity(10.0) as spot_10:
        expected_10 = p0 * (r0 / (r0 - 10.0)) ** 2
        assert spot_10 == pytest.approx(expected_10, rel=1e-12)
        assert pool.in_flight_units == pytest.approx(10.0)
        assert pool.capacity_reserve * pool.virtual_usd_reserve == pytest.approx(k0, rel=1e-12)
        with pool.hold_capacity(20.0) as spot_30:
            expected_30 = p0 * (r0 / (r0 - 30.0)) ** 2
            assert spot_30 == pytest.approx(expected_30, rel=1e-12)
            assert pool.in_flight_units == pytest.approx(30.0)
            assert pool.metadata()["utilization_ratio"] == pytest.approx(0.5, rel=1e-6)
        assert pool.marginal_price == pytest.approx(expected_10, rel=1e-12)

    assert pool.in_flight_units == 0.0
    assert pool.capacity_reserve == pytest.approx(r0, rel=1e-12)
    assert pool.marginal_price == pytest.approx(p0, rel=1e-12)

    # 500 repeated cycles produce zero floating-point drift
    for _ in range(500):
        with pool.hold_capacity(1.0):
            pass
    assert pool.capacity_reserve == pytest.approx(r0, rel=1e-12)
    assert pool.virtual_usd_reserve == pytest.approx(r0 * p0, rel=1e-12)
    assert pool.in_flight_units == 0.0


def test_virtual_amm_saturation_floor_is_order_independent() -> None:
    """When N(t) >= R_0, capacity clamps cleanly at min_reserve until N drops back below R_0 - min_reserve."""
    pool = VirtualAMMPool(
        capacity_reserve=10.0,
        virtual_usd_reserve=1000.0,
        min_reserve_fraction=0.10,  # min_reserve = 1.0 -> max spot = 100x p0
    )
    cms = [pool.hold_capacity(1.0) for _ in range(12)]
    for cm in cms:
        cm.__enter__()

    assert pool.in_flight_units == pytest.approx(12.0)
    assert pool.capacity_reserve == pytest.approx(1.0)
    assert pool.marginal_price == pytest.approx(100.0 * 100.0)

    # Releasing 2 slots (12 -> 10) still leaves 10 >= 9 occupied -> stays clamped at min_reserve
    cms[0].__exit__(None, None, None)
    cms[1].__exit__(None, None, None)
    assert pool.in_flight_units == pytest.approx(10.0)
    assert pool.capacity_reserve == pytest.approx(1.0)

    # Releasing 2 more (10 -> 8) smoothly rises back along V*R=k to R = 2.0
    cms[2].__exit__(None, None, None)
    cms[3].__exit__(None, None, None)
    assert pool.in_flight_units == pytest.approx(8.0)
    assert pool.capacity_reserve == pytest.approx(2.0)
    assert pool.marginal_price == pytest.approx(100.0 * (10.0 / 2.0) ** 2)

    for cm in cms[4:]:
        cm.__exit__(None, None, None)
    assert pool.in_flight_units == 0.0
    assert pool.capacity_reserve == pytest.approx(10.0)
    assert pool.marginal_price == pytest.approx(100.0)


def test_virtual_amm_exception_safety() -> None:
    """Slots MUST replenish even if upstream raises an unhandled exception."""
    pool = VirtualAMMPool(capacity_reserve=20.0, virtual_usd_reserve=2000.0)
    with pytest.raises(RuntimeError, match="boom"), pool.hold_capacity(5.0):
        assert pool.in_flight_units == 5.0
        assert pool.marginal_price > 100.0
        raise RuntimeError("boom")

    assert pool.in_flight_units == 0.0
    assert pool.capacity_reserve == pytest.approx(20.0)
    assert pool.marginal_price == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_proxy_amm_inflight_reservation_and_prometheus_metrics() -> None:
    """Live concurrent ASGI calls spike VirtualAMMPool price while active and replenish on exit."""
    entered = asyncio.Event()
    release = asyncio.Event()
    in_flight_seen = 0

    upstream = FastAPI()

    @upstream.post("/mcp")
    async def mcp_slow(payload: dict) -> dict:
        nonlocal in_flight_seen
        in_flight_seen += 1
        if in_flight_seen >= 3:
            entered.set()
        await release.wait()
        return {
            "jsonrpc": "2.0",
            "id": payload.get("id", "1"),
            "result": {"content": [{"type": "text", "text": "ok"}], "meta": {"output_tokens": 10}},
        }

    base_price = 10**14
    state = EconProxyState(
        upstream_url="http://slow-up.local",
        provider_private_key=PROVIDER_PK,
        settlement_contract=DUMMY_CONTRACT,
        chain_id=31337,
        pricing_mode="amm",
        initial_unit_price_wei=base_price,
        max_capacity=1.0,  # R_0 = 10.0 slots
        metering_mode="per_call",
    )
    proxy_app = create_proxy_app(state, upstream_transport=httpx.ASGITransport(app=upstream))
    transport = httpx.ASGITransport(app=proxy_app)

    # Launch 3 distinct concurrent clients so each holds its own channel and hits upstream simultaneously
    pks = [
        "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d",
        "0x5de4111afa1a4b94908f83103eb1f1706367c2e68ca870fc3fb9a804cdab365a",
        "0x7c852118294e51e653712a81e05800f419141751be58f605c371e15141b007a6",
    ]
    clients = [
        EconomicMCPClient(pk, budget_wei=10**17, max_units_per_call=10, transport=transport)
        for pk in pks
    ]

    tasks = [
        asyncio.create_task(c.call_tool("http://proxy.local", "slow_op", {"i": idx}, request_id=idx + 1))
        for idx, c in enumerate(clients)
    ]

    await asyncio.wait_for(entered.wait(), timeout=5.0)

    # While 3 calls are actively in-flight on R_0 = 10: R = 7 -> p = p0 * (10/7)^2 ≈ 2.0408 * p0
    async with httpx.AsyncClient(transport=transport) as probe:
        status = (await probe.get("http://proxy.local/econ/status")).json()
        metrics_text = (await probe.get("http://proxy.local/metrics")).text

    assert status["amm_info"]["in_flight_units"] == pytest.approx(3.0)
    assert status["amm_info"]["capacity_reserve"] == pytest.approx(7.0)
    expected_spot = round(base_price * (10.0 / 7.0) ** 2)
    assert status["unit_price_wei"] == pytest.approx(expected_spot, rel=1e-6)
    assert 'amortia_proxy_in_flight_units{pricing_mode="amm",settlement_token="native"} 3.0' in metrics_text

    # Release upstream and confirm all 3 succeed and reserves replenish cleanly back to base_price
    release.set()
    results = await asyncio.gather(*tasks)
    assert len(results) == 3
    for resp, receipt in results:
        assert resp["result"]["content"][0]["text"] == "ok"
        assert receipt.actual_cost > 0

    assert state.amm.in_flight_units == 0.0
    assert state.current_unit_price_wei() == base_price


@pytest.mark.asyncio
async def test_proxy_amm_sse_stream_reserves_and_replenishes() -> None:
    """SSE streams hold an AMM capacity slot for the stream lifetime and replenish upon completion."""
    chunk_sent = asyncio.Event()
    finish_stream = asyncio.Event()

    upstream = FastAPI()

    @upstream.post("/a2a")
    async def a2a_stream() -> StreamingResponse:
        async def _gen():
            yield b'data: {"delta": "hello world"}\n\n'
            chunk_sent.set()
            await finish_stream.wait()
            yield b'data: {"delta": "done", "usage": {"output_tokens": 5}}\n\n'

        return StreamingResponse(_gen(), media_type="text/event-stream")

    base_price = 10**14
    state = EconProxyState(
        upstream_url="http://sse-up.local",
        provider_private_key=PROVIDER_PK,
        settlement_contract=DUMMY_CONTRACT,
        chain_id=31337,
        pricing_mode="amm",
        initial_unit_price_wei=base_price,
        max_capacity=1.0,  # R_0 = 10.0
        metering_mode="per_call",
    )
    proxy_app = create_proxy_app(state, upstream_transport=httpx.ASGITransport(app=upstream))
    transport = httpx.ASGITransport(app=proxy_app)

    # Prime a valid voucher via 402 quote then open streaming request
    import time

    from eth_account import Account

    from amortia.core.schemas import CumulativeVoucher
    from amortia.core.vouchers import encode_payment_header, sign_cumulative_voucher

    client_addr = Account.from_key(CLIENT_PK).address
    voucher = sign_cumulative_voucher(
        CumulativeVoucher(
            client=client_addr,
            provider=state.provider_address,
            channel_id=7,
            cumulative_authorized=base_price * 5,
            max_call_cost=base_price * 2,
            nonce=1,
            expiry=int(time.time()) + 300,
        ),
        CLIENT_PK,
        31337,
        DUMMY_CONTRACT,
    )

    chunks: list[str] = []

    async def _consume_stream() -> None:
        async with (
            httpx.AsyncClient(transport=transport) as c,
            c.stream(
                "POST",
                "http://proxy.local/a2a",
                json={"jsonrpc": "2.0", "id": "s1", "method": "tasks/sendSubscribe", "params": {"id": "t1"}},
                headers={"Accept": "text/event-stream", "X-PAYMENT": encode_payment_header(voucher)},
            ) as resp,
        ):
            assert resp.status_code == 200
            async for line in resp.aiter_lines():
                if line:
                    chunks.append(line)

    stream_task = asyncio.create_task(_consume_stream())
    await asyncio.wait_for(chunk_sent.wait(), timeout=5.0)

    # While SSE stream is open, 1 slot is reserved (R = 9 -> price = p0 * (10/9)^2)
    assert state.amm.in_flight_units == pytest.approx(1.0)
    assert state.current_unit_price_wei() > base_price

    finish_stream.set()
    await asyncio.wait_for(stream_task, timeout=5.0)

    # After stream finishes, slot is replenished cleanly and econ-receipt trailer was emitted
    assert state.amm.in_flight_units == 0.0
    assert state.current_unit_price_wei() == base_price
    assert any("event: econ-receipt" in line for line in chunks)
    receipt_lines = [line[6:] for line in chunks if line.startswith("data:") and "output_hash" in line]
    assert len(receipt_lines) == 1
    assert json.loads(receipt_lines[0])["actual_cost"] == base_price

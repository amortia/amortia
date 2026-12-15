"""Tests for A2A Agent Card x-econ injection, stake filtering, urgency routing,
Virtual AMM congestion spillover, and dual-provider settlement on Anvil.
"""

from __future__ import annotations

import os
import subprocess
import time

import httpx
import pytest
from eth_account import Account
from test_walking_skeleton import (
    ARTIFACT_PATH,
    CLIENT1_PK,
    PROVIDER_PK,
    _anvil_binary,
    _deploy_escrow_contract,
    _deposit_escrow,
    _find_free_port,
)
from web3 import Web3

from amortia.proxy.app import EconProxyState, create_proxy_app
from amortia.router.router import MultiProviderA2ARouter
from examples.a2a_specialist_agent.server import create_a2a_agent

# Anvil account 3 for second competing A2A specialist provider
PROVIDER2_PK = "0x7c852118294e51e653712a81e05800f419141751be58f605c371e15141b007a6"
PROVIDER3_PK = "0x47e179ec197488593b187f80a00eb0da91f1b9d0b13f8733639f19c30a34926a"
DUMMY_CONTRACT = "0x0000000000000000000000000000000000001234"


@pytest.mark.asyncio
async def test_a2a_agent_card_injection_stake_filter_and_urgency_routing() -> None:
    fast_agent = create_a2a_agent(name="Fast Premium Analyst", simulated_latency_ms=5, tokens_per_task=20)
    cheap_agent = create_a2a_agent(name="Cheap Economy Analyst", simulated_latency_ms=5, tokens_per_task=20)
    unbonded_agent = create_a2a_agent(name="Unbonded Rogue Agent", simulated_latency_ms=1, tokens_per_task=10)

    fast_state = EconProxyState(
        upstream_url="http://fast-up.local",
        provider_private_key=PROVIDER_PK,
        settlement_contract=DUMMY_CONTRACT,
        chain_id=31337,
        pricing_mode="eip1559",
        initial_unit_price_wei=3 * 10**14,
        estimated_latency_s=0.02,
        staked_collateral_wei=5 * 10**18,
        erc8004_agent_id=101,
    )
    cheap_state = EconProxyState(
        upstream_url="http://cheap-up.local",
        provider_private_key=PROVIDER2_PK,
        settlement_contract=DUMMY_CONTRACT,
        chain_id=31337,
        pricing_mode="amm",
        initial_unit_price_wei=1 * 10**14,
        max_capacity=1.2,  # VirtualAMMPool reserve = 12.0 units -> ramps smoothly on bursts
        estimated_latency_s=0.60,
        staked_collateral_wei=5 * 10**18,
        erc8004_agent_id=102,
    )
    unbonded_state = EconProxyState(
        upstream_url="http://rogue-up.local",
        provider_private_key=PROVIDER3_PK,
        settlement_contract=DUMMY_CONTRACT,
        chain_id=31337,
        pricing_mode="eip1559",
        initial_unit_price_wei=1 * 10**12,  # Dirt cheap but zero stake!
        estimated_latency_s=0.01,
        staked_collateral_wei=0,
        erc8004_agent_id=999,
    )

    fast_proxy = create_proxy_app(fast_state, upstream_transport=httpx.ASGITransport(app=fast_agent))
    cheap_proxy = create_proxy_app(cheap_state, upstream_transport=httpx.ASGITransport(app=cheap_agent))
    unbonded_proxy = create_proxy_app(
        unbonded_state, upstream_transport=httpx.ASGITransport(app=unbonded_agent)
    )

    transports = {
        "http://fast.local": httpx.ASGITransport(app=fast_proxy),
        "http://cheap.local": httpx.ASGITransport(app=cheap_proxy),
        "http://rogue.local": httpx.ASGITransport(app=unbonded_proxy),
    }

    # 1. Verify raw A2A agent has no x-econ, while proxied Agent Card injects live x-econ
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fast_agent)) as raw_c:
        raw_card = (await raw_c.get("http://fast-up.local/.well-known/agent.json")).json()
        assert "x-econ" not in raw_card

    async with httpx.AsyncClient(transport=transports["http://fast.local"]) as prox_c:
        prox_card = (await prox_c.get("http://fast.local/.well-known/agent.json")).json()
        assert prox_card["x-econ"]["erc8004_agent_id"] == 101
        assert prox_card["x-econ"]["unit_price_wei"] == 3 * 10**14

    # 2. Router enforces min_stake_wei -> excludes rogue unbonded provider
    router = MultiProviderA2ARouter(
        private_key=CLIENT1_PK,
        provider_urls=["http://fast.local", "http://cheap.local", "http://rogue.local"],
        budget_wei=10**17,
        min_stake_wei=10**18,
        max_units_per_call=4,
        transports=transports,
    )
    eligible = await router.discover_providers()
    eligible_urls = {p.base_url for p in eligible}
    assert eligible_urls == {"http://fast.local", "http://cheap.local"}

    # 3. High-urgency task routes to fast provider; low-urgency task routes to cheap provider
    sel_urgent, resp_urgent, rec_urgent = await router.send_a2a_task(
        task_id="t-urgent",
        text="urgent risk alert",
        alpha_urgency_wei_per_s=2 * 10**15,
        gamma_risk_wei=10**14,
        estimated_units=2.0,
    )
    assert sel_urgent == "http://fast.local"
    assert "[Fast Premium Analyst]" in resp_urgent["result"]["artifacts"][0]["parts"][0]["text"]
    assert rec_urgent.actual_cost > 0

    sel_cheap, resp_cheap, _ = await router.send_a2a_task(
        task_id="t-cheap-1",
        text="background batch summary",
        alpha_urgency_wei_per_s=1 * 10**13,
        gamma_risk_wei=10**14,
        estimated_units=2.0,
    )
    assert sel_cheap == "http://cheap.local"
    assert "[Cheap Economy Analyst]" in resp_cheap["result"]["artifacts"][0]["parts"][0]["text"]

    # 4. Concurrent in-flight load drives up cheap provider's Virtual AMM price -> automatic spillover to fast!
    # Hold in-flight AMM slots (matching live concurrent requests per TN-09 Prop. 1)
    selections = [sel_cheap]
    with cheap_state.amm_capacity_slot(units=8.0):
        # While 8/12 slots are occupied in-flight, cheap AMM spot price jumps 9x -> router spills to fast!
        assert cheap_state.current_unit_price_wei() > 1 * 10**14
        for idx in range(2, 5):
            selected, _, _ = await router.send_a2a_task(
                task_id=f"t-cheap-{idx}",
                text="background batch summary",
                alpha_urgency_wei_per_s=1 * 10**13,
                gamma_risk_wei=10**14,
                estimated_units=2.0,
                request_id=idx,
            )
            selections.append(selected)

    assert "http://fast.local" in selections[1:]
    # Once in-flight burst drains, VirtualAMMPool replenishes cleanly back to calm base price
    assert cheap_state.current_unit_price_wei() == 1 * 10**14


@pytest.mark.asyncio
async def test_a2a_dual_provider_on_chain_settlement_on_anvil() -> None:
    assert ARTIFACT_PATH.exists(), "Run `forge build` in contracts/ first"

    port = _find_free_port()
    rpc_url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [_anvil_binary(), "--port", str(port), "--silent"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        env=os.environ.copy(),
    )

    try:
        w3 = Web3(Web3.HTTPProvider(rpc_url))
        deadline = time.time() + 10.0
        while time.time() < deadline and not w3.is_connected():
            time.sleep(0.1)
        assert w3.is_connected(), "Anvil failed to start"

        chain_id = w3.eth.chain_id
        contract_addr, abi = _deploy_escrow_contract(w3, PROVIDER_PK)
        escrow = w3.eth.contract(address=contract_addr, abi=abi)

        deposit_wei = 10**17
        _deposit_escrow(w3, contract_addr, abi, CLIENT1_PK, deposit_wei)

        fast_state = EconProxyState(
            upstream_url="http://fast-up.local",
            provider_private_key=PROVIDER_PK,
            settlement_contract=contract_addr,
            chain_id=chain_id,
            pricing_mode="eip1559",
            initial_unit_price_wei=3 * 10**14,
            estimated_latency_s=0.02,
            staked_collateral_wei=5 * 10**18,
            rpc_url=rpc_url,
        )
        cheap_state = EconProxyState(
            upstream_url="http://cheap-up.local",
            provider_private_key=PROVIDER2_PK,
            settlement_contract=contract_addr,
            chain_id=chain_id,
            pricing_mode="amm",
            initial_unit_price_wei=1 * 10**14,
            estimated_latency_s=0.50,
            staked_collateral_wei=5 * 10**18,
            rpc_url=rpc_url,
        )

        fast_proxy = create_proxy_app(
            fast_state,
            upstream_transport=httpx.ASGITransport(app=create_a2a_agent(name="Fast")),
        )
        cheap_proxy = create_proxy_app(
            cheap_state,
            upstream_transport=httpx.ASGITransport(app=create_a2a_agent(name="Cheap")),
        )
        transports = {
            "http://fast.local": httpx.ASGITransport(app=fast_proxy),
            "http://cheap.local": httpx.ASGITransport(app=cheap_proxy),
        }

        router = MultiProviderA2ARouter(
            private_key=CLIENT1_PK,
            provider_urls=["http://fast.local", "http://cheap.local"],
            budget_wei=10**16,
            min_stake_wei=10**18,
            transports=transports,
        )

        # Route 1 urgent task to fast, 1 non-urgent task to cheap
        s1, _, r1 = await router.send_a2a_task("t1", "urgent", 2 * 10**15, 10**14)
        s2, _, r2 = await router.send_a2a_task("t2", "chill", 1 * 10**13, 10**14)
        assert {s1, s2} == {"http://fast.local", "http://cheap.local"}

        # Both providers settle independently against the same client's EscrowBatchSettlement balance
        async with httpx.AsyncClient(transport=transports["http://fast.local"]) as c_fast:
            settle_fast = (await c_fast.post("http://fast.local/admin/settle")).json()
        async with httpx.AsyncClient(transport=transports["http://cheap.local"]) as c_cheap:
            settle_cheap = (await c_cheap.post("http://cheap.local/admin/settle")).json()

        assert settle_fast["settled"] is True
        assert settle_cheap["settled"] is True
        assert settle_fast["delta_wei"] + settle_cheap["delta_wei"] == r1.actual_cost + r2.actual_cost

        client1_addr = Account.from_key(CLIENT1_PK).address
        assert escrow.functions.escrowBalance(client1_addr).call() == deposit_wei - router.total_spent_wei
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

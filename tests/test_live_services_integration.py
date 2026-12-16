"""Live real-server integration tests against real Valkey/Redis, PostgreSQL, and MinIO/S3 WORM.

These tests are automatically skipped unless the corresponding environment variables are set:
- ``AMORTIA_LIVE_REDIS_URL``    (e.g. ``valkey://127.0.0.1:6379/0``)
- ``AMORTIA_LIVE_POSTGRES_URL`` (e.g. ``postgresql://amortia:amortia@127.0.0.1:5432/amortia``)
- ``AMORTIA_LIVE_S3_ENDPOINT``  (e.g. ``http://127.0.0.1:9000`` with ``AWS_ACCESS_KEY_ID`` / ``AWS_SECRET_ACCESS_KEY``)

Run locally with Docker Compose (Valkey 8 + Postgres 16 + MinIO) or in GitHub Actions live-services CI.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from typing import Any

import httpx
import pytest
from eth_account import Account
from fastapi import FastAPI

from amortia.core.audit import AuditLedger, verify_audit_ledger
from amortia.core.policy import LocalPolicyEngine, PolicyConfig
from amortia.core.schemas import CumulativeVoucher
from amortia.core.storage import (
    ChannelConflictError,
    PostgresVoucherStore,
    RedisVoucherStore,
    create_voucher_store,
)
from amortia.core.vouchers import encode_payment_header, sign_cumulative_voucher
from amortia.proxy.app import EconProxyState, create_proxy_app

PROVIDER_PK = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
CLIENT_PK = "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"
PROVIDER_ADDR = Account.from_key(PROVIDER_PK).address
CLIENT_ADDR = Account.from_key(CLIENT_PK).address
CONTRACT_ADDR = "0x82120fFb9F3e073Cc34e7829E2a59295313D9417"
CHAIN_ID = 84532

LIVE_REDIS_URL = os.environ.get("AMORTIA_LIVE_REDIS_URL", "").strip()
LIVE_POSTGRES_URL = os.environ.get("AMORTIA_LIVE_POSTGRES_URL", "").strip()
LIVE_S3_ENDPOINT = os.environ.get("AMORTIA_LIVE_S3_ENDPOINT", "").strip()
LIVE_S3_BUCKET = os.environ.get("AMORTIA_LIVE_S3_BUCKET", "amortia-worm-test").strip()


def _make_upstream() -> FastAPI:
    up = FastAPI()

    @up.post("/mcp")
    async def mcp(payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": payload.get("id", "1"),
            "result": {"content": [{"type": "text", "text": "live-ok"}], "meta": {"output_tokens": 10}},
        }

    return up


def _voucher(
    *,
    channel_id: int,
    nonce: int,
    cumulative_authorized: int = 10**20,
    max_call_cost: int = 10**18,
    client_pk: str = CLIENT_PK,
) -> CumulativeVoucher:
    cli_addr = Account.from_key(client_pk).address
    return sign_cumulative_voucher(
        CumulativeVoucher(
            client=cli_addr,
            provider=PROVIDER_ADDR,
            channel_id=channel_id,
            cumulative_authorized=cumulative_authorized,
            max_call_cost=max_call_cost,
            nonce=nonce,
            expiry=int(time.time()) + 3600,
        ),
        private_key=client_pk,
        chain_id=CHAIN_ID,
        verifying_contract=CONTRACT_ADDR,
    )


@pytest.mark.skipif(not LIVE_REDIS_URL, reason="Set AMORTIA_LIVE_REDIS_URL to run live Valkey/Redis tests")
@pytest.mark.asyncio
async def test_live_valkey_uint256_lua_cas_and_ttl_leased_shared_amm() -> None:
    prefix = f"amortia-live-{uuid.uuid4().hex[:8]}"
    store = RedisVoucherStore(LIVE_REDIS_URL, key_prefix=prefix)
    try:
        # 1. Exact uint256 arithmetic inside real Valkey/Redis Lua 5.1 (> 2^63 - 1 and > 2^53)
        huge_auth = 80_000 * 10**18
        c1 = 15_000 * 10**18 + 123456789
        c2 = 25_000 * 10**18 + 987654321
        chan_id = int(time.time() * 1000) % 10**9

        v1 = _voucher(channel_id=chan_id, nonce=1, cumulative_authorized=huge_auth, max_call_cost=c1)
        r1 = store.commit_call(v1, c1)
        assert r1.cumulative_metered_wei == c1

        # Exact stale nonce rejection inside real Lua
        with pytest.raises(ChannelConflictError) as exc_stale:
            store.commit_call(v1, c1)
        assert exc_stale.value.code == "stale_nonce"

        v2 = _voucher(channel_id=chan_id, nonce=2, cumulative_authorized=huge_auth, max_call_cost=c2)
        r2 = store.commit_call(v2, c2)
        assert r2.cumulative_metered_wei == c1 + c2

        # Over-authorized call rejected atomically
        v3 = _voucher(channel_id=chan_id, nonce=3, cumulative_authorized=huge_auth, max_call_cost=50_000 * 10**18)
        with pytest.raises(ChannelConflictError) as exc_over:
            store.commit_call(v3, 50_000 * 10**18)
        assert exc_over.value.code == "insufficient_cumulative_authorization"

        # Monotonic mark_settled inside real Lua
        store.mark_settled(CLIENT_ADDR, chan_id, c1 + c2)
        store.mark_settled(CLIENT_ADDR, chan_id, c1)  # must not regress
        loaded = store.get(CLIENT_ADDR, chan_id)
        assert loaded is not None
        assert loaded.last_settled_wei == c1 + c2

        # 2. Real TTL-leased shared AMM ZSET reaping (simulating crashed pod)
        pool_key = f"pool-{uuid.uuid4().hex[:6]}"
        lease_ok, n1 = store.acquire_amm_slot(pool_key, units=3.0, lease_ttl_s=10.0)
        assert n1 == pytest.approx(3.0)
        _crashed_lease, n2 = store.acquire_amm_slot(pool_key, units=5.0, lease_ttl_s=0.35)
        assert n2 == pytest.approx(8.0)

        await asyncio.sleep(0.45)
        # Crashed pod's 0.35s lease auto-reaped; healthy 10s lease still active!
        assert store.get_amm_in_flight(pool_key) == pytest.approx(3.0)
        after_release = store.release_amm_slot(pool_key, lease_ok)
        assert after_release == pytest.approx(0.0)

        # 3. Two independent stateless proxy replicas sharing real Valkey
        up = _make_upstream()
        st_a = EconProxyState(
            "http://up", PROVIDER_PK, CONTRACT_ADDR, CHAIN_ID,
            pricing_mode="amm", initial_unit_price_wei=1_000, max_capacity=2.0, voucher_store=store,
        )
        st_b = EconProxyState(
            "http://up", PROVIDER_PK, CONTRACT_ADDR, CHAIN_ID,
            pricing_mode="amm", initial_unit_price_wei=1_000, max_capacity=2.0, voucher_store=store,
        )
        app_a = create_proxy_app(st_a, upstream_transport=httpx.ASGITransport(app=up))
        app_b = create_proxy_app(st_b, upstream_transport=httpx.ASGITransport(app=up))

        with st_a.amm_capacity_slot(10.0):
            assert st_b.base_unit_price_wei() == 4_000
        assert st_b.base_unit_price_wei() == 1_000

        live_ch = chan_id + 7
        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app_a), base_url="http://a") as ca,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app_b), base_url="http://b") as cb,
        ):
            va = _voucher(channel_id=live_ch, nonce=1, cumulative_authorized=50_000, max_call_cost=5_000)
            payload = {"jsonrpc": "2.0", "id": "1", "method": "tools/call", "params": {"name": "ping"}}
            assert (await ca.post("/mcp", json=payload, headers={"X-PAYMENT": encode_payment_header(va)})).status_code == 200
            # Replaying nonce=1 against Pod B -> 402
            assert (await cb.post("/mcp", json=payload, headers={"X-PAYMENT": encode_payment_header(va)})).status_code == 402
            vb = _voucher(channel_id=live_ch, nonce=2, cumulative_authorized=50_000, max_call_cost=5_000)
            assert (await cb.post("/mcp", json=payload, headers={"X-PAYMENT": encode_payment_header(vb)})).status_code == 200

        # 4. Real Valkey Lua distributed policy spend counters shared across 2 stateless replicas
        pol_cfg = PolicyConfig.from_dict(
            {"agents": {"shared-agent": {"max_spend_usd_per_hour": 1.00, "max_calls_per_minute": 3}}}
        )
        pol_a = LocalPolicyEngine(pol_cfg, redis_client=store._client, redis_key_prefix=prefix)
        pol_b = LocalPolicyEngine(pol_cfg, redis_client=store._client, redis_key_prefix=prefix)
        assert pol_a.authorize("shared-agent", estimated_usd=0.70).allowed is True
        pol_a.record_usage("shared-agent", actual_usd=0.70, actual_tokens=1500)
        # Pod B immediately sees Pod A's $0.70 spend in real Valkey and blocks a $0.40 call!
        dec_b = pol_b.authorize("shared-agent", estimated_usd=0.40)
        assert dec_b.allowed is False and dec_b.decision == "BLOCK_HOURLY_BUDGET"
        assert dec_b.remaining_hour_usd == pytest.approx(0.30, abs=1e-3)
    finally:
        store.close()


@pytest.mark.skipif(not LIVE_POSTGRES_URL, reason="Set AMORTIA_LIVE_POSTGRES_URL to run live Postgres tests")
@pytest.mark.asyncio
async def test_live_postgres_pooled_for_update_concurrent_writers() -> None:
    store = create_voucher_store(LIVE_POSTGRES_URL)
    assert isinstance(store, PostgresVoucherStore)
    assert store.pooled is True
    try:
        chan_id = int(time.time() * 1000) % 10**9 + 100_000

        # Fire 12 concurrent tasks attempting to commit the SAME nonce=1 simultaneously:
        # Exactly ONE must succeed; all 11 concurrent racers must hit ChannelConflictError("stale_nonce")!
        v1 = _voucher(channel_id=chan_id, nonce=1, cumulative_authorized=10**18, max_call_cost=10_000)

        async def _try_commit() -> str:
            try:
                await store.async_commit_call(v1, 1_000)
                return "ok"
            except ChannelConflictError as exc:
                return exc.code

        outcomes = await asyncio.gather(*[_try_commit() for _ in range(12)])
        assert outcomes.count("ok") == 1
        assert outcomes.count("stale_nonce") == 11

        # Sequential monotonic commits from separate threads/pool connections
        for n in range(2, 12):
            vn = _voucher(channel_id=chan_id, nonce=n, cumulative_authorized=10**18, max_call_cost=10_000)
            rec = await store.async_commit_call(vn, 1_000)
            assert rec.cumulative_metered_wei == n * 1_000

        loaded = store.get(CLIENT_ADDR, chan_id)
        assert loaded is not None
        assert loaded.latest_voucher.nonce == 11
        assert loaded.cumulative_metered_wei == 11_000

        # REQ-07: Real PostgreSQL 16 distributed policy counters shared across 2 stateless replicas
        pg_aid = f"pg-live-{chan_id}"
        pg_cfg = PolicyConfig.from_dict({"agents": {pg_aid: {"max_spend_usd_per_hour": 1.00}}})
        pg_pol_a = LocalPolicyEngine(pg_cfg, postgres_store=store)
        pg_pol_b = LocalPolicyEngine(pg_cfg, postgres_store=store)
        assert pg_pol_a.counter_backend == "postgres"
        assert pg_pol_a.authorize(pg_aid, estimated_usd=0.75).allowed is True
        pg_pol_a.record_usage(pg_aid, actual_usd=0.75, actual_tokens=900)
        dec_pg_b = pg_pol_b.authorize(pg_aid, estimated_usd=0.35)
        assert dec_pg_b.allowed is False and dec_pg_b.decision == "BLOCK_HOURLY_BUDGET"
    finally:
        store.close()


@pytest.mark.skipif(not LIVE_S3_ENDPOINT, reason="Set AMORTIA_LIVE_S3_ENDPOINT to run live MinIO/S3 WORM tests")
@pytest.mark.asyncio
async def test_live_minio_s3_worm_parquet_flush_and_verify() -> None:
    boto3 = pytest.importorskip("boto3")
    pytest.importorskip("pyarrow.parquet")

    region = os.environ.get("AWS_DEFAULT_REGION", "us-east-1")
    s3 = boto3.client("s3", endpoint_url=LIVE_S3_ENDPOINT, region_name=region)

    # Ensure Object-Lock-enabled bucket exists on MinIO
    existing = {b["Name"] for b in s3.list_buckets().get("Buckets", [])}
    if LIVE_S3_BUCKET not in existing:
        s3.create_bucket(Bucket=LIVE_S3_BUCKET, ObjectLockEnabledForBucket=True)

    run_prefix = f"live-ci-{uuid.uuid4().hex[:8]}"
    sink_uri = (
        f"s3://{LIVE_S3_BUCKET}/{run_prefix}/"
        f"?format=parquet&worm=governance&retention_days=1&batch_size=2"
        f"&endpoint_url={LIVE_S3_ENDPOINT}&region={region}"
    )

    ledger = AuditLedger(sink_uri)
    up = _make_upstream()
    state = EconProxyState(
        "http://up", PROVIDER_PK, CONTRACT_ADDR, CHAIN_ID,
        pricing_mode="fixed", initial_unit_price_wei=1_000, audit_ledger=ledger,
    )
    app = create_proxy_app(state, upstream_transport=httpx.ASGITransport(app=up))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as c:
        for n in range(1, 5):
            v = _voucher(channel_id=909, nonce=n, cumulative_authorized=50_000, max_call_cost=5_000)
            resp = await c.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": str(n), "method": "tools/call", "params": {"name": "worm_test"}},
                headers={"X-PAYMENT": encode_payment_header(v)},
            )
            assert resp.status_code == 200
    ledger.flush()

    # Verify directly from live MinIO S3 WORM bucket across both flushed Parquet segments!
    verify_uri = f"s3://{LIVE_S3_BUCKET}/{run_prefix}/?endpoint_url={LIVE_S3_ENDPOINT}&region={region}"
    report = verify_audit_ledger(verify_uri)
    assert report.valid is True, f"Verification failed: {report.errors}"
    assert report.total_records == 4
    assert report.verified_vouchers == 4
    assert report.verified_receipts == 4
    assert report.total_metered_wei == 4_000

    # Confirm MinIO actually enforced ObjectLockMode=GOVERNANCE on every uploaded Parquet object
    objs = s3.list_objects_v2(Bucket=LIVE_S3_BUCKET, Prefix=f"{run_prefix}/").get("Contents", [])
    assert len(objs) == 2
    for obj in objs:
        retention = s3.get_object_retention(Bucket=LIVE_S3_BUCKET, Key=obj["Key"])["Retention"]
        assert retention["Mode"] == "GOVERNANCE"

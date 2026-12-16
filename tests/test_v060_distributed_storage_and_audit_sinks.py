"""Tests for v0.6.0 enterprise storage & compliance upgrades:

1. Redis / Valkey stateless multi-replica VoucherStore (uint256 Lua CAS + TTL-leased shared AMM slots).
2. Hardened multi-writer PostgreSQL VoucherStore (ConnectionPool + SELECT ... FOR UPDATE + UniqueViolation retry).
3. Local Parquet, S3 Object Lock (WORM), and GCS Object Retention Lock (WORM) audit sinks + verifier.
4. Proxy-side ``--audit-sink`` & ``amortia-proxy init --storage redis|valkey`` CLI wiring.
"""

from __future__ import annotations

import base64
import contextlib
import datetime as dt
import hashlib
import io
import sqlite3
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Self

import httpx
import pytest
from eth_account import Account
from fastapi import FastAPI

from amortia.core.audit import AuditLedger, verify_audit_ledger
from amortia.core.audit_sinks import (
    GCSAuditSink,
    LocalFileAuditSink,
    S3AuditSink,
    create_audit_sink,
)
from amortia.core.schemas import CumulativeVoucher
from amortia.core.storage import (
    ChannelConflictError,
    PostgresVoucherStore,
    RedisVoucherStore,
    _normalize_redis_url,
    create_voucher_store,
)
from amortia.core.vouchers import encode_payment_header, sign_cumulative_voucher
from amortia.proxy.app import EconProxyState, create_proxy_app
from amortia.proxy.cli import run_init

PROVIDER_PK = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
CLIENT_PK = "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"
PROVIDER_ADDR = Account.from_key(PROVIDER_PK).address
CLIENT_ADDR = Account.from_key(CLIENT_PK).address
CONTRACT_ADDR = "0x82120fFb9F3e073Cc34e7829E2a59295313D9417"
CHAIN_ID = 84532


def _make_stub_mcp_server() -> FastAPI:
    upstream = FastAPI()

    @upstream.post("/mcp")
    async def mcp_call(payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": payload.get("id", "1"),
            "result": {"content": [{"type": "text", "text": "ok"}], "meta": {"output_tokens": 10}},
        }

    return upstream


def _sign_voucher(
    *,
    channel_id: int = 1,
    cumulative_authorized: int = 10**16,
    max_call_cost: int = 10**15,
    nonce: int = 1,
) -> CumulativeVoucher:
    return sign_cumulative_voucher(
        CumulativeVoucher(
            client=CLIENT_ADDR,
            provider=PROVIDER_ADDR,
            channel_id=channel_id,
            cumulative_authorized=cumulative_authorized,
            max_call_cost=max_call_cost,
            nonce=nonce,
            expiry=int(time.time()) + 3600,
        ),
        private_key=CLIENT_PK,
        chain_id=CHAIN_ID,
        verifying_contract=CONTRACT_ADDR,
    )


# ---------------------------------------------------------------------------
# In-Process Redis/Valkey Fake implementing Amortia's exact Lua script semantics
# ---------------------------------------------------------------------------


class _FakeRedisClient:
    """Thread-safe in-process Redis/Valkey fake supporting hashes, sets, and Amortia's Lua scripts."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.hashes: dict[str, dict[str, str]] = {}
        self.sets: dict[str, set[str]] = {}
        self.zsets: dict[str, dict[str, float]] = {}

    def hgetall(self, key: str) -> dict[str, str]:
        with self._lock:
            return dict(self.hashes.get(key, {}))

    def hset(self, key: str, mapping: dict[str, str]) -> int:
        with self._lock:
            target = self.hashes.setdefault(key, {})
            target.update({str(k): str(v) for k, v in mapping.items()})
            return len(mapping)

    def sadd(self, key: str, member: str) -> int:
        with self._lock:
            s = self.sets.setdefault(key, set())
            before = len(s)
            s.add(str(member))
            return len(s) - before

    def smembers(self, key: str) -> set[str]:
        with self._lock:
            return set(self.sets.get(key, set()))

    def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> Any:
        keys = [str(x) for x in keys_and_args[:numkeys]]
        argv = [str(x) for x in keys_and_args[numkeys:]]
        with self._lock:
            if "ERR_STALE_NONCE" in script:
                return self._eval_commit_call(keys, argv)
            if "last_settled_wei" in script and numkeys == 1:
                return self._eval_mark_settled(keys, argv)
            if "'ZADD'" in script:
                return self._eval_amm_acquire(keys, argv)
            if "'ZREM'" in script:
                return self._eval_amm_release(keys, argv)
            if "'ZRANGE'" in script:
                return self._eval_amm_read(keys, argv)
            raise NotImplementedError(f"Unexpected Lua script: {script[:80]}")

    def _eval_commit_call(self, keys: list[str], argv: list[str]) -> list[str]:
        hkey, idxkey = keys[0], keys[1]
        new_nonce = int(argv[5])
        existing = self.hashes.get(hkey)
        prev_metered = 0
        prev_settled = 0
        existing_tok = ""
        if existing is not None:
            existing_nonce = int(existing["nonce"])
            if new_nonce <= existing_nonce:
                return ["ERR_STALE_NONCE", str(existing_nonce)]
            prev_metered = int(existing.get("cumulative_metered_wei", "0"))
            prev_settled = int(existing.get("last_settled_wei", "0"))
            existing_tok = existing.get("token_address", "")
        new_metered = prev_metered + int(argv[8])
        if new_metered > int(argv[3]):
            return ["ERR_INSUFFICIENT_AUTH", str(new_metered)]
        tok = argv[9] or existing_tok
        self.hashes[hkey] = {
            "client": argv[0],
            "channel_id": argv[1],
            "provider": argv[2],
            "cumulative_authorized": argv[3],
            "max_call_cost": argv[4],
            "nonce": argv[5],
            "expiry": argv[6],
            "signature": argv[7],
            "cumulative_metered_wei": str(new_metered),
            "last_settled_wei": str(prev_settled),
            "token_address": tok,
            "updated_at": argv[10],
        }
        self.sets.setdefault(idxkey, set()).add(hkey)
        return ["OK", str(new_metered), str(prev_settled), tok]

    def _eval_mark_settled(self, keys: list[str], argv: list[str]) -> str:
        hkey = keys[0]
        existing = self.hashes.get(hkey)
        if existing is None:
            return "0"
        prev = int(existing.get("last_settled_wei", "0"))
        nxt = max(prev, int(argv[0]))
        existing["last_settled_wei"] = str(nxt)
        existing["updated_at"] = argv[1]
        return str(nxt)

    def _reap_and_sum(self, zkey: str, now_ms: float) -> float:
        z = self.zsets.setdefault(zkey, {})
        expired = [m for m, exp in z.items() if exp <= now_ms]
        for m in expired:
            del z[m]
        return sum(float(m.split(":", 1)[1]) for m in z)

    def _eval_amm_acquire(self, keys: list[str], argv: list[str]) -> str:
        zkey = keys[0]
        now_ms, exp_ms, member = float(argv[0]), float(argv[1]), argv[2]
        self._reap_and_sum(zkey, now_ms)
        self.zsets[zkey][member] = exp_ms
        return str(self._reap_and_sum(zkey, now_ms))

    def _eval_amm_release(self, keys: list[str], argv: list[str]) -> str:
        zkey = keys[0]
        now_ms, member = float(argv[0]), argv[1]
        self.zsets.setdefault(zkey, {}).pop(member, None)
        return str(self._reap_and_sum(zkey, now_ms))

    def _eval_amm_read(self, keys: list[str], argv: list[str]) -> str:
        return str(self._reap_and_sum(keys[0], float(argv[0])))


# ---------------------------------------------------------------------------
# 1. Redis / Valkey Tests (Multi-Replica CAS + uint256 + Shared AMM Leases)
# ---------------------------------------------------------------------------


def test_valkey_url_normalization() -> None:
    assert _normalize_redis_url("valkey://valkey:6379/0") == "redis://valkey:6379/0"
    assert _normalize_redis_url("valkeys://secure.valkey:6380/1") == "rediss://secure.valkey:6380/1"
    assert _normalize_redis_url("redis://localhost:6379/0") == "redis://localhost:6379/0"


def test_redis_voucher_store_uint256_cas_and_conflict_rejection() -> None:
    fake = _FakeRedisClient()
    store = RedisVoucherStore("valkey://fake:6379/0", client=fake)
    assert store.backend_name == "redis"
    assert store.is_distributed is True
    assert store.supports_shared_amm is True

    # Far exceed 2^53 (Lua float precision limit) and 2^63 - 1 (int64 limit)
    huge_auth = 50_000 * 10**18
    cost_1 = 12_345 * 10**18 + 777
    cost_2 = 20_000 * 10**18 + 223

    v1 = _sign_voucher(channel_id=7, cumulative_authorized=huge_auth, max_call_cost=cost_1, nonce=1)
    r1 = store.commit_call(v1, cost_1)
    assert r1.cumulative_metered_wei == cost_1

    # Stale nonce replay must be rejected atomically
    with pytest.raises(ChannelConflictError) as stale_exc:
        store.commit_call(v1, cost_1)
    assert stale_exc.value.code == "stale_nonce"

    v2 = _sign_voucher(channel_id=7, cumulative_authorized=huge_auth, max_call_cost=cost_2, nonce=2)
    r2 = store.commit_call(v2, cost_2)
    assert r2.cumulative_metered_wei == cost_1 + cost_2

    # Insufficient cumulative authorization must be rejected without mutating stored state
    v3_over = _sign_voucher(
        channel_id=7,
        cumulative_authorized=huge_auth,
        max_call_cost=30_000 * 10**18,
        nonce=3,
    )
    with pytest.raises(ChannelConflictError) as auth_exc:
        store.commit_call(v3_over, 30_000 * 10**18)
    assert auth_exc.value.code == "insufficient_cumulative_authorization"

    loaded = store.get(CLIENT_ADDR, 7)
    assert loaded is not None
    assert loaded.cumulative_metered_wei == cost_1 + cost_2
    assert loaded.latest_voucher.nonce == 2

    # Monotonic settlement must never regress
    store.mark_settled(CLIENT_ADDR, 7, cost_1 + cost_2)
    store.mark_settled(CLIENT_ADDR, 7, cost_1)  # older lower value ignored
    reloaded = store.get(CLIENT_ADDR, 7)
    assert reloaded is not None
    assert reloaded.last_settled_wei == cost_1 + cost_2
    assert store.list_pending() == []


def test_redis_shared_amm_leases_and_crashed_pod_reaping() -> None:
    fake = _FakeRedisClient()
    store = RedisVoucherStore("redis://fake:6379/0", client=fake)

    lease_a, n_a = store.acquire_amm_slot("pool1", units=4.0, lease_ttl_s=30.0)
    assert n_a == pytest.approx(4.0)
    lease_b, n_b = store.acquire_amm_slot("pool1", units=6.0, lease_ttl_s=30.0)
    assert n_b == pytest.approx(10.0)
    assert store.get_amm_in_flight("pool1") == pytest.approx(10.0)

    # Normal release of Pod A
    after_a = store.release_amm_slot("pool1", lease_a)
    assert after_a == pytest.approx(6.0)

    # Simulate Pod B getting OOMKilled (never calls release) and its TTL expiring
    zkey = store._amm_key("pool1")
    fake.zsets[zkey][lease_b] = (time.time() - 1.0) * 1000.0
    assert store.get_amm_in_flight("pool1") == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_two_stateless_proxy_replicas_share_redis_channels_and_amm_curve() -> None:
    fake_redis = _FakeRedisClient()
    shared_store = RedisVoucherStore("redis://fake:6379/0", client=fake_redis)
    upstream = _make_stub_mcp_server()

    pod_a_state = EconProxyState(
        upstream_url="http://upstream.local",
        provider_private_key=PROVIDER_PK,
        settlement_contract=CONTRACT_ADDR,
        chain_id=CHAIN_ID,
        pricing_mode="amm",
        initial_unit_price_wei=1000,
        max_capacity=2.0,  # R_0 = max_capacity * 10 = 20.0
        voucher_store=shared_store,
    )
    pod_b_state = EconProxyState(
        upstream_url="http://upstream.local",
        provider_private_key=PROVIDER_PK,
        settlement_contract=CONTRACT_ADDR,
        chain_id=CHAIN_ID,
        pricing_mode="amm",
        initial_unit_price_wei=1000,
        max_capacity=2.0,  # R_0 = max_capacity * 10 = 20.0
        voucher_store=shared_store,
    )
    app_a = create_proxy_app(pod_a_state, upstream_transport=httpx.ASGITransport(app=upstream))
    app_b = create_proxy_app(pod_b_state, upstream_transport=httpx.ASGITransport(app=upstream))

    # 1. Verify shared AMM curve: holding 10 units on Pod A raises Pod B's quoted spot price by 4x!
    #    p(10) = 1000 * (20 / (20 - 10))^2 = 4000
    assert pod_b_state.base_unit_price_wei() == 1000
    with pod_a_state.amm_capacity_slot(10.0) as spot_a:
        assert spot_a == pytest.approx(4000.0)
        assert pod_b_state.base_unit_price_wei() == 4000
    assert pod_b_state.base_unit_price_wei() == 1000

    # 2. Verify stateless multi-replica channel calls without sticky routing:
    #    Call #1 hits Pod A; Call #2 hits Pod B; Stale replay of nonce=1 hits Pod B -> 402!
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app_a), base_url="http://pod-a") as ca,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app_b), base_url="http://pod-b") as cb,
    ):
        v1 = _sign_voucher(channel_id=101, cumulative_authorized=50_000, max_call_cost=5_000, nonce=1)
        payload = {"jsonrpc": "2.0", "id": "1", "method": "tools/call", "params": {"name": "ping"}}
        resp1 = await ca.post("/mcp", json=payload, headers={"X-PAYMENT": encode_payment_header(v1)})
        assert resp1.status_code == 200

        # Replay stale nonce=1 against Pod B -> rejected cleanly with 402
        replay = await cb.post("/mcp", json=payload, headers={"X-PAYMENT": encode_payment_header(v1)})
        assert replay.status_code == 402
        assert "stale voucher nonce" in replay.json()["reason"]

        # Valid nonce=2 against Pod B -> succeeds and accumulates on top of Pod A's metered total
        v2 = _sign_voucher(channel_id=101, cumulative_authorized=50_000, max_call_cost=5_000, nonce=2)
        resp2 = await cb.post("/mcp", json=payload, headers={"X-PAYMENT": encode_payment_header(v2)})
        assert resp2.status_code == 200

        status_b = (await cb.get("/econ/status")).json()
        assert status_b["storage_backend"] == "redis"
        assert status_b["distributed_storage"] is True
        assert status_b["shared_amm_coordination"] is True

        rec = shared_store.get(CLIENT_ADDR, 101)
        assert rec is not None
        assert rec.latest_voucher.nonce == 2
        assert rec.cumulative_metered_wei == 2_000  # 2 calls * 1000 wei


# ---------------------------------------------------------------------------
# 2. Pooled Multi-Writer PostgreSQL Tests (SELECT ... FOR UPDATE + UniqueViolation Retry)
# ---------------------------------------------------------------------------


class _UniqueViolationError(RuntimeError):
    sqlstate = "23505"


class _FakePooledPgCursor:
    def __init__(self, pool: _FakePgPool, sqlite_conn: sqlite3.Connection) -> None:
        self._pool = pool
        self._cur = sqlite_conn.cursor()

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> None:
        self._pool.executed_sql.append(sql)
        if "FOR UPDATE" in sql:
            self._pool.for_update_count += 1
        # Simulate first-call concurrent insert race once if armed
        if self._pool.inject_unique_violation_once and sql.lstrip().upper().startswith("INSERT INTO"):
            self._pool.inject_unique_violation_once = False
            if self._pool.on_race_insert is not None:
                self._pool.on_race_insert()
            raise _UniqueViolationError("duplicate key value violates unique constraint")
        translated = (
            sql.replace("FOR UPDATE", "")
            .replace("%s", "?")
            .replace("EXCLUDED.", "excluded.")
        )
        if params is not None:
            self._cur.execute(translated, params)
        else:
            self._cur.execute(translated)

    def fetchone(self) -> Any:
        return self._cur.fetchone()

    def fetchall(self) -> list[Any]:
        return self._cur.fetchall()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self._cur.close()


class _FakePooledPgConn:
    def __init__(self, pool: _FakePgPool, sqlite_conn: sqlite3.Connection) -> None:
        self._pool = pool
        self._sqlite = sqlite_conn

    def cursor(self) -> _FakePooledPgCursor:
        return _FakePooledPgCursor(self._pool, self._sqlite)

    def commit(self) -> None:
        self._sqlite.commit()

    def rollback(self) -> None:
        self._pool.rollback_count += 1
        self._sqlite.rollback()


class _FakePgPool:
    """In-process fake mimicking psycopg_pool.ConnectionPool + row-locking transactions."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sqlite = sqlite3.connect(":memory:", check_same_thread=False)
        self.executed_sql: list[str] = []
        self.for_update_count = 0
        self.rollback_count = 0
        self.inject_unique_violation_once = False
        self.on_race_insert: Any = None
        self.closed = False

    @contextlib.contextmanager
    def connection(self) -> Iterator[_FakePooledPgConn]:
        with self._lock:
            yield _FakePooledPgConn(self, self._sqlite)

    def close(self) -> None:
        self.closed = True
        self._sqlite.close()


def test_postgres_pooled_for_update_cas_and_unique_race_retry() -> None:
    pool = _FakePgPool()
    store = PostgresVoucherStore("postgresql://fake/amortia", pool=pool)
    assert store.pooled is True
    assert store.is_distributed is True

    v1 = _sign_voucher(channel_id=55, cumulative_authorized=50_000, max_call_cost=5_000, nonce=1)
    v2 = _sign_voucher(channel_id=55, cumulative_authorized=50_000, max_call_cost=5_000, nonce=2)

    # Simulate another replica winning the first INSERT race for nonce=1 while this replica commits nonce=2
    def _other_pod_inserts_v1() -> None:
        store.upsert(
            ChannelLedgerRecord(
                latest_voucher=v1,
                cumulative_metered_wei=1_000,
                last_settled_wei=0,
            )
        )

    from amortia.core.storage import ChannelLedgerRecord

    pool.inject_unique_violation_once = True
    pool.on_race_insert = _other_pod_inserts_v1

    rec = store.commit_call(v2, 1_500)
    assert pool.for_update_count >= 2
    assert pool.rollback_count >= 1
    assert rec.latest_voucher.nonce == 2
    assert rec.cumulative_metered_wei == 2_500

    # Stale nonce must raise ChannelConflictError and roll back cleanly
    with pytest.raises(ChannelConflictError) as stale:
        store.commit_call(v1, 1_000)
    assert stale.value.code == "stale_nonce"

    # Over-authorization must raise ChannelConflictError without mutating row
    v3 = _sign_voucher(channel_id=55, cumulative_authorized=3_000, max_call_cost=1_000, nonce=3)
    with pytest.raises(ChannelConflictError) as over:
        store.commit_call(v3, 1_000)
    assert over.value.code == "insufficient_cumulative_authorization"

    loaded = store.get(CLIENT_ADDR, 55)
    assert loaded is not None and loaded.cumulative_metered_wei == 2_500
    store.close()


# ---------------------------------------------------------------------------
# 3. Parquet + S3 Object Lock (WORM) + GCS Bucket Lock (WORM) Audit Sinks
# ---------------------------------------------------------------------------


class _FakeS3Client:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], dict[str, Any]] = {}

    def put_object(self, **kwargs: Any) -> dict[str, Any]:
        key = (kwargs["Bucket"], kwargs["Key"])
        self.objects[key] = dict(kwargs)
        return {"ETag": "fake-etag"}

    def list_objects_v2(self, Bucket: str, Prefix: str = "", **_: Any) -> dict[str, Any]:
        contents = [
            {"Key": k}
            for (b, k) in sorted(self.objects.keys())
            if b == Bucket and k.startswith(Prefix)
        ]
        return {"Contents": contents, "IsTruncated": False}

    def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:
        obj = self.objects[(Bucket, Key)]
        return {"Body": io.BytesIO(obj["Body"])}


class _FakeGCSRetention:
    def __init__(self) -> None:
        self.mode: str | None = None
        self.retain_until_time: dt.datetime | None = None


class _FakeGCSBlob:
    def __init__(self, bucket_name: str, name: str, store: dict[tuple[str, str], _FakeGCSBlob]) -> None:
        self.bucket_name = bucket_name
        self.name = name
        self._store = store
        self.metadata: dict[str, str] = {}
        self.content_type: str | None = None
        self.retention = _FakeGCSRetention()
        self._data: bytes = b""

    def upload_from_string(self, data: bytes | str, content_type: str | None = None) -> None:
        self._data = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        self.content_type = content_type
        self._store[(self.bucket_name, self.name)] = self

    def download_as_bytes(self) -> bytes:
        return self._data


class _FakeGCSBucket:
    def __init__(self, name: str, store: dict[tuple[str, str], _FakeGCSBlob]) -> None:
        self.name = name
        self._store = store

    def blob(self, obj_name: str) -> _FakeGCSBlob:
        existing = self._store.get((self.name, obj_name))
        return existing if existing is not None else _FakeGCSBlob(self.name, obj_name, self._store)


class _FakeGCSClient:
    def __init__(self) -> None:
        self.blobs: dict[tuple[str, str], _FakeGCSBlob] = {}

    def bucket(self, name: str) -> _FakeGCSBucket:
        return _FakeGCSBucket(name, self.blobs)

    def list_blobs(self, bucket_name: str, prefix: str = "") -> list[_FakeGCSBlob]:
        return [
            blob
            for (b, name), blob in sorted(self.blobs.items())
            if b == bucket_name and name.startswith(prefix)
        ]


@pytest.mark.asyncio
async def test_proxy_parquet_audit_sink_and_offline_verification(tmp_path: Path) -> None:
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    parquet_path = tmp_path / "proxy_audit.parquet"
    upstream = _make_stub_mcp_server()
    state = EconProxyState(
        upstream_url="http://upstream.local",
        provider_private_key=PROVIDER_PK,
        settlement_contract=CONTRACT_ADDR,
        chain_id=CHAIN_ID,
        pricing_mode="fixed",
        initial_unit_price_wei=1_000,
        audit_sink_url=str(parquet_path),
    )
    app = create_proxy_app(state, upstream_transport=httpx.ASGITransport(app=upstream))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as c:
        for i in range(1, 4):
            v = _sign_voucher(channel_id=11, cumulative_authorized=50_000, max_call_cost=5_000, nonce=i)
            resp = await c.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": str(i), "method": "tools/call", "params": {"name": "digest"}},
                headers={"X-PAYMENT": encode_payment_header(v)},
            )
            assert resp.status_code == 200
        status = (await c.get("/econ/status")).json()
        assert status["audit_sink"] == str(parquet_path)

    assert state.audit_ledger is not None
    state.audit_ledger.flush()
    assert parquet_path.exists()

    # 1. Inspect columnar FinOps schema directly via PyArrow
    table = pq.read_table(parquet_path)
    assert table.num_rows == 3
    assert set(table.column_names) >= {
        "client",
        "provider",
        "channel_id",
        "nonce",
        "actual_cost_wei",
        "actual_cost_float",
        "voucher_json",
        "receipt_json",
    }
    assert sum(table.column("actual_cost_float").to_pylist()) == pytest.approx(3000.0)

    # 2. Verify full cryptographic chain offline from Parquet
    report = verify_audit_ledger(parquet_path)
    assert report.valid is True
    assert report.total_records == 3
    assert report.verified_vouchers == 3
    assert report.verified_receipts == 3
    assert report.verified_identities == 3
    assert report.total_metered_wei == 3_000

    # 3. Tamper detection on Parquet: rewrite one row's output_hash -> verifier must catch it!
    tampered_path = tmp_path / "tampered.parquet"
    rows = table.to_pylist()
    rows[1]["output_hash"] = "0x" + "f" * 64
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), tampered_path)
    bad_report = verify_audit_ledger(tampered_path)
    assert bad_report.valid is False
    assert any("record_hash tampered" in e for e in bad_report.errors)


@pytest.mark.asyncio
async def test_s3_worm_and_gcs_worm_parquet_audit_sinks_verify_across_segments() -> None:
    pytest.importorskip("pyarrow.parquet")
    fake_s3 = _FakeS3Client()
    fake_gcs = _FakeGCSClient()

    s3_ledger = AuditLedger(
        "s3://compliance-vault/eu-ai-act/?format=parquet&worm=compliance&retention_days=2555&batch_size=2",
        s3_client=fake_s3,
    )
    gcs_ledger = AuditLedger(
        "gs://finma-audit-bucket/amortia/?format=parquet&worm=locked&retention_days=2555&batch_size=2",
        gcs_client=fake_gcs,
    )

    upstream = _make_stub_mcp_server()
    state = EconProxyState(
        upstream_url="http://upstream.local",
        provider_private_key=PROVIDER_PK,
        settlement_contract=CONTRACT_ADDR,
        chain_id=CHAIN_ID,
        pricing_mode="fixed",
        initial_unit_price_wei=1_000,
        audit_ledger=s3_ledger,
    )
    app = create_proxy_app(state, upstream_transport=httpx.ASGITransport(app=upstream))

    # Execute 4 calls -> triggers 2 automatic S3 Parquet WORM segments (batch_size=2)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as c:
        for i in range(1, 5):
            v = _sign_voucher(channel_id=77, cumulative_authorized=50_000, max_call_cost=5_000, nonce=i)
            req_body = {"jsonrpc": "2.0", "id": str(i), "method": "tools/call", "params": {"name": "audit"}}
            resp = await c.post("/mcp", json=req_body, headers={"X-PAYMENT": encode_payment_header(v)})
            assert resp.status_code == 200
            # Mirror exact same calls into GCS WORM ledger
            from amortia.core.vouchers import decode_receipt_header

            receipt = decode_receipt_header(resp.headers["X-PAYMENT-RESPONSE"])
            gcs_ledger.append(
                protocol="mcp",
                endpoint="http://upstream.local/mcp",
                agent_did=state.agent_did,
                chain_id=CHAIN_ID,
                settlement_contract=CONTRACT_ADDR,
                request_payload=req_body,
                response_payload=resp.json(),
                voucher=v,
                receipt=receipt,
            )

    s3_ledger.flush()
    gcs_ledger.flush()

    # Verify S3 Object Lock (WORM) headers, SHA-256 checksum, and 2 flushed Parquet segments
    assert len(fake_s3.objects) == 2
    for (_bucket, key), put_call in fake_s3.objects.items():
        assert key.startswith("eu-ai-act/segment-") and key.endswith(".parquet")
        assert put_call["ObjectLockMode"] == "COMPLIANCE"
        retain_until = put_call["ObjectLockRetainUntilDate"]
        assert (retain_until - dt.datetime.now(dt.UTC)).days >= 2554
        expected_b64 = base64.b64encode(hashlib.sha256(put_call["Body"]).digest()).decode("ascii")
        assert put_call["ChecksumSHA256"] == expected_b64
        assert put_call["ContentType"] == "application/vnd.apache.parquet"

    s3_report = verify_audit_ledger("s3://compliance-vault/eu-ai-act/", s3_client=fake_s3)
    assert s3_report.valid is True
    assert s3_report.total_records == 4
    assert s3_report.verified_vouchers == 4
    assert s3_report.verified_receipts == 4
    assert s3_report.total_metered_wei == 4_000

    # Verify GCS Object Retention Lock (WORM) and cross-segment hash chain
    assert len(fake_gcs.blobs) == 2
    for (_bucket, name), blob in fake_gcs.blobs.items():
        assert name.startswith("amortia/segment-") and name.endswith(".parquet")
        assert blob.retention.mode == "Locked"
        assert blob.retention.retain_until_time is not None
        assert (blob.retention.retain_until_time - dt.datetime.now(dt.UTC)).days >= 2554

    gcs_report = verify_audit_ledger("gs://finma-audit-bucket/amortia/", gcs_client=fake_gcs)
    assert gcs_report.valid is True
    assert gcs_report.total_records == 4
    assert gcs_report.verified_vouchers == 4
    assert gcs_report.verified_receipts == 4
    assert gcs_report.total_metered_wei == 4_000


def test_audit_sink_factory_validation_and_cli_init_redis_valkey(tmp_path: Path) -> None:
    fake_s3 = _FakeS3Client()
    fake_gcs = _FakeGCSClient()

    s3_sink = create_audit_sink(
        "s3://bkt/pref?format=jsonl&worm=governance&retention_days=90&endpoint_url=https://r2.example",
        s3_client=fake_s3,
    )
    assert isinstance(s3_sink, S3AuditSink)
    assert s3_sink.fmt == "jsonl"
    assert s3_sink.object_lock_mode == "GOVERNANCE"
    assert s3_sink.endpoint_url == "https://r2.example"

    gcs_sink = create_audit_sink(
        "gs://bkt/pref?format=parquet&worm=unlocked&retention_days=30",
        gcs_client=fake_gcs,
    )
    assert isinstance(gcs_sink, GCSAuditSink)
    assert gcs_sink.retention_mode == "Unlocked"

    local_dir_sink = create_audit_sink(f"file://{tmp_path / 'segments'}/?format=parquet&batch_size=10")
    assert isinstance(local_dir_sink, LocalFileAuditSink)
    assert local_dir_sink.rolling_dir is True
    assert local_dir_sink.fmt == "parquet"

    with pytest.raises(ValueError, match="retention_days must be > 0"):
        create_audit_sink("s3://bkt/pref?worm=compliance", s3_client=fake_s3)

    # Verify amortia-proxy init scaffolds Redis, Valkey, and AMORTIA_AUDIT_SINK cleanly
    redis_dir = tmp_path / "redis-bundle"
    run_init(
        [
            "--target",
            "http://localhost:8000",
            "--storage",
            "redis",
            "--pricing",
            "amm",
            "--audit-sink",
            "s3://my-vault/audit?format=parquet&worm=compliance&retention_days=2555",
            "--out-dir",
            str(redis_dir),
        ]
    )
    env_txt = (redis_dir / ".env.amortia").read_text(encoding="utf-8")
    compose_txt = (redis_dir / "docker-compose.amortia.yml").read_text(encoding="utf-8")
    assert "AMORTIA_STORAGE_URL=redis://redis:6379/0" in env_txt
    assert "AMORTIA_AUDIT_SINK=s3://my-vault/audit?format=parquet&worm=compliance&retention_days=2555" in env_txt
    assert "image: redis:7-alpine" in compose_txt

    valkey_dir = tmp_path / "valkey-bundle"
    run_init(["--storage", "valkey", "--out-dir", str(valkey_dir)])
    assert "AMORTIA_STORAGE_URL=valkey://valkey:6379/0" in (valkey_dir / ".env.amortia").read_text()
    assert "image: valkey/valkey:8-alpine" in (valkey_dir / "docker-compose.amortia.yml").read_text()

    # Verify create_voucher_store recognizes redis:// and valkey:// (and surfaces clear extra hint if missing)
    with pytest.raises(RuntimeError, match="amortia\\[redis\\]"):
        create_voucher_store("valkey://localhost:6379/0")

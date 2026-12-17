"""Persistent voucher and channel ledger storage for amortia.proxy.

Supported backends via :func:`create_voucher_store`:
- ``memory://`` (default ephemeral in-process store)
- ``sqlite:///path/to/vouchers.db`` (crash-safe SQLite WAL, single-node durable)
- ``postgresql://...`` / ``postgres://...`` (multi-writer ``SELECT ... FOR UPDATE`` + connection pool)
- ``redis://...`` / ``rediss://...`` / ``valkey://...`` / ``valkeys://...``
  (stateless K8s HPA multi-replica store with atomic uint256 Lua CAS + TTL-leased shared AMM slots)

Large ``uint256`` wei / token base-unit integers are serialized as decimal TEXT strings across all
SQL and Redis/Valkey backends to avoid signed 64-bit integer overflow (> 2^63 - 1) and Lua 53-bit
IEEE-754 float precision loss (> 9.007e15).
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import threading
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from web3 import Web3

from amortia.core.schemas import CumulativeVoucher


class ChannelConflictError(RuntimeError):
    """Raised when an atomic multi-replica channel commit violates monotonicity or solvency.

    ``code`` is one of:
    - ``"stale_nonce"``: another replica already committed ``>= voucher.nonce`` for this channel
    - ``"insufficient_cumulative_authorization"``: concurrent calls exhausted ``cumulative_authorized``
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class ChannelLedgerRecord:
    """Persistent state for one (client, channel_id) payment channel."""

    latest_voucher: CumulativeVoucher
    cumulative_metered_wei: int = 0
    last_settled_wei: int = 0
    token_address: str = ""
    updated_at: int = 0

    @property
    def key(self) -> tuple[str, int]:
        return (Web3.to_checksum_address(self.latest_voucher.client), self.latest_voucher.channel_id)

    @property
    def unsettled_wei(self) -> int:
        return max(0, self.cumulative_metered_wei - self.last_settled_wei)


class VoucherStore(ABC):
    """Abstract persistence backend for amortia.proxy channel vouchers."""

    backend_name: str = "abstract"
    is_distributed: bool = False
    supports_shared_amm: bool = False

    @abstractmethod
    def get(self, client: str, channel_id: int) -> ChannelLedgerRecord | None:
        """Fetch a single channel record by (client, channel_id)."""

    @abstractmethod
    def upsert(self, record: ChannelLedgerRecord) -> None:
        """Atomically insert or update a channel voucher record."""

    @abstractmethod
    def mark_settled(self, client: str, channel_id: int, settled_wei: int) -> None:
        """Advance last_settled_wei for a channel after confirmed on-chain settlement."""

    @abstractmethod
    def list_all(self) -> list[ChannelLedgerRecord]:
        """Return all stored channel records."""

    def commit_call(
        self,
        voucher: CumulativeVoucher,
        actual_cost_wei: int,
        *,
        token_address: str = "",
        updated_at: int | None = None,
    ) -> ChannelLedgerRecord:
        """Atomically validate monotonic nonce + cumulative solvency and commit a metered call.

        Distributed backends override this with server-side row locking (PostgreSQL
        ``SELECT ... FOR UPDATE``) or atomic Lua scripts (Redis/Valkey) so multiple stateless
        proxy replicas can safely share the same ``(client, channel_id)`` stream without sticky
        routing.
        """
        if actual_cost_wei < 0:
            raise ValueError("actual_cost_wei must be non-negative")
        cs_client = Web3.to_checksum_address(voucher.client)
        existing = self.get(cs_client, voucher.channel_id)
        prev_metered = existing.cumulative_metered_wei if existing is not None else 0
        prev_settled = existing.last_settled_wei if existing is not None else 0
        if existing is not None and voucher.nonce <= existing.latest_voucher.nonce:
            raise ChannelConflictError(
                "stale_nonce",
                f"stale voucher nonce {voucher.nonce} <= committed {existing.latest_voucher.nonce}",
            )
        new_metered = prev_metered + int(actual_cost_wei)
        if new_metered > int(voucher.cumulative_authorized):
            raise ChannelConflictError(
                "insufficient_cumulative_authorization",
                f"cumulative metered {new_metered} exceeds authorized {voucher.cumulative_authorized}",
            )
        rec = ChannelLedgerRecord(
            latest_voucher=voucher,
            cumulative_metered_wei=new_metered,
            last_settled_wei=prev_settled,
            token_address=token_address or (existing.token_address if existing else ""),
            updated_at=updated_at or int(time.time()),
        )
        self.upsert(rec)
        return rec

    # Non-blocking async wrappers: local memory/sqlite stay inline for zero-overhead speed;
    # distributed network backends offload blocking I/O to the threadpool so FastAPI's event
    # loop never stalls during remote RDS / Cloud SQL / Redis RTTs.
    async def async_get(self, client: str, channel_id: int) -> ChannelLedgerRecord | None:
        if self.is_distributed:
            return await asyncio.to_thread(self.get, client, channel_id)
        return self.get(client, channel_id)

    async def async_commit_call(
        self,
        voucher: CumulativeVoucher,
        actual_cost_wei: int,
        *,
        token_address: str = "",
        updated_at: int | None = None,
    ) -> ChannelLedgerRecord:
        if self.is_distributed:
            return await asyncio.to_thread(
                self.commit_call,
                voucher,
                actual_cost_wei,
                token_address=token_address,
                updated_at=updated_at,
            )
        return self.commit_call(
            voucher,
            actual_cost_wei,
            token_address=token_address,
            updated_at=updated_at,
        )

    async def async_mark_settled(self, client: str, channel_id: int, settled_wei: int) -> None:
        if self.is_distributed:
            await asyncio.to_thread(self.mark_settled, client, channel_id, settled_wei)
            return
        self.mark_settled(client, channel_id, settled_wei)

    # Optional distributed VirtualAMMPool slot-lease protocol (implemented by RedisVoucherStore)
    def acquire_amm_slot(
        self,
        pool_key: str,
        units: float = 1.0,
        *,
        lease_ttl_s: float = 60.0,
    ) -> tuple[str, float]:
        """Acquire a TTL-leased in-flight capacity slot and return ``(lease_id, cluster_in_flight)``."""
        raise NotImplementedError(f"{self.backend_name} does not support shared AMM coordination")

    def release_amm_slot(self, pool_key: str, lease_id: str) -> float:
        """Release a previously acquired AMM slot lease and return updated ``cluster_in_flight``."""
        raise NotImplementedError(f"{self.backend_name} does not support shared AMM coordination")

    def get_amm_in_flight(self, pool_key: str) -> float:
        """Return live cluster-wide in-flight units (auto-reaping expired leases)."""
        raise NotImplementedError(f"{self.backend_name} does not support shared AMM coordination")

    def list_pending(self) -> list[ChannelLedgerRecord]:
        """Return all channels with unsettled cumulative balance."""
        return [r for r in self.list_all() if r.cumulative_metered_wei > r.last_settled_wei]

    def close(self) -> None:
        """Release underlying connections if any."""


class InMemoryVoucherStore(VoucherStore):
    """Fast in-process dictionary backend (default for ephemeral tests)."""

    backend_name = "memory"

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._records: dict[tuple[str, int], ChannelLedgerRecord] = {}

    def get(self, client: str, channel_id: int) -> ChannelLedgerRecord | None:
        key = (Web3.to_checksum_address(client), int(channel_id))
        with self._lock:
            return self._records.get(key)

    def upsert(self, record: ChannelLedgerRecord) -> None:
        key = record.key
        with self._lock:
            self._records[key] = ChannelLedgerRecord(
                latest_voucher=record.latest_voucher,
                cumulative_metered_wei=int(record.cumulative_metered_wei),
                last_settled_wei=int(record.last_settled_wei),
                token_address=record.token_address,
                updated_at=record.updated_at or int(time.time()),
            )

    def commit_call(
        self,
        voucher: CumulativeVoucher,
        actual_cost_wei: int,
        *,
        token_address: str = "",
        updated_at: int | None = None,
    ) -> ChannelLedgerRecord:
        with self._lock:
            return super().commit_call(
                voucher,
                actual_cost_wei,
                token_address=token_address,
                updated_at=updated_at,
            )

    def mark_settled(self, client: str, channel_id: int, settled_wei: int) -> None:
        key = (Web3.to_checksum_address(client), int(channel_id))
        with self._lock:
            rec = self._records.get(key)
            if rec is not None:
                rec.last_settled_wei = max(rec.last_settled_wei, int(settled_wei))
                rec.updated_at = int(time.time())

    def list_all(self) -> list[ChannelLedgerRecord]:
        with self._lock:
            return list(self._records.values())


_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS econ_channels (
    client                  TEXT NOT NULL,
    channel_id              TEXT NOT NULL,
    provider                TEXT NOT NULL,
    cumulative_authorized   TEXT NOT NULL,
    max_call_cost           TEXT NOT NULL,
    nonce                   INTEGER NOT NULL,
    expiry                  INTEGER NOT NULL,
    signature               TEXT NOT NULL,
    cumulative_metered_wei  TEXT NOT NULL,
    last_settled_wei        TEXT NOT NULL,
    token_address           TEXT NOT NULL DEFAULT '',
    updated_at              INTEGER NOT NULL,
    PRIMARY KEY (client, channel_id)
);
"""

_SELECT_COLS = """
    client, channel_id, provider, cumulative_authorized, max_call_cost,
    nonce, expiry, signature, cumulative_metered_wei, last_settled_wei,
    token_address, updated_at
"""

_SQL_SELECT_BY_KEY_SQLITE = (
    "SELECT " + _SELECT_COLS + " FROM econ_channels WHERE client = ? AND channel_id = ?"
)
_SQL_SELECT_ALL = "SELECT " + _SELECT_COLS + " FROM econ_channels ORDER BY updated_at ASC"
_SQL_SELECT_BY_KEY_PG = (
    "SELECT " + _SELECT_COLS + " FROM econ_channels WHERE client = %s AND channel_id = %s"
)
_SQL_SELECT_BY_KEY_PG_FOR_UPDATE = (
    "SELECT "
    + _SELECT_COLS
    + " FROM econ_channels WHERE client = %s AND channel_id = %s FOR UPDATE"
)


def _row_to_record(row: tuple[Any, ...]) -> ChannelLedgerRecord:
    (
        client,
        channel_id,
        provider,
        cumulative_authorized,
        max_call_cost,
        nonce,
        expiry,
        signature,
        cumulative_metered_wei,
        last_settled_wei,
        token_address,
        updated_at,
    ) = row
    voucher = CumulativeVoucher(
        client=Web3.to_checksum_address(client),
        provider=Web3.to_checksum_address(provider),
        channel_id=int(channel_id),
        cumulative_authorized=int(cumulative_authorized),
        max_call_cost=int(max_call_cost),
        nonce=int(nonce),
        expiry=int(expiry),
        signature=str(signature),
    )
    return ChannelLedgerRecord(
        latest_voucher=voucher,
        cumulative_metered_wei=int(cumulative_metered_wei),
        last_settled_wei=int(last_settled_wei),
        token_address=str(token_address or ""),
        updated_at=int(updated_at),
    )


class SQLiteVoucherStore(VoucherStore):
    """Crash-safe SQLite WAL backend surviving sidecar container restarts."""

    backend_name = "sqlite"

    def __init__(self, db_path: str | Path) -> None:
        self._lock = threading.RLock()
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        with self._lock:
            if self.db_path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL;")
                self._conn.execute("PRAGMA synchronous=NORMAL;")
                self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute(_SQLITE_SCHEMA)
            self._conn.commit()

    def get(self, client: str, channel_id: int) -> ChannelLedgerRecord | None:
        cs_client = Web3.to_checksum_address(client)
        with self._lock:
            cur = self._conn.execute(
                _SQL_SELECT_BY_KEY_SQLITE,
                (cs_client, str(int(channel_id))),
            )
            row = cur.fetchone()
        return _row_to_record(row) if row is not None else None

    def upsert(self, record: ChannelLedgerRecord) -> None:
        v = record.latest_voucher
        ts = record.updated_at or int(time.time())
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO econ_channels (
                    client, channel_id, provider, cumulative_authorized, max_call_cost,
                    nonce, expiry, signature, cumulative_metered_wei, last_settled_wei,
                    token_address, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(client, channel_id) DO UPDATE SET
                    provider = excluded.provider,
                    cumulative_authorized = excluded.cumulative_authorized,
                    max_call_cost = excluded.max_call_cost,
                    nonce = excluded.nonce,
                    expiry = excluded.expiry,
                    signature = excluded.signature,
                    cumulative_metered_wei = excluded.cumulative_metered_wei,
                    last_settled_wei = excluded.last_settled_wei,
                    token_address = excluded.token_address,
                    updated_at = excluded.updated_at
                """,
                (
                    Web3.to_checksum_address(v.client),
                    str(int(v.channel_id)),
                    Web3.to_checksum_address(v.provider),
                    str(int(v.cumulative_authorized)),
                    str(int(v.max_call_cost)),
                    int(v.nonce),
                    int(v.expiry),
                    v.signature,
                    str(int(record.cumulative_metered_wei)),
                    str(int(record.last_settled_wei)),
                    record.token_address,
                    ts,
                ),
            )
            self._conn.commit()

    def commit_call(
        self,
        voucher: CumulativeVoucher,
        actual_cost_wei: int,
        *,
        token_address: str = "",
        updated_at: int | None = None,
    ) -> ChannelLedgerRecord:
        if actual_cost_wei < 0:
            raise ValueError("actual_cost_wei must be non-negative")
        cs_client = Web3.to_checksum_address(voucher.client)
        ts = updated_at or int(time.time())
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    _SQL_SELECT_BY_KEY_SQLITE,
                    (cs_client, str(int(voucher.channel_id))),
                )
                row = cur.fetchone()
                existing = _row_to_record(row) if row is not None else None
                prev_metered = existing.cumulative_metered_wei if existing is not None else 0
                prev_settled = existing.last_settled_wei if existing is not None else 0
                if existing is not None and voucher.nonce <= existing.latest_voucher.nonce:
                    raise ChannelConflictError(
                        "stale_nonce",
                        f"stale voucher nonce {voucher.nonce} <= committed {existing.latest_voucher.nonce}",
                    )
                new_metered = prev_metered + int(actual_cost_wei)
                if new_metered > int(voucher.cumulative_authorized):
                    raise ChannelConflictError(
                        "insufficient_cumulative_authorization",
                        f"cumulative metered {new_metered} exceeds authorized {voucher.cumulative_authorized}",
                    )
                tok = token_address or (existing.token_address if existing else "")
                self._conn.execute(
                    """
                    INSERT INTO econ_channels (
                        client, channel_id, provider, cumulative_authorized, max_call_cost,
                        nonce, expiry, signature, cumulative_metered_wei, last_settled_wei,
                        token_address, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(client, channel_id) DO UPDATE SET
                        provider = excluded.provider,
                        cumulative_authorized = excluded.cumulative_authorized,
                        max_call_cost = excluded.max_call_cost,
                        nonce = excluded.nonce,
                        expiry = excluded.expiry,
                        signature = excluded.signature,
                        cumulative_metered_wei = excluded.cumulative_metered_wei,
                        last_settled_wei = excluded.last_settled_wei,
                        token_address = excluded.token_address,
                        updated_at = excluded.updated_at
                    """,
                    (
                        cs_client,
                        str(int(voucher.channel_id)),
                        Web3.to_checksum_address(voucher.provider),
                        str(int(voucher.cumulative_authorized)),
                        str(int(voucher.max_call_cost)),
                        int(voucher.nonce),
                        int(voucher.expiry),
                        voucher.signature,
                        str(new_metered),
                        str(prev_settled),
                        tok,
                        ts,
                    ),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return ChannelLedgerRecord(
            latest_voucher=voucher,
            cumulative_metered_wei=new_metered,
            last_settled_wei=prev_settled,
            token_address=tok,
            updated_at=ts,
        )

    def mark_settled(self, client: str, channel_id: int, settled_wei: int) -> None:
        cs_client = Web3.to_checksum_address(client)
        ts = int(time.time())
        with self._lock:
            existing = self.get(cs_client, channel_id)
            next_settled = max(existing.last_settled_wei if existing else 0, int(settled_wei))
            self._conn.execute(
                """
                UPDATE econ_channels
                SET last_settled_wei = ?, updated_at = ?
                WHERE client = ? AND channel_id = ?
                """,
                (str(next_settled), ts, cs_client, str(int(channel_id))),
            )
            self._conn.commit()

    def list_all(self) -> list[ChannelLedgerRecord]:
        with self._lock:
            cur = self._conn.execute(_SQL_SELECT_ALL)
            rows = cur.fetchall()
        return [_row_to_record(row) for row in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _is_unique_violation(exc: Exception) -> bool:
    """Detect PostgreSQL UniqueViolation (SQLSTATE 23505) across psycopg / psycopg2 / fakes."""
    sqlstate = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
    if sqlstate == "23505":
        return True
    name = type(exc).__name__.lower()
    msg = str(exc).lower()
    return "unique" in name or "unique constraint" in msg or "duplicate key" in msg


class PostgresVoucherStore(VoucherStore):
    """Multi-writer PostgreSQL backend with ``SELECT ... FOR UPDATE`` CAS and connection pooling.

    Supports ``psycopg_pool.ConnectionPool`` (recommended for K8s HPA multi-replica deployments),
    ``psycopg`` (v3), ``psycopg2``, or an injected DB-API connection/pool for tests.
    """

    backend_name = "postgres"
    is_distributed = True

    def __init__(
        self,
        dsn: str,
        connection: Any | None = None,
        *,
        pool: Any | None = None,
        use_pool: bool = True,
        min_size: int = 2,
        max_size: int = 16,
        pool_timeout: float = 10.0,
    ) -> None:
        self._lock = threading.RLock()
        self.dsn = dsn
        self._pool: Any | None = None
        self._conn: Any | None = None
        self._owns_pool = False

        if pool is not None:
            self._pool = pool
        elif connection is not None:
            self._conn = connection
        else:
            if use_pool:
                self._pool = self._try_create_pool(
                    dsn,
                    min_size=min_size,
                    max_size=max_size,
                    timeout=pool_timeout,
                )
                if self._pool is not None:
                    self._owns_pool = True
            if self._pool is None:
                self._conn = self._connect(dsn)

        with self._acquire_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(_SQLITE_SCHEMA)
            conn.commit()

    @property
    def pooled(self) -> bool:
        """True when backed by a connection pool rather than a single DB-API connection."""
        return self._pool is not None

    @staticmethod
    def _try_create_pool(
        dsn: str,
        *,
        min_size: int,
        max_size: int,
        timeout: float,
    ) -> Any | None:
        try:
            from psycopg_pool import ConnectionPool  # type: ignore[import-not-found]

            return ConnectionPool(
                conninfo=dsn,
                min_size=max(1, int(min_size)),
                max_size=max(2, int(max_size)),
                timeout=float(timeout),
                open=True,
            )
        except ImportError:
            return None

    @staticmethod
    def _connect(dsn: str) -> Any:
        try:
            import psycopg  # type: ignore[import-not-found]

            return psycopg.connect(dsn)
        except ImportError:
            pass
        try:
            import psycopg2  # type: ignore[import-not-found]

            return psycopg2.connect(dsn)
        except ImportError as exc:
            raise RuntimeError(
                "PostgreSQL voucher storage requires 'psycopg[binary]' (optionally 'psycopg-pool') "
                "or 'psycopg2-binary'. Install with: pip install 'amortia[postgres]'"
            ) from exc

    @contextlib.contextmanager
    def _acquire_conn(self) -> Iterator[Any]:
        if self._pool is not None:
            with self._pool.connection() as conn:
                yield conn
            return
        with self._lock:
            assert self._conn is not None
            yield self._conn

    @staticmethod
    def _safe_rollback(conn: Any) -> None:
        rb = getattr(conn, "rollback", None)
        if callable(rb):
            rb()

    def get(self, client: str, channel_id: int) -> ChannelLedgerRecord | None:
        cs_client = Web3.to_checksum_address(client)
        with self._acquire_conn() as conn, conn.cursor() as cur:
            cur.execute(
                _SQL_SELECT_BY_KEY_PG,
                (cs_client, str(int(channel_id))),
            )
            row = cur.fetchone()
        return _row_to_record(row) if row is not None else None

    def upsert(self, record: ChannelLedgerRecord) -> None:
        v = record.latest_voucher
        ts = record.updated_at or int(time.time())
        with self._acquire_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO econ_channels (
                        client, channel_id, provider, cumulative_authorized, max_call_cost,
                        nonce, expiry, signature, cumulative_metered_wei, last_settled_wei,
                        token_address, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (client, channel_id) DO UPDATE SET
                        provider = EXCLUDED.provider,
                        cumulative_authorized = EXCLUDED.cumulative_authorized,
                        max_call_cost = EXCLUDED.max_call_cost,
                        nonce = EXCLUDED.nonce,
                        expiry = EXCLUDED.expiry,
                        signature = EXCLUDED.signature,
                        cumulative_metered_wei = EXCLUDED.cumulative_metered_wei,
                        last_settled_wei = EXCLUDED.last_settled_wei,
                        token_address = EXCLUDED.token_address,
                        updated_at = EXCLUDED.updated_at
                    """,
                    (
                        Web3.to_checksum_address(v.client),
                        str(int(v.channel_id)),
                        Web3.to_checksum_address(v.provider),
                        str(int(v.cumulative_authorized)),
                        str(int(v.max_call_cost)),
                        int(v.nonce),
                        int(v.expiry),
                        v.signature,
                        str(int(record.cumulative_metered_wei)),
                        str(int(record.last_settled_wei)),
                        record.token_address,
                        ts,
                    ),
                )
            conn.commit()

    def commit_call(
        self,
        voucher: CumulativeVoucher,
        actual_cost_wei: int,
        *,
        token_address: str = "",
        updated_at: int | None = None,
    ) -> ChannelLedgerRecord:
        """Atomically lock the channel row (``SELECT ... FOR UPDATE``), verify monotonic nonce
        and exact uint256 cumulative solvency, and commit the updated ledger state.

        Safely handles first-call concurrent insert races across multiple pods by catching
        PostgreSQL ``UniqueViolation`` (23505) and retrying inside ``SELECT ... FOR UPDATE``.
        """
        if actual_cost_wei < 0:
            raise ValueError("actual_cost_wei must be non-negative")
        cs_client = Web3.to_checksum_address(voucher.client)
        cs_provider = Web3.to_checksum_address(voucher.provider)
        chan_str = str(int(voucher.channel_id))
        ts = updated_at or int(time.time())

        for attempt in range(2):
            with self._acquire_conn() as conn:
                try:
                    with conn.cursor() as cur:
                        cur.execute(
                            _SQL_SELECT_BY_KEY_PG_FOR_UPDATE,
                            (cs_client, chan_str),
                        )
                        row = cur.fetchone()
                        existing = _row_to_record(row) if row is not None else None
                        prev_metered = existing.cumulative_metered_wei if existing is not None else 0
                        prev_settled = existing.last_settled_wei if existing is not None else 0

                        if existing is not None and voucher.nonce <= existing.latest_voucher.nonce:
                            raise ChannelConflictError(
                                "stale_nonce",
                                f"stale voucher nonce {voucher.nonce} <= committed "
                                f"{existing.latest_voucher.nonce}",
                            )
                        new_metered = prev_metered + int(actual_cost_wei)
                        if new_metered > int(voucher.cumulative_authorized):
                            raise ChannelConflictError(
                                "insufficient_cumulative_authorization",
                                f"cumulative metered {new_metered} exceeds authorized "
                                f"{voucher.cumulative_authorized}",
                            )
                        tok = token_address or (existing.token_address if existing else "")

                        if existing is None:
                            cur.execute(
                                """
                                INSERT INTO econ_channels (
                                    client, channel_id, provider, cumulative_authorized, max_call_cost,
                                    nonce, expiry, signature, cumulative_metered_wei, last_settled_wei,
                                    token_address, updated_at
                                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                                """,
                                (
                                    cs_client,
                                    chan_str,
                                    cs_provider,
                                    str(int(voucher.cumulative_authorized)),
                                    str(int(voucher.max_call_cost)),
                                    int(voucher.nonce),
                                    int(voucher.expiry),
                                    voucher.signature,
                                    str(new_metered),
                                    str(prev_settled),
                                    tok,
                                    ts,
                                ),
                            )
                        else:
                            cur.execute(
                                """
                                UPDATE econ_channels
                                SET provider = %s,
                                    cumulative_authorized = %s,
                                    max_call_cost = %s,
                                    nonce = %s,
                                    expiry = %s,
                                    signature = %s,
                                    cumulative_metered_wei = %s,
                                    last_settled_wei = %s,
                                    token_address = %s,
                                    updated_at = %s
                                WHERE client = %s AND channel_id = %s
                                """,
                                (
                                    cs_provider,
                                    str(int(voucher.cumulative_authorized)),
                                    str(int(voucher.max_call_cost)),
                                    int(voucher.nonce),
                                    int(voucher.expiry),
                                    voucher.signature,
                                    str(new_metered),
                                    str(prev_settled),
                                    tok,
                                    ts,
                                    cs_client,
                                    chan_str,
                                ),
                            )
                    conn.commit()
                    return ChannelLedgerRecord(
                        latest_voucher=voucher,
                        cumulative_metered_wei=new_metered,
                        last_settled_wei=prev_settled,
                        token_address=tok,
                        updated_at=ts,
                    )
                except ChannelConflictError:
                    self._safe_rollback(conn)
                    raise
                except Exception as exc:
                    self._safe_rollback(conn)
                    if attempt == 0 and _is_unique_violation(exc):
                        continue
                    raise
        raise RuntimeError("unreachable")  # pragma: no cover

    def mark_settled(self, client: str, channel_id: int, settled_wei: int) -> None:
        cs_client = Web3.to_checksum_address(client)
        ts = int(time.time())
        with self._acquire_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT last_settled_wei FROM econ_channels WHERE client = %s AND channel_id = %s",
                    (cs_client, str(int(channel_id))),
                )
                row = cur.fetchone()
                prev_settled = int(row[0]) if row is not None else 0
                next_settled = max(prev_settled, int(settled_wei))
                cur.execute(
                    """
                    UPDATE econ_channels
                    SET last_settled_wei = %s, updated_at = %s
                    WHERE client = %s AND channel_id = %s
                    """,
                    (str(next_settled), ts, cs_client, str(int(channel_id))),
                )
            conn.commit()

    def list_all(self) -> list[ChannelLedgerRecord]:
        with self._acquire_conn() as conn, conn.cursor() as cur:
            cur.execute(_SQL_SELECT_ALL)
            rows = cur.fetchall()
        return [_row_to_record(row) for row in rows]

    def close(self) -> None:
        if self._pool is not None and self._owns_pool:
            self._pool.close()
        elif self._conn is not None:
            with self._lock:
                self._conn.close()


# ---------------------------------------------------------------------------
# Redis / Valkey Backend (Atomic uint256 Lua CAS + TTL-Leased Shared AMM Slots)
# ---------------------------------------------------------------------------

# Pure-Lua arbitrary-precision unsigned decimal helpers keep uint256 wei math exact
# inside Redis/Valkey (Lua 5.1 numbers lose integer precision above 2^53 ~= 9.007e15).
_LUA_DEC_HELPERS = """
local function trim_dec(s)
  s = tostring(s or "0"):gsub("^0+", "")
  if s == "" then return "0" end
  return s
end
local function cmp_dec(a, b)
  a = trim_dec(a)
  b = trim_dec(b)
  if #a ~= #b then
    if #a < #b then return -1 else return 1 end
  end
  if a == b then return 0 end
  if a < b then return -1 else return 1 end
end
local function add_dec(a, b)
  a = trim_dec(a)
  b = trim_dec(b)
  local i, j, carry = #a, #b, 0
  local out = {}
  while i > 0 or j > 0 or carry > 0 do
    local da = i > 0 and (string.byte(a, i) - 48) or 0
    local db = j > 0 and (string.byte(b, j) - 48) or 0
    local sum = da + db + carry
    carry = math.floor(sum / 10)
    out[#out + 1] = string.char((sum % 10) + 48)
    i = i - 1
    j = j - 1
  end
  local rev = {}
  for k = #out, 1, -1 do rev[#rev + 1] = out[k] end
  return trim_dec(table.concat(rev))
end
"""

_REDIS_COMMIT_CALL_LUA = (
    _LUA_DEC_HELPERS
    + """
-- KEYS[1] = channel hash key, KEYS[2] = channel index set key
-- ARGV: 1=client, 2=channel_id, 3=provider, 4=cumulative_authorized, 5=max_call_cost,
--       6=nonce, 7=expiry, 8=signature, 9=actual_cost_wei, 10=token_address, 11=updated_at
local hkey = KEYS[1]
local idxkey = KEYS[2]
local new_nonce = tonumber(ARGV[6])
local existing_nonce = redis.call('HGET', hkey, 'nonce')
local prev_metered = '0'
local prev_settled = '0'
local existing_token = ''
if existing_nonce then
  if new_nonce <= tonumber(existing_nonce) then
    return {'ERR_STALE_NONCE', tostring(existing_nonce)}
  end
  prev_metered = redis.call('HGET', hkey, 'cumulative_metered_wei') or '0'
  prev_settled = redis.call('HGET', hkey, 'last_settled_wei') or '0'
  existing_token = redis.call('HGET', hkey, 'token_address') or ''
end
local new_metered = add_dec(prev_metered, ARGV[9])
if cmp_dec(new_metered, ARGV[4]) > 0 then
  return {'ERR_INSUFFICIENT_AUTH', new_metered}
end
local tok = ARGV[10]
if tok == '' then tok = existing_token end
redis.call(
  'HSET', hkey,
  'client', ARGV[1],
  'channel_id', ARGV[2],
  'provider', ARGV[3],
  'cumulative_authorized', ARGV[4],
  'max_call_cost', ARGV[5],
  'nonce', ARGV[6],
  'expiry', ARGV[7],
  'signature', ARGV[8],
  'cumulative_metered_wei', new_metered,
  'last_settled_wei', prev_settled,
  'token_address', tok,
  'updated_at', ARGV[11]
)
redis.call('SADD', idxkey, hkey)
return {'OK', new_metered, prev_settled, tok}
"""
)

_REDIS_MARK_SETTLED_LUA = (
    _LUA_DEC_HELPERS
    + """
-- KEYS[1] = channel hash key; ARGV[1] = settled_wei, ARGV[2] = updated_at
local hkey = KEYS[1]
if redis.call('EXISTS', hkey) == 0 then return '0' end
local prev = redis.call('HGET', hkey, 'last_settled_wei') or '0'
local next_val = prev
if cmp_dec(ARGV[1], prev) > 0 then next_val = trim_dec(ARGV[1]) end
redis.call('HSET', hkey, 'last_settled_wei', next_val, 'updated_at', ARGV[2])
return next_val
"""
)

_REDIS_AMM_ACQUIRE_LUA = """
-- KEYS[1] = leases ZSET key; ARGV[1] = now_ms, ARGV[2] = expire_ms, ARGV[3] = member ("id:units")
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', tonumber(ARGV[1]))
redis.call('ZADD', KEYS[1], tonumber(ARGV[2]), ARGV[3])
local members = redis.call('ZRANGE', KEYS[1], 0, -1)
local total = 0.0
for _, m in ipairs(members) do
  local sep = string.find(m, ':')
  if sep then
    local u = tonumber(string.sub(m, sep + 1))
    if u then total = total + u end
  end
end
return tostring(total)
"""

_REDIS_AMM_RELEASE_LUA = """
-- KEYS[1] = leases ZSET key; ARGV[1] = now_ms, ARGV[2] = member ("id:units")
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', tonumber(ARGV[1]))
redis.call('ZREM', KEYS[1], ARGV[2])
local members = redis.call('ZRANGE', KEYS[1], 0, -1)
local total = 0.0
for _, m in ipairs(members) do
  local sep = string.find(m, ':')
  if sep then
    local u = tonumber(string.sub(m, sep + 1))
    if u then total = total + u end
  end
end
return tostring(total)
"""

_REDIS_AMM_READ_LUA = """
-- KEYS[1] = leases ZSET key; ARGV[1] = now_ms
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', tonumber(ARGV[1]))
local members = redis.call('ZRANGE', KEYS[1], 0, -1)
local total = 0.0
for _, m in ipairs(members) do
  local sep = string.find(m, ':')
  if sep then
    local u = tonumber(string.sub(m, sep + 1))
    if u then total = total + u end
  end
end
return tostring(total)
"""


def _normalize_redis_url(url: str) -> str:
    """Translate ``valkey://`` / ``valkeys://`` schemes into ``redis://`` / ``rediss://``."""
    raw = url.strip()
    if raw.startswith("valkeys://"):
        return "rediss://" + raw[len("valkeys://") :]
    if raw.startswith("valkey://"):
        return "redis://" + raw[len("valkey://") :]
    return raw


def _hash_to_record(data: dict[Any, Any]) -> ChannelLedgerRecord:
    decoded: dict[str, str] = {}
    for k, v in data.items():
        ks = k.decode("utf-8") if isinstance(k, (bytes, bytearray)) else str(k)
        vs = v.decode("utf-8") if isinstance(v, (bytes, bytearray)) else str(v)
        decoded[ks] = vs
    voucher = CumulativeVoucher(
        client=Web3.to_checksum_address(decoded["client"]),
        provider=Web3.to_checksum_address(decoded["provider"]),
        channel_id=int(decoded["channel_id"]),
        cumulative_authorized=int(decoded["cumulative_authorized"]),
        max_call_cost=int(decoded["max_call_cost"]),
        nonce=int(decoded["nonce"]),
        expiry=int(decoded["expiry"]),
        signature=decoded["signature"],
    )
    return ChannelLedgerRecord(
        latest_voucher=voucher,
        cumulative_metered_wei=int(decoded.get("cumulative_metered_wei", "0")),
        last_settled_wei=int(decoded.get("last_settled_wei", "0")),
        token_address=decoded.get("token_address", ""),
        updated_at=int(decoded.get("updated_at", "0")),
    )


class RedisVoucherStore(VoucherStore):
    """Stateless multi-replica Redis / Valkey backend for Kubernetes HPA deployments.

    Combines:
    1. Atomic uint256-safe Lua compare-and-swap (``commit_call``) eliminating nonce races across pods.
    2. Sorted-set TTL-leased shared ``VirtualAMMPool`` in-flight slot coordination so crashed pods
       cannot leak capacity slots and every replica quotes the identical Little's-Law spot curve.
    """

    backend_name = "redis"
    is_distributed = True
    supports_shared_amm = True

    def __init__(
        self,
        url: str = "redis://localhost:6379/0",
        *,
        client: Any | None = None,
        key_prefix: str = "amortia",
        socket_timeout: float = 5.0,
    ) -> None:
        self.url = _normalize_redis_url(url)
        self.key_prefix = key_prefix.rstrip(":") or "amortia"
        self._owns_client = client is None
        self._client = client if client is not None else self._connect(self.url, socket_timeout)

    @staticmethod
    def _connect(url: str, socket_timeout: float) -> Any:
        try:
            import redis  # type: ignore[import-not-found]

            return redis.Redis.from_url(
                url,
                decode_responses=True,
                socket_timeout=socket_timeout,
                socket_connect_timeout=socket_timeout,
            )
        except ImportError as exc:
            raise RuntimeError(
                "Redis/Valkey voucher storage requires the 'redis' package. "
                "Install with: pip install 'amortia[redis]'"
            ) from exc

    def _channel_key(self, client: str, channel_id: int) -> str:
        return f"{self.key_prefix}:channel:{Web3.to_checksum_address(client)}:{int(channel_id)}"

    @property
    def _index_key(self) -> str:
        return f"{self.key_prefix}:channels"

    def _amm_key(self, pool_key: str) -> str:
        return f"{self.key_prefix}:amm:{pool_key}:leases"

    @staticmethod
    def _decode_str(val: Any) -> str:
        if isinstance(val, (bytes, bytearray)):
            return val.decode("utf-8")
        return str(val)

    def get(self, client: str, channel_id: int) -> ChannelLedgerRecord | None:
        data = self._client.hgetall(self._channel_key(client, channel_id))
        if not data:
            return None
        return _hash_to_record(data)

    def upsert(self, record: ChannelLedgerRecord) -> None:
        v = record.latest_voucher
        cs_client = Web3.to_checksum_address(v.client)
        hkey = self._channel_key(cs_client, v.channel_id)
        ts = record.updated_at or int(time.time())
        mapping = {
            "client": cs_client,
            "channel_id": str(int(v.channel_id)),
            "provider": Web3.to_checksum_address(v.provider),
            "cumulative_authorized": str(int(v.cumulative_authorized)),
            "max_call_cost": str(int(v.max_call_cost)),
            "nonce": str(int(v.nonce)),
            "expiry": str(int(v.expiry)),
            "signature": v.signature,
            "cumulative_metered_wei": str(int(record.cumulative_metered_wei)),
            "last_settled_wei": str(int(record.last_settled_wei)),
            "token_address": record.token_address,
            "updated_at": str(ts),
        }
        self._client.hset(hkey, mapping=mapping)
        self._client.sadd(self._index_key, hkey)

    def commit_call(
        self,
        voucher: CumulativeVoucher,
        actual_cost_wei: int,
        *,
        token_address: str = "",
        updated_at: int | None = None,
    ) -> ChannelLedgerRecord:
        if actual_cost_wei < 0:
            raise ValueError("actual_cost_wei must be non-negative")
        cs_client = Web3.to_checksum_address(voucher.client)
        cs_provider = Web3.to_checksum_address(voucher.provider)
        hkey = self._channel_key(cs_client, voucher.channel_id)
        ts = updated_at or int(time.time())
        res = self._client.eval(
            _REDIS_COMMIT_CALL_LUA,
            2,
            hkey,
            self._index_key,
            cs_client,
            str(int(voucher.channel_id)),
            cs_provider,
            str(int(voucher.cumulative_authorized)),
            str(int(voucher.max_call_cost)),
            str(int(voucher.nonce)),
            str(int(voucher.expiry)),
            voucher.signature,
            str(int(actual_cost_wei)),
            token_address or "",
            str(ts),
        )
        status = self._decode_str(res[0])
        if status == "ERR_STALE_NONCE":
            committed = self._decode_str(res[1])
            raise ChannelConflictError(
                "stale_nonce",
                f"stale voucher nonce {voucher.nonce} <= committed {committed}",
            )
        if status == "ERR_INSUFFICIENT_AUTH":
            metered = self._decode_str(res[1])
            raise ChannelConflictError(
                "insufficient_cumulative_authorization",
                f"cumulative metered {metered} exceeds authorized {voucher.cumulative_authorized}",
            )
        if status != "OK":
            raise RuntimeError(f"Unexpected Redis commit_call response: {res!r}")
        return ChannelLedgerRecord(
            latest_voucher=voucher,
            cumulative_metered_wei=int(self._decode_str(res[1])),
            last_settled_wei=int(self._decode_str(res[2])),
            token_address=self._decode_str(res[3]),
            updated_at=ts,
        )

    def mark_settled(self, client: str, channel_id: int, settled_wei: int) -> None:
        hkey = self._channel_key(client, channel_id)
        self._client.eval(
            _REDIS_MARK_SETTLED_LUA,
            1,
            hkey,
            str(int(settled_wei)),
            str(int(time.time())),
        )

    def list_all(self) -> list[ChannelLedgerRecord]:
        keys = self._client.smembers(self._index_key) or []
        records: list[ChannelLedgerRecord] = []
        for raw_key in keys:
            k = self._decode_str(raw_key)
            data = self._client.hgetall(k)
            if data:
                records.append(_hash_to_record(data))
        records.sort(key=lambda r: r.updated_at)
        return records

    def acquire_amm_slot(
        self,
        pool_key: str,
        units: float = 1.0,
        *,
        lease_ttl_s: float = 60.0,
    ) -> tuple[str, float]:
        if units <= 0:
            raise ValueError("units must be positive")
        now_ms = int(time.time() * 1000)
        expire_ms = now_ms + max(100, int(float(lease_ttl_s) * 1000))
        lease_member = f"{uuid.uuid4().hex}:{float(units):.6f}"
        raw_total = self._client.eval(
            _REDIS_AMM_ACQUIRE_LUA,
            1,
            self._amm_key(pool_key),
            now_ms,
            expire_ms,
            lease_member,
        )
        return lease_member, float(self._decode_str(raw_total))

    def release_amm_slot(self, pool_key: str, lease_id: str) -> float:
        now_ms = int(time.time() * 1000)
        raw_total = self._client.eval(
            _REDIS_AMM_RELEASE_LUA,
            1,
            self._amm_key(pool_key),
            now_ms,
            lease_id,
        )
        return float(self._decode_str(raw_total))

    def get_amm_in_flight(self, pool_key: str) -> float:
        now_ms = int(time.time() * 1000)
        raw_total = self._client.eval(
            _REDIS_AMM_READ_LUA,
            1,
            self._amm_key(pool_key),
            now_ms,
        )
        return float(self._decode_str(raw_total))

    def close(self) -> None:
        if self._owns_client:
            close_fn = getattr(self._client, "close", None)
            if callable(close_fn):
                close_fn()


def create_voucher_store(storage_url: str | None) -> VoucherStore:
    """Instantiate a VoucherStore from a DSN/URL string.

    Supported formats:
      - ``None`` / ``""`` / ``"memory://"``          -> :class:`InMemoryVoucherStore`
      - ``"sqlite:///:memory:"``                     -> :class:`SQLiteVoucherStore` (in-memory)
      - ``"sqlite:///path/to/vouchers.db"``          -> :class:`SQLiteVoucherStore` (WAL)
      - ``"sqlite:////abs/path/to/vouchers.db"``     -> :class:`SQLiteVoucherStore` (WAL)
      - ``"postgresql://..."`` / ``"postgres://..."``-> :class:`PostgresVoucherStore` (pooled + FOR UPDATE)
      - ``"redis://..."`` / ``"rediss://..."``       -> :class:`RedisVoucherStore`
      - ``"valkey://..."`` / ``"valkeys://..."``     -> :class:`RedisVoucherStore`
    """
    if storage_url is None:
        return InMemoryVoucherStore()
    raw = storage_url.strip()
    if raw == "" or raw == "memory://":
        return InMemoryVoucherStore()
    if raw == "sqlite:///:memory:":
        return SQLiteVoucherStore(":memory:")
    if raw.startswith("sqlite:///"):
        return SQLiteVoucherStore(raw[len("sqlite:///") :])
    if raw.startswith("sqlite://"):
        return SQLiteVoucherStore(raw[len("sqlite://") :])
    if raw.startswith(("postgresql://", "postgres://")):
        return PostgresVoucherStore(raw)
    if raw.startswith(("redis://", "rediss://", "valkey://", "valkeys://")):
        return RedisVoucherStore(raw)
    if raw.endswith((".db", ".sqlite", ".sqlite3")):
        return SQLiteVoucherStore(raw)
    raise ValueError(
        f"Unsupported AMORTIA_STORAGE_URL scheme: {storage_url!r}. "
        "Use memory://, sqlite:///path/to/vouchers.db, postgresql://..., or redis://... (valkey://...)."
    )

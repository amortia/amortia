"""Enterprise Audit Sinks for Amortia: Local JSONL/Parquet, S3 Object Lock (WORM), and GCS Bucket Lock.

All sinks preserve the exact cryptographic hash-chain (`prev_record_hash` -> `record_hash`) and
verbatim `voucher` + `receipt` payloads so every flushed segment — whether local JSONL, columnar
Apache Parquet (for DuckDB / BigQuery / Snowflake / ClickHouse), S3 WORM, or GCS WORM — can be
verified end-to-end offline by :func:`amortia.core.audit.verify_audit_ledger` and
``amortia-audit verify``.

URI examples for :func:`create_audit_sink`:
- ``audit.jsonl`` — append-only local hash-chained JSONL (zero extra deps)
- ``audit.parquet`` — local columnar Apache Parquet file (requires ``amortia[parquet]``)
- ``file:///var/log/amortia/segments/?format=parquet&batch_size=500`` — rolling local segments
- ``s3://my-bucket/amortia-audit/?format=parquet&worm=compliance&retention_days=2555``
- ``s3://my-r2-bucket/audit/?format=jsonl&endpoint_url=https://<acct>.r2.cloudflarestorage.com``
- ``gs://my-gcs-bucket/amortia-audit/?format=parquet&worm=locked&retention_days=2555``
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import io
import json
import os
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import parse_qs, urlparse

if TYPE_CHECKING:
    from amortia.core.audit import AuditRecord

AuditFormat = Literal["jsonl", "parquet"]
S3WormMode = Literal["COMPLIANCE", "GOVERNANCE"]
GCSWormMode = Literal["Locked", "Unlocked"]


# ---------------------------------------------------------------------------
# Serialization helpers (lossless JSONL & FinOps-ready Apache Parquet)
# ---------------------------------------------------------------------------


def _record_to_dict(record: AuditRecord | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(record, Mapping):
        return dict(record)
    return asdict(record)


def encode_records_jsonl(records: Iterable[AuditRecord | Mapping[str, Any]]) -> bytes:
    """Serialize audit records into canonical compact newline-delimited JSON bytes."""
    lines = [
        json.dumps(_record_to_dict(r), sort_keys=True, separators=(",", ":"))
        for r in records
    ]
    if not lines:
        return b""
    return ("\n".join(lines) + "\n").encode("utf-8")


def decode_records_jsonl(payload: bytes) -> list[dict[str, Any]]:
    """Decode newline-delimited JSON bytes into audit record dictionaries."""
    out: list[dict[str, Any]] = []
    for raw_line in payload.decode("utf-8").splitlines():
        stripped = raw_line.strip()
        if stripped:
            out.append(json.loads(stripped))
    return out


def _require_pyarrow() -> tuple[Any, Any]:
    try:
        import pyarrow as pa  # type: ignore[import-not-found]
        import pyarrow.parquet as pq  # type: ignore[import-not-found]

        return pa, pq
    except ImportError as exc:
        raise RuntimeError(
            "Parquet audit export/verification requires 'pyarrow'. "
            "Install with: pip install 'amortia[parquet]'"
        ) from exc


def encode_records_parquet(records: Iterable[AuditRecord | Mapping[str, Any]]) -> bytes:
    """Serialize audit records into a FinOps-queryable, cryptographically lossless Parquet buffer.

    Includes flat analytics columns (``client``, ``provider``, ``channel_id``, ``nonce``,
    ``actual_cost_wei``, ``actual_cost_float``, ``cumulative_authorized_wei``, ``recorded_at``)
    for zero-ETL SQL queries in DuckDB, BigQuery, Snowflake, and ClickHouse, alongside verbatim
    ``voucher_json`` and ``receipt_json`` columns for exact offline cryptographic verification.
    """
    pa, pq = _require_pyarrow()
    rows = [_record_to_dict(r) for r in records]
    schema = pa.schema(
        [
            pa.field("index", pa.int64()),
            pa.field("recorded_at", pa.int64()),
            pa.field("protocol", pa.string()),
            pa.field("endpoint", pa.string()),
            pa.field("agent_did", pa.string()),
            pa.field("chain_id", pa.int64()),
            pa.field("settlement_contract", pa.string()),
            pa.field("task_hash", pa.string()),
            pa.field("output_hash", pa.string()),
            pa.field("client", pa.string()),
            pa.field("provider", pa.string()),
            pa.field("channel_id", pa.int64()),
            pa.field("nonce", pa.int64()),
            pa.field("actual_cost_wei", pa.string()),
            pa.field("actual_cost_float", pa.float64()),
            pa.field("cumulative_authorized_wei", pa.string()),
            pa.field("prev_record_hash", pa.string()),
            pa.field("record_hash", pa.string()),
            pa.field("l2_tx_hash", pa.string()),
            pa.field("agent_id", pa.string()),
            pa.field("team", pa.string()),
            pa.field("cost_center", pa.string()),
            pa.field("session_id", pa.string()),
            pa.field("user_id", pa.string()),
            pa.field("trace_id", pa.string()),
            pa.field("model", pa.string()),
            pa.field("cost_usd", pa.float64()),
            pa.field("input_tokens", pa.int64()),
            pa.field("output_tokens", pa.int64()),
            pa.field("voucher_json", pa.string()),
            pa.field("receipt_json", pa.string()),
            pa.field("metadata_json", pa.string()),
        ]
    )
    cols: dict[str, list[Any]] = {field.name: [] for field in schema}
    for row in rows:
        raw_voucher = row.get("voucher")
        voucher = raw_voucher if isinstance(raw_voucher, Mapping) else {}
        receipt = row.get("receipt") or {}
        raw_meta = row.get("metadata")
        meta = raw_meta if isinstance(raw_meta, Mapping) else {}
        actual_cost = int(receipt.get("actual_cost", 0))
        cum_auth = int(voucher.get("cumulative_authorized", 0))
        cols["index"].append(int(row["index"]))
        cols["recorded_at"].append(int(row["recorded_at"]))
        cols["protocol"].append(str(row["protocol"]))
        cols["endpoint"].append(str(row["endpoint"]))
        cols["agent_did"].append(None if row.get("agent_did") is None else str(row["agent_did"]))
        cols["chain_id"].append(int(row["chain_id"]))
        cols["settlement_contract"].append(str(row["settlement_contract"]))
        cols["task_hash"].append(str(row["task_hash"]))
        cols["output_hash"].append(str(row["output_hash"]))
        cols["client"].append(str(voucher.get("client") or receipt.get("client") or ""))
        cols["provider"].append(str(voucher.get("provider") or receipt.get("provider") or ""))
        cols["channel_id"].append(int(voucher.get("channel_id", 0)))
        cols["nonce"].append(int(voucher.get("nonce", 0)))
        cols["actual_cost_wei"].append(str(actual_cost))
        cols["actual_cost_float"].append(float(actual_cost))
        cols["cumulative_authorized_wei"].append(str(cum_auth))
        cols["prev_record_hash"].append(str(row["prev_record_hash"]))
        cols["record_hash"].append(str(row["record_hash"]))
        cols["l2_tx_hash"].append(None if row.get("l2_tx_hash") is None else str(row["l2_tx_hash"]))
        cols["agent_id"].append(
            str(meta["agent_id"])
            if meta.get("agent_id") is not None
            else (str(receipt.get("client")) if receipt.get("client") else None)
        )
        cols["team"].append(None if meta.get("team") is None else str(meta["team"]))
        cols["cost_center"].append(None if meta.get("cost_center") is None else str(meta["cost_center"]))
        cols["session_id"].append(None if meta.get("session_id") is None else str(meta["session_id"]))
        cols["user_id"].append(None if meta.get("user_id") is None else str(meta["user_id"]))
        cols["trace_id"].append(None if meta.get("trace_id") is None else str(meta["trace_id"]))
        cols["model"].append(None if meta.get("model") is None else str(meta["model"]))
        cols["cost_usd"].append(None if meta.get("cost_usd") is None else float(meta["cost_usd"]))
        cols["input_tokens"].append(None if meta.get("input_tokens") is None else int(meta["input_tokens"]))
        cols["output_tokens"].append(None if meta.get("output_tokens") is None else int(meta["output_tokens"]))
        cols["voucher_json"].append(
            "null" if raw_voucher is None else json.dumps(voucher, sort_keys=True, separators=(",", ":"))
        )
        cols["receipt_json"].append(json.dumps(receipt, sort_keys=True, separators=(",", ":")))
        cols["metadata_json"].append(
            None if raw_meta is None else json.dumps(raw_meta, sort_keys=True, separators=(",", ":"))
        )

    table = pa.Table.from_pydict(cols, schema=schema)
    buf = io.BytesIO()
    pq.write_table(table, buf, compression="snappy")
    return buf.getvalue()


def decode_records_parquet(payload: bytes) -> list[dict[str, Any]]:
    """Decode an Amortia Parquet audit segment back into exact canonical audit record dicts."""
    _, pq = _require_pyarrow()
    table = pq.read_table(io.BytesIO(payload))
    py_rows = table.to_pylist()
    out: list[dict[str, Any]] = []
    for row in py_rows:
        rec: dict[str, Any] = {
            "index": int(row["index"]),
            "recorded_at": int(row["recorded_at"]),
            "protocol": str(row["protocol"]),
            "endpoint": str(row["endpoint"]),
            "agent_did": row["agent_did"],
            "chain_id": int(row["chain_id"]),
            "settlement_contract": str(row["settlement_contract"]),
            "task_hash": str(row["task_hash"]),
            "output_hash": str(row["output_hash"]),
            "voucher": json.loads(row["voucher_json"]),
            "receipt": json.loads(row["receipt_json"]),
            "prev_record_hash": str(row["prev_record_hash"]),
            "record_hash": str(row["record_hash"]),
            "l2_tx_hash": row["l2_tx_hash"],
        }
        if "metadata_json" in row:
            rec["metadata"] = (
                None if row["metadata_json"] is None else json.loads(row["metadata_json"])
            )
        out.append(rec)
    return out


def _segment_filename(
    records: list[dict[str, Any]],
    fmt: AuditFormat,
    ts: int | None = None,
) -> str:
    start_idx = int(records[0]["index"])
    end_idx = int(records[-1]["index"])
    stamp = ts if ts is not None else int(time.time())
    ext = "parquet" if fmt == "parquet" else "jsonl"
    return f"segment-{start_idx:012d}-{end_idx:012d}-{stamp}.{ext}"


def _encode_segment(records: list[dict[str, Any]], fmt: AuditFormat) -> tuple[bytes, str]:
    if fmt == "parquet":
        return encode_records_parquet(records), "application/vnd.apache.parquet"
    return encode_records_jsonl(records), "application/x-ndjson"


# ---------------------------------------------------------------------------
# AuditSink Abstraction & Implementations
# ---------------------------------------------------------------------------


class AuditSink(ABC):
    """Abstract destination for tamper-evident hash-chained Amortia audit segments."""

    sink_type: str = "abstract"

    @abstractmethod
    def write_record(self, record: AuditRecord) -> str | None:
        """Buffer or write one record. Returns the flushed segment URI if a flush occurred."""

    @abstractmethod
    def flush(self) -> str | None:
        """Force-flush any buffered records to durable storage. Returns segment URI or ``None``."""

    def close(self) -> None:
        """Flush buffered records and release resources."""
        self.flush()

    def load_tail_state(self) -> tuple[int, str] | None:
        """Optionally inspect existing storage to resume ``(next_index, last_record_hash)``."""
        return None


class LocalFileAuditSink(AuditSink):
    """Local filesystem sink supporting append-only JSONL, single-file Parquet, or rolling segments."""

    sink_type = "local"

    def __init__(
        self,
        path: str | Path,
        *,
        fmt: AuditFormat | None = None,
        rolling_dir: bool = False,
        max_batch_size: int = 1000,
        flush_interval_s: float = 60.0,
    ) -> None:
        self.path = Path(path).expanduser()
        self.rolling_dir = rolling_dir or (self.path.exists() and self.path.is_dir())
        if fmt is not None:
            self.fmt: AuditFormat = fmt
        elif self.path.suffix.lower() == ".parquet":
            self.fmt = "parquet"
        else:
            self.fmt = "jsonl"
        self.max_batch_size = max(1, int(max_batch_size))
        self.flush_interval_s = max(0.1, float(flush_interval_s))
        self._lock = threading.RLock()
        self._buffer: list[dict[str, Any]] = []
        self._last_flush = time.monotonic()

        if self.rolling_dir:
            self.path.mkdir(parents=True, exist_ok=True)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def load_tail_state(self) -> tuple[int, str] | None:
        if self.rolling_dir:
            files = sorted(
                p for p in self.path.iterdir()
                if p.is_file() and p.suffix.lower() in (".jsonl", ".parquet")
            )
            if not files:
                return None
            last_file = files[-1]
            recs = (
                decode_records_parquet(last_file.read_bytes())
                if last_file.suffix.lower() == ".parquet"
                else decode_records_jsonl(last_file.read_bytes())
            )
            if not recs:
                return None
            return int(recs[-1]["index"]) + 1, str(recs[-1]["record_hash"])

        if not self.path.exists():
            return None
        if self.fmt == "parquet":
            recs = decode_records_parquet(self.path.read_bytes())
            if not recs:
                return None
            return int(recs[-1]["index"]) + 1, str(recs[-1]["record_hash"])

        last_idx: int | None = None
        last_hash: str | None = None
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                data = json.loads(stripped)
                last_idx = int(data["index"]) + 1
                last_hash = str(data["record_hash"])
        if last_idx is None or last_hash is None:
            return None
        return last_idx, last_hash

    def write_record(self, record: AuditRecord) -> str | None:
        rec_dict = _record_to_dict(record)
        with self._lock:
            if not self.rolling_dir and self.fmt == "jsonl":
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec_dict, sort_keys=True, separators=(",", ":")) + "\n")
                return str(self.path)

            self._buffer.append(rec_dict)
            now = time.monotonic()
            if (
                len(self._buffer) >= self.max_batch_size
                or (now - self._last_flush) >= self.flush_interval_s
            ):
                return self.flush()
            return None

    def flush(self) -> str | None:
        with self._lock:
            if not self._buffer:
                return None
            batch = list(self._buffer)
            if self.rolling_dir:
                fname = _segment_filename(batch, self.fmt)
                target = self.path / fname
                payload, _ = _encode_segment(batch, self.fmt)
                target.write_bytes(payload)
                self._buffer.clear()
                self._last_flush = time.monotonic()
                return str(target)

            # Single-file Parquet: merge with existing rows if file already exists
            existing_rows: list[dict[str, Any]] = []
            if self.path.exists() and self.path.stat().st_size > 0:
                existing_rows = decode_records_parquet(self.path.read_bytes())
            merged = existing_rows + batch
            tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp_path.write_bytes(encode_records_parquet(merged))
            tmp_path.replace(self.path)
            self._buffer.clear()
            self._last_flush = time.monotonic()
            return str(self.path)


class S3AuditSink(AuditSink):
    """Amazon S3 / Cloudflare R2 / MinIO batched audit sink with S3 Object Lock (WORM) support."""

    sink_type = "s3"

    def __init__(
        self,
        bucket: str,
        prefix: str = "amortia-audit",
        *,
        fmt: AuditFormat = "parquet",
        max_batch_size: int = 1000,
        flush_interval_s: float = 60.0,
        object_lock_mode: S3WormMode | None = None,
        retention_days: int = 0,
        endpoint_url: str | None = None,
        region_name: str | None = None,
        s3_client: Any | None = None,
    ) -> None:
        if not bucket:
            raise ValueError("S3 bucket name must be non-empty")
        if object_lock_mode is not None:
            mode_upper = object_lock_mode.upper()
            if mode_upper not in ("COMPLIANCE", "GOVERNANCE"):
                raise ValueError(
                    f"Unsupported S3 Object Lock mode {object_lock_mode!r}; "
                    "use 'COMPLIANCE' or 'GOVERNANCE'."
                )
            if retention_days <= 0:
                raise ValueError("retention_days must be > 0 when object_lock_mode is enabled")
            self.object_lock_mode: S3WormMode | None = mode_upper  # type: ignore[assignment]
        else:
            self.object_lock_mode = None

        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self.fmt: AuditFormat = fmt
        self.max_batch_size = max(1, int(max_batch_size))
        self.flush_interval_s = max(0.1, float(flush_interval_s))
        self.retention_days = max(0, int(retention_days))
        self.endpoint_url = endpoint_url
        self.region_name = region_name
        self._client = (
            s3_client if s3_client is not None else self._build_client(endpoint_url, region_name)
        )
        self._lock = threading.RLock()
        self._buffer: list[dict[str, Any]] = []
        self._last_flush = time.monotonic()
        self.flushed_uris: list[str] = []

    @staticmethod
    def _build_client(endpoint_url: str | None, region_name: str | None) -> Any:
        try:
            import boto3  # type: ignore[import-not-found]

            kwargs: dict[str, Any] = {}
            if endpoint_url:
                kwargs["endpoint_url"] = endpoint_url
            if region_name:
                kwargs["region_name"] = region_name
            return boto3.client("s3", **kwargs)
        except ImportError as exc:
            raise RuntimeError(
                "S3/R2 audit storage requires 'boto3'. Install with: pip install 'amortia[s3]'"
            ) from exc

    def _object_key(self, filename: str) -> str:
        return f"{self.prefix}/{filename}" if self.prefix else filename

    def write_record(self, record: AuditRecord) -> str | None:
        with self._lock:
            self._buffer.append(_record_to_dict(record))
            now = time.monotonic()
            if (
                len(self._buffer) >= self.max_batch_size
                or (now - self._last_flush) >= self.flush_interval_s
            ):
                return self.flush()
            return None

    def flush(self) -> str | None:
        with self._lock:
            if not self._buffer:
                return None
            batch = list(self._buffer)
            payload, content_type = _encode_segment(batch, self.fmt)
            key = self._object_key(_segment_filename(batch, self.fmt))
            sha256_b64 = base64.b64encode(hashlib.sha256(payload).digest()).decode("ascii")
            put_kwargs: dict[str, Any] = {
                "Bucket": self.bucket,
                "Key": key,
                "Body": payload,
                "ContentType": content_type,
                "ChecksumAlgorithm": "SHA256",
                "ChecksumSHA256": sha256_b64,
                "Metadata": {
                    "amortia-first-index": str(batch[0]["index"]),
                    "amortia-last-index": str(batch[-1]["index"]),
                    "amortia-record-count": str(len(batch)),
                    "amortia-last-record-hash": str(batch[-1]["record_hash"]),
                },
            }
            if self.object_lock_mode is not None:
                retain_until = dt.datetime.now(dt.UTC) + dt.timedelta(days=self.retention_days)
                put_kwargs["ObjectLockMode"] = self.object_lock_mode
                put_kwargs["ObjectLockRetainUntilDate"] = retain_until

            self._client.put_object(**put_kwargs)
            uri = f"s3://{self.bucket}/{key}"
            self.flushed_uris.append(uri)
            self._buffer.clear()
            self._last_flush = time.monotonic()
            return uri


class GCSAuditSink(AuditSink):
    """Google Cloud Storage batched audit sink with GCS Object Retention Lock (WORM) support."""

    sink_type = "gcs"

    def __init__(
        self,
        bucket: str,
        prefix: str = "amortia-audit",
        *,
        fmt: AuditFormat = "parquet",
        max_batch_size: int = 1000,
        flush_interval_s: float = 60.0,
        retention_mode: GCSWormMode | None = None,
        retention_days: int = 0,
        gcs_client: Any | None = None,
    ) -> None:
        if not bucket:
            raise ValueError("GCS bucket name must be non-empty")
        if retention_mode is not None:
            norm = retention_mode.strip().capitalize()
            if norm not in ("Locked", "Unlocked"):
                raise ValueError(
                    f"Unsupported GCS retention mode {retention_mode!r}; use 'Locked' or 'Unlocked'."
                )
            if retention_days <= 0:
                raise ValueError("retention_days must be > 0 when retention_mode is enabled")
            self.retention_mode: GCSWormMode | None = norm  # type: ignore[assignment]
        else:
            self.retention_mode = None

        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self.fmt: AuditFormat = fmt
        self.max_batch_size = max(1, int(max_batch_size))
        self.flush_interval_s = max(0.1, float(flush_interval_s))
        self.retention_days = max(0, int(retention_days))
        self._client = gcs_client if gcs_client is not None else self._build_client()
        self._lock = threading.RLock()
        self._buffer: list[dict[str, Any]] = []
        self._last_flush = time.monotonic()
        self.flushed_uris: list[str] = []

    @staticmethod
    def _build_client() -> Any:
        try:
            from google.cloud import storage as gcs_storage  # type: ignore[import-not-found]

            return gcs_storage.Client()
        except ImportError as exc:
            raise RuntimeError(
                "GCS audit storage requires 'google-cloud-storage'. "
                "Install with: pip install 'amortia[gcs]'"
            ) from exc

    def _object_name(self, filename: str) -> str:
        return f"{self.prefix}/{filename}" if self.prefix else filename

    def write_record(self, record: AuditRecord) -> str | None:
        with self._lock:
            self._buffer.append(_record_to_dict(record))
            now = time.monotonic()
            if (
                len(self._buffer) >= self.max_batch_size
                or (now - self._last_flush) >= self.flush_interval_s
            ):
                return self.flush()
            return None

    def flush(self) -> str | None:
        with self._lock:
            if not self._buffer:
                return None
            batch = list(self._buffer)
            payload, content_type = _encode_segment(batch, self.fmt)
            obj_name = self._object_name(_segment_filename(batch, self.fmt))
            bucket_obj = self._client.bucket(self.bucket)
            blob = bucket_obj.blob(obj_name)
            blob.metadata = {
                "amortia-first-index": str(batch[0]["index"]),
                "amortia-last-index": str(batch[-1]["index"]),
                "amortia-record-count": str(len(batch)),
                "amortia-last-record-hash": str(batch[-1]["record_hash"]),
            }
            if self.retention_mode is not None:
                retain_until = dt.datetime.now(dt.UTC) + dt.timedelta(days=self.retention_days)
                blob.retention.mode = self.retention_mode
                blob.retention.retain_until_time = retain_until

            blob.upload_from_string(payload, content_type=content_type)
            uri = f"gs://{self.bucket}/{obj_name}"
            self.flushed_uris.append(uri)
            self._buffer.clear()
            self._last_flush = time.monotonic()
            return uri


def _parse_fmt(raw: str | None, default: AuditFormat) -> AuditFormat:
    if not raw:
        return default
    val = raw.strip().lower()
    if val in ("jsonl", "ndjson"):
        return "jsonl"
    if val == "parquet":
        return "parquet"
    raise ValueError(f"Unsupported audit format {raw!r}; use 'jsonl' or 'parquet'.")


def create_audit_sink(
    uri: str | Path,
    *,
    s3_client: Any | None = None,
    gcs_client: Any | None = None,
) -> AuditSink:
    """Instantiate an :class:`AuditSink` from a local path or cloud URI.

    Query parameters supported on ``file://``, ``s3://``, and ``gs://`` URIs:
      - ``format=jsonl|parquet`` (defaults to ``parquet`` for ``s3://``/``gs://``, inferred locally)
      - ``batch_size=<int>`` (default 1000)
      - ``flush_interval_s=<float>`` (default 60.0)
      - ``worm=compliance|governance`` (S3) or ``worm=locked|unlocked`` (GCS)
      - ``retention_days=<int>`` (required when ``worm`` is set)
      - ``endpoint_url=<url>`` & ``region=<region>`` (for S3-compatible Cloudflare R2 / MinIO)
    """
    raw = str(uri).strip()
    parsed = urlparse(raw)
    qs = parse_qs(parsed.query)

    def _q(name: str, default: str | None = None) -> str | None:
        vals = qs.get(name)
        return vals[0] if vals else default

    batch_size = int(_q("batch_size", "1000") or "1000")
    flush_interval_s = float(_q("flush_interval_s", "60.0") or "60.0")
    retention_days = int(_q("retention_days", "0") or "0")
    worm = _q("worm")

    if parsed.scheme == "s3":
        fmt = _parse_fmt(_q("format"), "parquet")
        lock_mode: S3WormMode | None = worm.upper() if worm else None  # type: ignore[assignment]
        return S3AuditSink(
            bucket=parsed.netloc,
            prefix=parsed.path.lstrip("/"),
            fmt=fmt,
            max_batch_size=batch_size,
            flush_interval_s=flush_interval_s,
            object_lock_mode=lock_mode,
            retention_days=retention_days,
            endpoint_url=_q("endpoint_url"),
            region_name=_q("region"),
            s3_client=s3_client,
        )

    if parsed.scheme == "gs":
        fmt = _parse_fmt(_q("format"), "parquet")
        ret_mode: GCSWormMode | None = worm.capitalize() if worm else None  # type: ignore[assignment]
        return GCSAuditSink(
            bucket=parsed.netloc,
            prefix=parsed.path.lstrip("/"),
            fmt=fmt,
            max_batch_size=batch_size,
            flush_interval_s=flush_interval_s,
            retention_mode=ret_mode,
            retention_days=retention_days,
            gcs_client=gcs_client,
        )

    if parsed.scheme == "file":
        local_path = Path(parsed.path)
        rolling = parsed.path.endswith("/") or local_path.is_dir()
        default_fmt: AuditFormat = "parquet" if local_path.suffix.lower() == ".parquet" else "jsonl"
        fmt = _parse_fmt(_q("format"), default_fmt)
        return LocalFileAuditSink(
            local_path,
            fmt=fmt,
            rolling_dir=rolling,
            max_batch_size=batch_size,
            flush_interval_s=flush_interval_s,
        )

    if parsed.scheme and parsed.scheme not in ("", "file") and len(parsed.scheme) > 1:
        raise ValueError(
            f"Unsupported audit sink scheme {parsed.scheme!r}. "
            "Use a local path (.jsonl/.parquet), file://..., s3://..., or gs://...."
        )

    local = Path(raw)
    return LocalFileAuditSink(
        local,
        rolling_dir=raw.endswith("/") or (local.exists() and local.is_dir()),
        max_batch_size=batch_size,
        flush_interval_s=flush_interval_s,
    )


# ---------------------------------------------------------------------------
# Unified Reader for Offline Cryptographic Verification (JSONL/Parquet/S3/GCS)
# ---------------------------------------------------------------------------


def load_audit_records(
    source: str | Path,
    *,
    s3_client: Any | None = None,
    gcs_client: Any | None = None,
) -> list[dict[str, Any]]:
    """Load ordered audit records from a local JSONL/Parquet file, segment directory, S3, or GCS."""
    raw = str(source).strip()
    parsed = urlparse(raw)

    if parsed.scheme == "s3":
        qs = parse_qs(parsed.query)
        ep = (
            (qs.get("endpoint_url") or [None])[0]
            or os.environ.get("AMORTIA_S3_ENDPOINT_URL")
            or os.environ.get("AWS_ENDPOINT_URL_S3")
        )
        reg = (qs.get("region") or [None])[0] or os.environ.get("AWS_DEFAULT_REGION")
        client = s3_client if s3_client is not None else S3AuditSink._build_client(ep, reg)
        bucket = parsed.netloc
        prefix = parsed.path.lstrip("/")
        if prefix.endswith((".jsonl", ".parquet")):
            keys = [prefix]
        else:
            keys = _list_s3_keys(client, bucket, prefix)
        records: list[dict[str, Any]] = []
        for key in sorted(keys):
            resp = client.get_object(Bucket=bucket, Key=key)
            body = resp["Body"].read()
            records.extend(_decode_by_name(key, body))
        return records

    if parsed.scheme == "gs":
        client = gcs_client if gcs_client is not None else GCSAuditSink._build_client()
        bucket_name = parsed.netloc
        prefix = parsed.path.lstrip("/")
        bucket_obj = client.bucket(bucket_name)
        if prefix.endswith((".jsonl", ".parquet")):
            blobs = [bucket_obj.blob(prefix)]
        else:
            blobs = sorted(
                (
                    b
                    for b in client.list_blobs(bucket_name, prefix=prefix)
                    if b.name.endswith((".jsonl", ".parquet"))
                ),
                key=lambda b: b.name,
            )
        records = []
        for blob in blobs:
            payload = blob.download_as_bytes()
            records.extend(_decode_by_name(blob.name, payload))
        return records

    path = Path(parsed.path if parsed.scheme == "file" else raw).expanduser()
    if not path.exists():
        raise FileNotFoundError(f"Ledger file not found: {path}")

    if path.is_dir():
        files = sorted(
            p for p in path.iterdir()
            if p.is_file() and p.suffix.lower() in (".jsonl", ".parquet")
        )
        records = []
        for f in files:
            records.extend(_decode_by_name(f.name, f.read_bytes()))
        return records

    return _decode_by_name(path.name, path.read_bytes())


def _list_s3_keys(client: Any, bucket: str, prefix: str) -> list[str]:
    keys: list[str] = []
    kwargs: dict[str, Any] = {"Bucket": bucket}
    if prefix:
        kwargs["Prefix"] = prefix
    while True:
        resp = client.list_objects_v2(**kwargs)
        for item in resp.get("Contents") or []:
            key = str(item["Key"])
            if key.endswith((".jsonl", ".parquet")):
                keys.append(key)
        if not resp.get("IsTruncated"):
            break
        kwargs["ContinuationToken"] = resp["NextContinuationToken"]
    return keys


def _decode_by_name(name: str, payload: bytes) -> list[dict[str, Any]]:
    if name.lower().endswith(".parquet"):
        return decode_records_parquet(payload)
    return decode_records_jsonl(payload)

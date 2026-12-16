"""Cryptographic Audit Ledger & Verifier linking DID -> task_hash -> voucher -> receipt -> L2 tx.

Each call is persisted as a hash-chained entry (``prev_record_hash`` -> ``record_hash``) to a local
JSONL file, local Apache Parquet file/directory, Amazon S3 / Cloudflare R2 (with S3 Object Lock
WORM), or Google Cloud Storage (with GCS Object Retention Lock WORM), so any tampering, truncation,
overcharge, or forged client/provider signature is detected offline by :func:`verify_audit_ledger`
or the ``amortia-audit verify`` CLI.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import threading
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Self
from urllib.parse import urlparse

from web3 import Web3

from amortia.core.audit_sinks import (
    AuditSink,
    LocalFileAuditSink,
    create_audit_sink,
    load_audit_records,
)
from amortia.core.identity import (
    ERC8004IdentityResolver,
    IdentityVerificationError,
    parse_agent_did,
)
from amortia.core.schemas import CumulativeVoucher, MeteredReceipt
from amortia.core.vouchers import (
    ReceiptVerificationError,
    compute_canonical_json_hash,
    recover_voucher_signer,
    verify_metered_receipt,
)

GENESIS_RECORD_HASH = "0x" + "0" * 64


@dataclass(frozen=True)
class AuditRecord:
    """Single hash-chained audit entry binding task, DID, optional voucher, signed receipt, and L2 tx."""

    index: int
    recorded_at: int
    protocol: str  # "mcp" | "a2a" | "openai" | "anthropic" | "gemini"
    endpoint: str
    agent_did: str | None
    chain_id: int
    settlement_contract: str
    task_hash: str
    output_hash: str
    voucher: dict[str, Any] | None
    receipt: dict[str, Any]
    prev_record_hash: str
    record_hash: str
    l2_tx_hash: str | None = None
    metadata: dict[str, Any] | None = None


@dataclass
class AuditVerificationReport:
    """Result of cryptographically auditing a JSONL, Parquet, S3, or GCS receipt ledger."""

    path: str
    valid: bool
    total_records: int
    verified_vouchers: int
    verified_receipts: int
    verified_identities: int
    total_metered_wei: int
    unique_dids: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _compute_record_hash(record_body: dict[str, Any]) -> str:
    encoded = json.dumps(record_body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "0x" + hashlib.sha256(encoded).hexdigest()


def _is_remote_uri(target: str | Path) -> bool:
    scheme = urlparse(str(target).strip()).scheme
    return scheme in ("s3", "gs")


class AuditLedger:
    """Thread-safe, append-only, hash-chained audit ledger for client or proxy verifiable calls.

    Accepts a local ``.jsonl`` path, local ``.parquet`` path, rolling local directory,
    ``s3://bucket/prefix?...`` (WORM Object Lock), ``gs://bucket/prefix?...`` (WORM Bucket Lock),
    or an explicit :class:`AuditSink` instance (including dual-write to local + cloud).
    """

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        sink: AuditSink | None = None,
        s3_client: Any | None = None,
        gcs_client: Any | None = None,
    ) -> None:
        if path is None and sink is None:
            raise ValueError("Provide either 'path' (local path or s3:///gs:// URI) or 'sink'")

        self._lock = threading.RLock()
        self._sinks: list[AuditSink] = []
        self.uri: str = str(path) if path is not None else f"{sink.sink_type}://custom"  # type: ignore[union-attr]

        if path is not None:
            primary = create_audit_sink(path, s3_client=s3_client, gcs_client=gcs_client)
            self._sinks.append(primary)
            if isinstance(primary, LocalFileAuditSink):
                self.path: Path | None = primary.path
            else:
                self.path = None
        else:
            self.path = None

        if sink is not None:
            self._sinks.append(sink)

        self._index = 0
        self._last_hash = GENESIS_RECORD_HASH
        self._hydrate_tail()

    def _hydrate_tail(self) -> None:
        for sink in self._sinks:
            tail = sink.load_tail_state()
            if tail is not None:
                self._index, self._last_hash = tail
                return

    def append(
        self,
        *,
        protocol: str,
        endpoint: str,
        agent_did: str | None,
        chain_id: int,
        settlement_contract: str,
        request_payload: dict[str, Any],
        response_payload: dict[str, Any],
        voucher: CumulativeVoucher | None,
        receipt: MeteredReceipt,
        l2_tx_hash: str | None = None,
        output_hash_override: str | None = None,
        task_hash_override: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> AuditRecord:
        with self._lock:
            body: dict[str, Any] = {
                "index": self._index,
                "recorded_at": int(time.time()),
                "protocol": protocol,
                "endpoint": endpoint,
                "agent_did": agent_did,
                "chain_id": int(chain_id),
                "settlement_contract": Web3.to_checksum_address(settlement_contract),
                "task_hash": (
                    task_hash_override
                    if task_hash_override is not None
                    else compute_canonical_json_hash(request_payload)
                ),
                "output_hash": (
                    output_hash_override
                    if output_hash_override is not None
                    else compute_canonical_json_hash(response_payload)
                ),
                "voucher": asdict(voucher) if voucher is not None else None,
                "receipt": asdict(receipt),
                "prev_record_hash": self._last_hash,
                "l2_tx_hash": l2_tx_hash,
                "metadata": metadata,
            }
            record_hash = _compute_record_hash(body)
            record = AuditRecord(**body, record_hash=record_hash)
            for sink in self._sinks:
                sink.write_record(record)
            self._index += 1
            self._last_hash = record_hash
            return record

    def flush(self) -> list[str]:
        """Force-flush all attached sinks and return the list of written segment URIs/paths."""
        with self._lock:
            flushed: list[str] = []
            for sink in self._sinks:
                res = sink.flush()
                if res is not None:
                    flushed.append(res)
            return flushed

    def close(self) -> None:
        """Flush buffered segments and close all attached sinks."""
        with self._lock:
            for sink in self._sinks:
                sink.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def _verify_record_dicts(
    source_label: str,
    records: list[dict[str, Any] | str],
    *,
    identity_resolver: ERC8004IdentityResolver | None = None,
) -> AuditVerificationReport:
    errors: list[str] = []
    prev_hash = GENESIS_RECORD_HASH
    expected_index = 0
    verified_vouchers = 0
    verified_receipts = 0
    verified_identities = 0
    total_metered = 0
    seen_dids: set[str] = set()
    channel_state: dict[tuple[str, str, int], tuple[int, int]] = {}  # (client, provider, chan) -> (nonce, metered)

    for line_no, item in enumerate(records, start=1):
        if isinstance(item, str):
            try:
                data = json.loads(item)
            except json.JSONDecodeError as exc:
                errors.append(f"Line {line_no}: invalid JSON ({exc})")
                continue
        else:
            data = item

        idx = data.get("index")
        if idx != expected_index:
            errors.append(f"Line {line_no}: expected index {expected_index}, got {idx}")
        expected_index += 1

        if data.get("prev_record_hash") != prev_hash:
            errors.append(
                f"Line {line_no}: hash chain broken (prev_record_hash={data.get('prev_record_hash')}, "
                f"expected={prev_hash})"
            )

        stored_hash = data.get("record_hash")
        body = {k: v for k, v in data.items() if k != "record_hash"}
        recomputed_hash = _compute_record_hash(body)
        if stored_hash != recomputed_hash:
            errors.append(
                f"Line {line_no}: record_hash tampered (stored={stored_hash}, recomputed={recomputed_hash})"
            )
        prev_hash = str(stored_hash)

        # 1. Verify optional EIP-712 client voucher signature (present in x402 mode; None in zero-crypto policy mode)
        voucher: CumulativeVoucher | None = None
        chain_id = int(data["chain_id"])
        raw_voucher = data.get("voucher")
        if raw_voucher is not None:
            try:
                voucher = CumulativeVoucher(**raw_voucher)
                settlement_contract = Web3.to_checksum_address(data["settlement_contract"])
                voucher_signer = Web3.to_checksum_address(
                    recover_voucher_signer(voucher, chain_id, settlement_contract)
                )
                voucher_client = Web3.to_checksum_address(voucher.client)
                if voucher_signer != voucher_client:
                    errors.append(
                        f"Line {line_no}: voucher signer {voucher_signer} != voucher.client {voucher_client}"
                    )
                else:
                    verified_vouchers += 1
            except Exception as exc:  # noqa: BLE001
                errors.append(f"Line {line_no}: voucher verification failed ({exc})")
                continue

        # 2. Verify EIP-191 provider receipt signature, output_hash binding, and non-overcharge
        try:
            receipt = MeteredReceipt(**data["receipt"])
            verify_metered_receipt(
                receipt,
                response_json=None,
                expected_provider=voucher.provider if voucher is not None else receipt.provider,
                expected_client=voucher.client if voucher is not None else None,
                max_call_cost=voucher.max_call_cost if voucher is not None else None,
            )
            if receipt.output_hash != data.get("output_hash"):
                errors.append(
                    f"Line {line_no}: audit output_hash {data.get('output_hash')} != "
                    f"signed receipt output_hash {receipt.output_hash}"
                )
            else:
                verified_receipts += 1
        except ReceiptVerificationError as exc:
            errors.append(f"Line {line_no}: receipt verification failed ({exc})")
            continue

        # 3. Verify channel monotonicity & cumulative authorization solvency (when x402 voucher present)
        if voucher is not None:
            chan_key = (
                Web3.to_checksum_address(voucher.client),
                Web3.to_checksum_address(voucher.provider),
                voucher.channel_id,
            )
            prev_nonce, prev_metered = channel_state.get(chan_key, (0, 0))
            if voucher.nonce <= prev_nonce:
                errors.append(
                    f"Line {line_no}: non-monotonic voucher nonce {voucher.nonce} <= {prev_nonce}"
                )
            new_metered = prev_metered + receipt.actual_cost
            if new_metered > voucher.cumulative_authorized:
                errors.append(
                    f"Line {line_no}: cumulative metered {new_metered} > voucher.cumulative_authorized "
                    f"{voucher.cumulative_authorized}"
                )
            channel_state[chan_key] = (voucher.nonce, new_metered)
        total_metered += receipt.actual_cost

        # 4. Verify decentralized identity DID syntax (+ on-chain/resolver owner binding if provided)
        did = data.get("agent_did")
        if did:
            seen_dids.add(str(did))
            try:
                parsed = parse_agent_did(str(did))
                if parsed.chain_id != chain_id:
                    errors.append(
                        f"Line {line_no}: DID chain_id {parsed.chain_id} != record chain_id {chain_id}"
                    )
                elif identity_resolver is not None:
                    identity_resolver.verify_provider_identity(
                        str(did),
                        voucher.provider if voucher is not None else receipt.provider,
                        expected_chain_id=chain_id,
                    )
                    verified_identities += 1
                else:
                    verified_identities += 1
            except IdentityVerificationError as exc:
                errors.append(f"Line {line_no}: identity verification failed ({exc})")

    return AuditVerificationReport(
        path=source_label,
        valid=len(errors) == 0,
        total_records=len(records),
        verified_vouchers=verified_vouchers,
        verified_receipts=verified_receipts,
        verified_identities=verified_identities,
        total_metered_wei=total_metered,
        unique_dids=sorted(seen_dids),
        errors=errors,
    )


def verify_audit_ledger(
    path: str | Path,
    identity_resolver: ERC8004IdentityResolver | None = None,
    *,
    s3_client: Any | None = None,
    gcs_client: Any | None = None,
) -> AuditVerificationReport:
    """Replay and cryptographically verify every record in a JSONL, Parquet, S3, or GCS audit ledger."""
    source_str = str(path).strip()
    if not _is_remote_uri(source_str):
        local_path = Path(urlparse(source_str).path if source_str.startswith("file://") else source_str)
        if not local_path.exists():
            return AuditVerificationReport(
                path=str(local_path),
                valid=False,
                total_records=0,
                verified_vouchers=0,
                verified_receipts=0,
                verified_identities=0,
                total_metered_wei=0,
                errors=[f"Ledger file not found: {local_path}"],
            )
        if local_path.is_file() and local_path.suffix.lower() != ".parquet":
            # Keep raw line-by-line JSON parsing for local JSONL so partial corruption reports line numbers
            raw_lines = [
                ln.strip()
                for ln in local_path.read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            return _verify_record_dicts(
                str(local_path), raw_lines, identity_resolver=identity_resolver
            )

    try:
        records = load_audit_records(source_str, s3_client=s3_client, gcs_client=gcs_client)
    except Exception as exc:  # noqa: BLE001
        return AuditVerificationReport(
            path=source_str,
            valid=False,
            total_records=0,
            verified_vouchers=0,
            verified_receipts=0,
            verified_identities=0,
            total_metered_wei=0,
            errors=[f"Failed to load audit ledger {source_str}: {exc}"],
        )

    return _verify_record_dicts(source_str, records, identity_resolver=identity_resolver)


def summarize_audit_ledger(
    path: str | Path,
    *,
    group_by: str = "agent",
    s3_client: Any | None = None,
    gcs_client: Any | None = None,
) -> dict[str, Any]:
    """Compute a FinOps spend & token summary grouped by ``agent|model|team|user|session|cost_center|protocol``."""
    valid_groups = ("agent", "model", "team", "user", "session", "cost_center", "protocol")
    if group_by not in valid_groups:
        raise ValueError(f"Unsupported group_by {group_by!r}; choose from {', '.join(valid_groups)}")
    source_str = str(path).strip()
    records = load_audit_records(source_str, s3_client=s3_client, gcs_client=gcs_client)

    buckets: dict[str, dict[str, Any]] = {}
    total_usd = 0.0
    total_wei = 0
    total_in = 0
    total_out = 0
    total_cached = 0

    for rec in records:
        meta = rec.get("metadata") if isinstance(rec.get("metadata"), dict) else {}
        receipt = rec.get("receipt") if isinstance(rec.get("receipt"), dict) else {}
        voucher = rec.get("voucher") if isinstance(rec.get("voucher"), dict) else {}
        actual_wei = int(receipt.get("actual_cost", 0) or 0)
        cost_usd = float(meta.get("cost_usd", 0.0) or 0.0)
        in_tok = int(meta.get("input_tokens", 0) or 0)
        out_tok = int(meta.get("output_tokens", 0) or 0)
        cached_tok = int(meta.get("cached_tokens", 0) or 0)

        if group_by == "agent":
            key = str(meta.get("agent_id") or voucher.get("client") or receipt.get("client") or "unknown")
        elif group_by == "model":
            key = str(meta.get("model") or "unknown")
        elif group_by == "team":
            key = str(meta.get("team") or "unassigned")
        elif group_by == "user":
            key = str(meta.get("user_id") or "anonymous")
        elif group_by == "session":
            key = str(meta.get("session_id") or "none")
        elif group_by == "cost_center":
            key = str(meta.get("cost_center") or "unassigned")
        else:
            key = str(rec.get("protocol") or "unknown")

        b = buckets.setdefault(
            key,
            {
                "key": key,
                "calls": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cached_tokens": 0,
                "cost_usd": 0.0,
                "metered_wei": 0,
            },
        )
        b["calls"] += 1
        b["input_tokens"] += in_tok
        b["output_tokens"] += out_tok
        b["cached_tokens"] += cached_tok
        b["cost_usd"] = round(b["cost_usd"] + cost_usd, 6)
        b["metered_wei"] += actual_wei

        total_usd += cost_usd
        total_wei += actual_wei
        total_in += in_tok
        total_out += out_tok
        total_cached += cached_tok

    groups_sorted = sorted(
        buckets.values(),
        key=lambda x: (x["cost_usd"], x["metered_wei"], x["calls"]),
        reverse=True,
    )
    return {
        "path": source_str,
        "group_by": group_by,
        "total_records": len(records),
        "total_cost_usd": round(total_usd, 6),
        "total_metered_wei": total_wei,
        "total_input_tokens": total_in,
        "total_output_tokens": total_out,
        "total_cached_tokens": total_cached,
        "groups": groups_sorted,
    }


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="amortia-audit",
        description=(
            "Cryptographically verify and summarize AI agent execution & payment audit ledgers "
            "(local JSONL/Parquet, rolling directories, s3://, or gs://)."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)
    verify_cmd = sub.add_parser(
        "verify",
        help="Verify a hash-chained JSONL, Parquet, S3, or GCS audit ledger.",
    )
    verify_cmd.add_argument(
        "ledger",
        type=str,
        help="Path or URI to audit ledger (e.g. audit.jsonl, audit.parquet, s3://bucket/prefix, gs://bucket/prefix)",
    )
    verify_cmd.add_argument(
        "--rpc-url",
        default=None,
        help="Optional L2 JSON-RPC URL to resolve and verify ERC-8004 DID owners on-chain",
    )
    verify_cmd.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")

    summary_cmd = sub.add_parser(
        "summary",
        help="Print a FinOps spend & token breakdown grouped by agent, model, team, user, session, or cost_center.",
    )
    summary_cmd.add_argument(
        "ledger",
        type=str,
        help="Path or URI to audit ledger (JSONL, Parquet, directory, s3://, or gs://)",
    )
    summary_cmd.add_argument(
        "--by",
        dest="group_by",
        choices=["agent", "model", "team", "user", "session", "cost_center", "protocol"],
        default="agent",
        help="Grouping dimension (default: agent)",
    )
    summary_cmd.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    args = build_cli_parser().parse_args(argv)
    if args.command == "verify":
        resolver = ERC8004IdentityResolver(rpc_url=args.rpc_url) if args.rpc_url else None
        report = verify_audit_ledger(args.ledger, identity_resolver=resolver)
        if args.as_json:
            print(json.dumps(asdict(report), indent=2))
        else:
            status = "PASS" if report.valid else "FAIL"
            print(
                f"[amortia-audit] {status} | records={report.total_records} | "
                f"vouchers={report.verified_vouchers} | receipts={report.verified_receipts} | "
                f"identities={report.verified_identities} | total_metered_wei={report.total_metered_wei}"
            )
            if report.unique_dids:
                print(f"  DIDs: {', '.join(report.unique_dids)}")
            for err in report.errors:
                print(f"  ERROR: {err}")
        sys.exit(0 if report.valid else 1)
    if args.command == "summary":
        summary = summarize_audit_ledger(args.ledger, group_by=args.group_by)
        if args.as_json:
            print(json.dumps(summary, indent=2))
        else:
            print(
                f"[amortia-audit summary] by={summary['group_by']} | records={summary['total_records']} | "
                f"total_usd=${summary['total_cost_usd']:.6f} | tokens={summary['total_input_tokens']:,} in / "
                f"{summary['total_output_tokens']:,} out ({summary['total_cached_tokens']:,} cached)"
            )
            if summary["groups"]:
                header = f"{summary['group_by'].upper():<28} {'CALLS':>6} {'IN_TOK':>10} {'OUT_TOK':>10} {'COST_USD':>12}"
                print(header)
                print("-" * len(header))
                for grp in summary["groups"]:
                    print(
                        f"{grp['key'][:28]:<28} {grp['calls']:>6} {grp['input_tokens']:>10,} "
                        f"{grp['output_tokens']:>10,} ${grp['cost_usd']:>11.6f}"
                    )
        sys.exit(0)


if __name__ == "__main__":
    main()

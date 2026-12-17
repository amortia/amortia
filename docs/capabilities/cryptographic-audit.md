---
description: "Learn how Amortia seals EIP-191 signed SHA-256 hash-chained receipts in JSONL, Parquet, S3 Object Lock, or GCS WORM and verifies them offline with amortia-audit."
math: true
---

# Cryptographic Receipts & `amortia-audit`

Every paid MCP or A2A call routed through Amortia produces a verifiable cryptographic chain linking the request input, provider identity, signed payment authorization, exact response payload, and optional Layer-2 settlement transaction.

---

## What Gets Signed on Every Call

Every entry in `AuditLedger` binds the full execution context into a deterministic SHA-256 chain:

1. **Client Authorization (`X-PAYMENT`):** EIP-712 typed signature over the cumulative channel voucher (`client`, `provider`, `channelId`, `cumulativeAuthorized`, `maxCallCost`, `nonce`, `expiry`, and optional `token`).
2. **Provider Receipt (`X-PAYMENT-RESPONSE`):** Provider EIP-191 signature over the metered execution result, including `actual_cost`, `metered_units`, `output_tokens`, `channel_id`, `nonce`, and $\mathrm{output\_hash} = \operatorname{SHA256}(\text{canonical\_response\_json})$.
3. **Optional SLA Commitment (`X-SLA-COMMITMENT`):** Signed when `AMORTIA_SLA_CONTRACT` is configured, allowing deterministic schema/output-mismatch slashing via `StakeSlashingAdapter.sol`.
4. **Tamper-Evident Audit Ledger (`AuditLedger`):** Each call is appended as one JSONL line containing `index`, `recorded_at`, `protocol`, `endpoint`, `agent_did`, `task_hash`, `output_hash`, `voucher`, `receipt`, `prev_record_hash`, and `record_hash` (chained from `GENESIS_RECORD_HASH = 0x00...00`).

---

## Verifying Ledgers with `amortia-audit`

### Offline Cryptographic Verification

Recomputes every `record_hash` in the chain, checks strict `prev_record_hash` linkage, recovers every client EIP-712 voucher signer, verifies every provider EIP-191 receipt signature, and confirms $\mathrm{receipt.output\_hash} = \mathrm{record.output\_hash}$ and $C_{\text{actual}} \le C_{\max}$:

```bash
amortia-audit verify /tmp/amortia_audit.jsonl
```

### Live On-Chain ERC-8004 Identity Verification

Pass `--rpc-url` to also verify every `did:erc8004` present in the ledger against the live Base L2 registry contract:

```bash
amortia-audit verify /tmp/amortia_audit.jsonl --rpc-url https://sepolia.base.org
```

### Programmatic Verification in Python

```python
from amortia import verify_audit_ledger

report = verify_audit_ledger("/tmp/amortia_audit.jsonl")
assert report.valid, f"Audit failed: {report.errors}"
print(f"Verified {report.verified_receipts}/{report.total_records} receipts")
print(f"Total metered: {report.total_metered_wei} wei across DIDs: {report.unique_dids}")
```

---

## Tamper Detection Guarantees

Any post-hoc modification to a JSONL audit ledger is immediately caught:

| Tampering Attempt | Detection Mechanism |
| :--- | :--- |
| Editing a response payload or `output_hash` | Provider EIP-191 receipt signature verification fails + `record_hash` mismatch |
| Inflating `actual_cost` beyond authorized cap | `actual_cost > voucher.max_call_cost` or signature failure |
| Deleting, reordering, or truncating middle rows | `index` discontinuity and `prev_record_hash` chain break |
| Spoofing a provider's `did:erc8004` | Live `--rpc-url` check against ERC-8004 registry `agents(agentId).owner` fails |

!!! tip "Compliance, Revocation & Audit Exports"
    Because `AuditLedger` writes standard newline-delimited JSON (`*.jsonl`), ledgers can be shipped directly to immutable WORM object storage (e.g., AWS S3 Object Lock, Cloudflare R2, or SIEM pipelines) for SOC 2, FINMA, and EU AI Act Art. 12 logging requirements. Note that halting an agent via a spend firewall or kill-switch prevents *new* vouchers from being signed, while already-signed unexpired vouchers remain valid until `expiry`—see [Pre-Authorization Headroom & Kill-Switch Settlement Semantics](l2-settlement.md#pre-authorization-headroom-kill-switch-settlement-semantics).

# Durable Storage & SSE Streaming

Production sidecars must survive container restarts without losing unsettled EIP-712 vouchers, and must meter real-time streaming responses without buffering entire LLM outputs in memory.

---

## 1. Durable Voucher Persistence (`AMORTIA_STORAGE_URL`)

`amortia.core.storage` implements a `VoucherStore` abstraction with three backends configured via `--storage-url` / `AMORTIA_STORAGE_URL`:

| Backend | URL Format | Best For | Notes |
| :--- | :--- | :--- | :--- |
| **In-Memory** | `memory://` *(default)* | Ephemeral dev, unit tests, zero-crypto firewalls | Fast `RLock`-protected dict; state resets on container restart. |
| **SQLite WAL** | `sqlite:///./data/vouchers.db` or `sqlite:////data/vouchers.db` | Single-replica Docker Compose & Pod sidecars | Zero extra dependencies; WAL mode for concurrent reads/writes; mount a persistent volume at `/data`. |
| **PostgreSQL** | `postgresql://user:pass@host:5432/amortia` | Multi-replica Kubernetes deployments (`HPA >= 2`) | Requires `pip install "amortia[postgres]"` (`psycopg[binary]>=3.2.0`); shares live channel state across replicas. |

### Safe `uint256` Serialization

Both SQLite and PostgreSQL schemas store wei / token balances (`cumulative_authorized`, `max_call_cost`, `cumulative_metered_wei`, `last_settled_wei`, `channel_id`) as `TEXT` columns rather than signed 64-bit integers. This prevents integer overflow when cumulative channel values exceed `2^63 - 1` (~9.22 ETH).

### Restart Recovery

On startup, `EconProxyState` automatically hydrates all persisted `ChannelLedgerRecord` rows from the configured store into memory, restoring exact `nonce`, `cumulative_metered_wei`, `last_settled_wei`, and latest signed vouchers so pending revenue is never lost during rolling deployments.

---

## 2. Server-Sent Events (SSE) Streaming Metering

Both MCP Streamable HTTP (`text/event-stream`) and A2A streaming (`message/stream`) return incremental SSE chunks rather than a single JSON body.

When `amortia-proxy` detects an upstream `text/event-stream` response:

1. **Pre-Authorization:** Validates the client's `X-PAYMENT` EIP-712 voucher headroom before opening the upstream stream.
2. **Real-Time Passthrough:** Yields each SSE chunk directly to the client as it arrives (zero full-response buffering latency).
3. **Live Token Metering:** Counts streamed output tokens/events incrementally as frames pass through the proxy.
4. **Finalization & Persistence:** Upon stream completion, calculates final `actual_cost_wei`, advances the pricing controller (`eip1559` or `amm`), updates Prometheus counters/histograms, and persists the updated `ChannelLedgerRecord` to `VoucherStore`.

!!! warning "Multi-Replica Kubernetes Deployments (`replicaCount > 1`)"
    In `v0.5.0`, `PostgresVoucherStore` uses atomic `ON CONFLICT (client, channel_id) DO UPDATE` persistence so rolling restarts and `POST /admin/settle` share durable channel state, while **live nonce checks and dynamic pricing controllers (`eip1559`, `amm`, `latency_pid`) run in-process inside each pod's `EconProxyState`**.

    When scaling `replicaCount > 1` or enabling Kubernetes HPA today:
    1. **Enable sticky / consistent-hash routing per channel/client** at your ingress or service mesh (e.g., Envoy `ring_hash` / NGINX `hash` on client IP or session header) so a single `(client, channel_id)` stream does not race concurrent nonces across two pods.
    2. **Pricing state locality:** Each pod tracks its own local queue utilization / p95 latency window—which is ideal for per-pod GPU sidecars, and converges naturally under balanced ingress traffic.
    3. **Active-active cross-pod locking:** If you require unpinned multi-writer writes to the exact same `(client, channel_id)` across replicas without sticky routing, wrap channel mutations in transactional row locking (`SELECT ... FOR UPDATE` in PostgreSQL) or run a single gateway writer per tenant shard.

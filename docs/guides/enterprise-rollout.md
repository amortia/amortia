# Enterprise Rollout: Shadow Mode, WORM Audit, Valkey HPA & `/authz`

Production engineering teams rarely turn on a blocking spend firewall on Day 1. This guide covers the four enterprise controls built into Amortia `v0.8.0` for zero-downtime, multi-replica, compliance-ready rollouts.

---

## 1. Safe Day-1 Rollout with `mode: shadow`

Set `mode: shadow` in `amortia.yaml` to evaluate every kill-switch, model allowlist, rate limit, and hourly/daily USD cap **without dropping live traffic**:

```yaml title="amortia.yaml"
mode: shadow  # Observe for 48 hours, then flip to 'enforce' (hot-reloaded with zero restart)
agents:
  prod-support-bot:
    max_spend_usd_per_hour: 15.0
    max_calls_per_minute: 120
    allowed_models: ["claude-sonnet-4*", "gemini-2.5-flash"]
```

When a rule *would* have triggered in `shadow` mode, Amortia admits the request (`200 OK`), increments the Prometheus `shadow_would_block` counter, and stamps three diagnostic headers:

```http
HTTP/1.1 200 OK
x-amortia-would-block: true
x-amortia-shadow-decision: BLOCK_MODEL_DENIED
x-amortia-shadow-reason: Model 'gpt-4o' is not in allowed_models for agent 'prod-support-bot'
```

When you are confident in your thresholds, change `mode: shadow` to `mode: enforce` on disk (or ConfigMap) — `LocalPolicyEngine` detects the file `mtime` change and hot-reloads automatically with zero pod restarts.

---

## 2. Multi-Replica Kubernetes HPA Spend Budgets (Valkey / Redis Lua)

In single-pod deployments, `amortia.yaml` spend counters live in memory. When you pass `--storage-url valkey://...` (or `redis://...`), Amortia automatically attaches **atomic Valkey/Redis Lua sliding-window counters** to `LocalPolicyEngine`:

```bash
amortia-proxy \
  --target https://api.openai.com/v1 \
  --storage-url valkey://valkey.amortia.svc.cluster.local:6379/0 \
  --policy-file /etc/amortia/amortia.yaml \
  --audit-sink "s3://finma-audit-vault/prod/?format=parquet&worm=compliance&retention_days=2555" \
  --audit-hash-only \
  --admin-token "$AMORTIA_ADMIN_TOKEN" \
  --host 0.0.0.0 --port 8080
```

- **Shared exact caps across $N$ replicas:** Pod A and Pod B sum the exact same 24h USD, 1h USD, 1h token, and 1m call windows in a single atomic Lua round-trip.
- **Survives pod restarts:** Rolling updates never reset an agent's hourly/daily spend window to `$0`.
- **Zero leaked capacity on `SIGTERM`:** During Kubernetes scale-down or rolling deploys, `GET /readyz` immediately flips to `503 Service Unavailable`, active Valkey AMM capacity leases release in `0 ms`, and buffered Parquet/S3 WORM segments flush cleanly before process exit.

---

## 3. GDPR / FADP Zero-PII Cryptographic Audit Trails (`--audit-hash-only`)

EU AI Act (Art. 12), Swiss FINMA, and SOC 2 auditors require tamper-evident proof of what agents ran and spent — while GDPR/FADP forbids dumping raw customer PII prompts into analytics buckets.

Enable `--audit-hash-only` (or `audit_hash_only: true` in `amortia.yaml`):

- **Stored in Parquet / S3 Object Lock (WORM) / GCS Bucket Lock:**
  - `task_hash` (`SHA-256` of canonical request) and `output_hash` (`SHA-256` of response/stream)
  - `prev_record_hash` → `record_hash` tamper-evident chain
  - Provider EIP-191 ECDSA signature (`MeteredReceipt`)
  - FinOps metadata: `agent_id`, `team`, `cost_center`, `model`, `input_tokens`, `output_tokens`, `cached_tokens`, `reasoning_tokens`, `cost_usd`, `hash_only: true`
- **Never stored:** Raw prompt text or LLM completion payloads.

Query spend directly with DuckDB / BigQuery / Snowflake, and verify integrity offline:

```bash
amortia-audit verify "s3://finma-audit-vault/prod/"
```

---

## 4. Universal Gateway Hook (`/authz` for Traefik, NGINX & Envoy)

Already running an enterprise ingress or API gateway? Keep your existing upstream routing and call `amortia-proxy`'s `GET/POST/HEAD /authz` endpoint as a lightweight policy & spend-firewall gate:

=== "Traefik ForwardAuth (Kubernetes)"
    ```yaml
    apiVersion: traefik.io/v1alpha1
    kind: Middleware
    metadata:
      name: amortia-firewall
    spec:
      forwardAuth:
        address: http://amortia-proxy.amortia.svc:8080/authz
        authResponseHeaders:
          - X-Amortia-Decision
          - X-Amortia-Agent-Id
          - X-Amortia-Remaining-Hour-Usd
          - X-Amortia-Would-Block
    ```

=== "NGINX `auth_request`"
    ```nginx
    location /api/agents/ {
        auth_request /_amortia_authz;
        auth_request_set $amortia_decision $upstream_http_x_amortia_decision;
        add_header X-Amortia-Decision $amortia_decision;
        proxy_pass http://agent_backend;
    }

    location = /_amortia_authz {
        internal;
        proxy_pass http://amortia-proxy:8080/authz;
        proxy_pass_request_body off;
        proxy_set_header Content-Length "";
        proxy_set_header X-Original-URI $request_uri;
    }
    ```

=== "Post-Call Usage Callback (`/authz/report`)"
    ```bash
    curl -X POST http://amortia-proxy:8080/authz/report \
      -H "Content-Type: application/json" \
      -d '{"agent_id":"claude-code-eng","actual_usd":0.042,"actual_tokens":1850}'
    ```

---

## 5. Locking Down `/admin/*` Endpoints

Set `AMORTIA_ADMIN_TOKEN` (CLI `--admin-token` or `admin_token_env` in `amortia.yaml`) in all non-local environments. Without a valid `Authorization: Bearer <token>` or `X-Amortia-Admin-Token: <token>`, `GET /admin/policy`, `POST /admin/policy/reload`, and `POST /admin/settle` return `401 Unauthorized`.

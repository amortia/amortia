---
description: "Deploy amortia-proxy with Docker and Docker Compose sidecars, pre-built GHCR multi-arch images, and automated amortia-proxy init scaffolding."
---

# Docker Images & Compose Sidecars

Amortia publishes official multi-architecture container images (`linux/amd64` and `linux/arm64` for Apple Silicon and AWS Graviton) to **GitHub Container Registry (GHCR)**.

---

## 1. Official Container Images

```bash
# Pinned release (recommended for production)
docker pull ghcr.io/amortia/amortia/amortia-proxy:1.0.0

# Latest release tag
docker pull ghcr.io/amortia/amortia/amortia-proxy:latest
```

### Multi-Stage `Dockerfile` Architecture

The repository `Dockerfile` defines three clean build targets built on `python:3.12-slim` with `uv`:

| Target | Image User / UID | Included Stack | Entrypoint |
| :--- | :--- | :--- | :--- |
| **`runtime`** *(published to GHCR)* | `econproxy` (`UID 10001`, non-root) | `amortia`, `amortia.core`, `amortia.proxy`, `amortia.router`, FastAPI, Uvicorn, Web3, OpenTelemetry OTLP exporter | `amortia-proxy` |
| **`examples`** | `econexample` (`UID 10002`, non-root) | Strictly unmodified upstream example MCP & A2A servers (`fastapi`, `uvicorn`, `httpx` only) | `uvicorn examples.mcp_tool_server.server:app` |
| **`dev`** | `root` | Full `runtime` + `examples` + `tests` + `pytest` / `ruff` | `amortia-proxy --help` |

Built-in container `HEALTHCHECK` probes `http://127.0.0.1:${AMORTIA_PORT:-8080}/healthz` every 15 seconds.

To build locally:

```bash
docker build --target runtime -t amortia-proxy:local .
```

---

## 2. Quickstart with `docker run`

=== "Base Sepolia (Live Testnet Preset)"

    `AMORTIA_NETWORK=base-sepolia` automatically wires `chainId=84532`, the verified Base Sepolia contracts, and `https://sepolia.base.org`:

    ```bash
    export AMORTIA_PROVIDER_KEY="0x<YOUR_PROVIDER_PRIVATE_KEY>"

    docker run --rm -p 8080:8080 \
      --add-host=host.docker.internal:host-gateway \
      -v "$(pwd)/data:/data" \
      -e AMORTIA_TARGET=http://host.docker.internal:8000 \
      -e AMORTIA_NETWORK=base-sepolia \
      -e AMORTIA_PRICING=eip1559 \
      -e AMORTIA_STORAGE_URL=sqlite:////data/vouchers.db \
      -e AMORTIA_SETTLEMENT_TOKEN=0x036CbD53842c5426634e7929541eC2318f3dCF7e \
      -e AMORTIA_PROVIDER_KEY="$AMORTIA_PROVIDER_KEY" \
      ghcr.io/amortia/amortia/amortia-proxy:1.0.0
    ```

=== "Offline Enterprise Budget Firewall (Zero Crypto)"

    Omit `AMORTIA_PROVIDER_KEY` and use `AMORTIA_NETWORK=anvil` for pure off-chain congestion pricing, budget caps, Prometheus `/metrics`, and `SHA-256` receipt auditing:

    ```bash
    docker run --rm -p 8080:8080 \
      --add-host=host.docker.internal:host-gateway \
      -e AMORTIA_TARGET=http://host.docker.internal:8000 \
      -e AMORTIA_NETWORK=anvil \
      -e AMORTIA_PRICING=eip1559 \
      -e AMORTIA_LOG_FORMAT=json \
      ghcr.io/amortia/amortia/amortia-proxy:1.0.0
    ```

Verify the running container:

```bash
curl -fsS http://127.0.0.1:8080/healthz | python3 -m json.tool
curl -fsS http://127.0.0.1:8080/.well-known/did.json | python3 -m json.tool
curl -fsS http://127.0.0.1:8080/econ/status | python3 -m json.tool
curl -fsS http://127.0.0.1:8080/metrics | head -n 20
```

---

## 3. Production Docker Compose Sidecar

The canonical sidecar template at `deploy/docker-compose.sidecar.yml` isolates your unmodified MCP/A2A container on a private Docker bridge network so clients **cannot bypass `amortia-proxy`**:

`amortia-proxy` publishes host port `8080`, while `your-agent` uses `expose: ["8000"]` on the private `econ-internal` bridge network (zero host port binding, zero payment bypass).

```yaml
services:
  your-agent:
    image: ghcr.io/your-org/your-mcp-or-a2a-server:latest
    expose:
      - "8000"            # Internal only — no host port binding
    networks:
      - econ-internal
    restart: unless-stopped

  amortia-proxy:
    image: ghcr.io/amortia/amortia/amortia-proxy:1.0.0
    ports:
      - "8080:8080"
    environment:
      AMORTIA_TARGET: "http://your-agent:8000"
      AMORTIA_NETWORK: "base-sepolia"
      AMORTIA_PRICING: "eip1559"
      AMORTIA_BASE_FEE_WEI: "100000000000000"
      AMORTIA_MAX_CAPACITY: "8.0"
      AMORTIA_EPOCH_CALLS: "4"
      AMORTIA_AGENT_ID: "1"
      AMORTIA_STORAGE_URL: "sqlite:////data/vouchers.db"
      AMORTIA_SETTLEMENT_TOKEN: "${AMORTIA_SETTLEMENT_TOKEN:-native}"
      AMORTIA_PROVIDER_KEY: "${AMORTIA_PROVIDER_KEY:?Set AMORTIA_PROVIDER_KEY before starting}"
    volumes:
      - amortia-proxy-data:/data
    depends_on:
      - your-agent
    networks:
      - econ-internal
    restart: unless-stopped
    read_only: true
    security_opt:
      - no-new-privileges:true

volumes:
  amortia-proxy-data:

networks:
  econ-internal:
    driver: bridge
```

Launch with:

```bash
export AMORTIA_PROVIDER_KEY="0x<YOUR_PROVIDER_PRIVATE_KEY>"
docker compose -f deploy/docker-compose.sidecar.yml up -d
```

---

## 4. One-Command Scaffolding (`amortia-proxy init`)

If you already have a running MCP/A2A server and want a generated Compose bundle with optional PostgreSQL and Base USDC defaults:

```bash
amortia-proxy init \
  --target http://host.docker.internal:8000 \
  --network base-sepolia \
  --asset usdc \
  --storage postgres \
  --out-dir ./my-amortia-sidecar
```

This creates `.env.amortia`, `docker-compose.amortia.yml` (including a `postgres:16-alpine` service when `--storage postgres` is selected), `verify_sidecar.sh`, and `README_SIDECAR.md`.

---

## 5. Container Hardening Checklist

!!! warning "Production Security Rules"
    - **Never publish upstream ports:** Use `expose: ["8000"]` (not `ports:`) on your upstream container so traffic must traverse `amortia-proxy`.
    - **Restrict `POST /admin/settle`:** Place Nginx, Traefik, or Cloudflare in front of `:8080` and block external access to `/admin/settle` so only your internal `amortia-settler` or cron scheduler can trigger on-chain broadcasts.
    - **Keep `read_only: true` + `no-new-privileges:true`:** Mount only `/data` as a writable volume for SQLite WAL files (`vouchers.db`, `vouchers.db-wal`, `vouchers.db-shm`).
    - **Inject `AMORTIA_PROVIDER_KEY` via secret manager or env file:** Never bake private keys into Dockerfiles or commit `.env.amortia` to Git.

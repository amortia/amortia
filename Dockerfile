# Multi-stage Dockerfile for `amortia-proxy` (non-invasive MCP/A2A dynamic-pricing sidecar)
# Uses `uv` (Astral) for fast parallel wheel resolution & installation.
#
# Targets:
#   - runtime  : slim non-root sidecar for `ghcr.io/amortia/amortia/amortia-proxy`
#   - examples : ultra-slim unmodified example MCP/A2A servers (`fastapi`, `uvicorn`, `httpx` only)
#   - dev      : full development & test stack (examples + tests + dev tools)

# ============================================================================
# Stage 1: Slim Production Sidecar (`amortia-proxy`)
# ============================================================================
FROM public.ecr.aws/docker/library/python:3.12-slim AS runtime

LABEL org.opencontainers.image.title="amortia-proxy" \
      org.opencontainers.image.description="Amortia: Non-invasive EIP-1559 / Virtual-AMM x402 dynamic pricing, W3C DID, and amortized EIP-712 payment-channel sidecar for unmodified MCP servers and A2A agents" \
      org.opencontainers.image.source="https://github.com/amortia/amortia" \
      org.opencontainers.image.licenses="Apache-2.0"

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    UV_NO_CACHE=1 \
    UV_SYSTEM_PYTHON=1 \
    AMORTIA_HOST=0.0.0.0 \
    AMORTIA_PORT=8080

WORKDIR /app

# Apply latest Debian security patches to base image packages (eliminates OS CVEs)
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

# Install minimal runtime + lightweight OpenTelemetry OTLP dependencies
RUN uv pip install --system --no-cache \
       "fastapi>=0.115.0" \
       "uvicorn[standard]>=0.30.0" \
       "httpx>=0.27.0" \
       "pydantic>=2.8.0" \
       "eth-account>=0.13.0" \
       "coincurve>=20.0.0" \
       "web3>=7.0.0" \
       "numpy>=2.0.0" \
       "pyyaml>=6.0.0" \
       "opentelemetry-api>=1.28.0" \
       "opentelemetry-sdk>=1.28.0" \
       "opentelemetry-exporter-otlp-proto-http>=1.28.0"

COPY pyproject.toml README.md LICENSE ./
COPY packages/amortia ./packages/amortia

RUN uv pip install --system --no-cache --no-deps . \
    && rm -f /usr/local/bin/uv

# Run as unprivileged user
RUN useradd --create-home --uid 10001 amortia \
    && chown -R amortia:amortia /app
USER amortia

EXPOSE 8080

HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
    CMD python -c "import os, urllib.request; port=os.environ.get('AMORTIA_PORT') or os.environ.get('ECON_PORT') or '8080'; urllib.request.urlopen(f'http://127.0.0.1:{port}/healthz', timeout=2)" || exit 1

ENTRYPOINT ["amortia-proxy"]

# ============================================================================
# Stage 2: Ultra-Slim Unmodified Example MCP & A2A Servers
# ============================================================================
FROM public.ecr.aws/docker/library/python:3.12-slim AS examples

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    UV_NO_CACHE=1 \
    UV_SYSTEM_PYTHON=1

WORKDIR /app

# Example upstream servers are strictly unmodified — only FastAPI, Uvicorn, and HTTPX
RUN uv pip install --system --no-cache \
       "fastapi>=0.115.0" \
       "uvicorn[standard]>=0.30.0" \
       "httpx>=0.27.0"

COPY examples ./examples

RUN useradd --create-home --uid 10002 econexample \
    && chown -R econexample:econexample /app
USER econexample

EXPOSE 8000 8001

CMD ["uvicorn", "examples.mcp_tool_server.server:app", "--host", "0.0.0.0", "--port", "8000"]

# ============================================================================
# Stage 3: Full Development & Test Stack
# ============================================================================
FROM runtime AS dev

USER root
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

COPY examples ./examples
COPY tests ./tests

RUN uv pip install --system --no-cache -e ".[dev]"

EXPOSE 8000 8001 8080 8081

ENTRYPOINT []
CMD ["amortia-proxy", "--help"]

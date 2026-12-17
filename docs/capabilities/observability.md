---
description: "Monitor AI agent spend, blocked calls, and p95 latency with Amortia's Prometheus /metrics, Grafana dashboards, Helm PrometheusRule, OpenTelemetry, and MLflow 3."
---

# Prometheus, Grafana & MLflow 3 Observability

Amortia exposes standard open-source observability primitives out of the box—so you plug it directly into your existing SRE and GenAI monitoring stack instead of adopting a proprietary dashboard.

---

## 1. Native Prometheus Endpoint (`GET /metrics`)

`amortia.proxy.metrics.ProxyMetricsRegistry` renders zero-dependency OpenMetrics text output at `GET /metrics`:

| Metric | Type | Labels | Description |
| :--- | :--- | :--- | :--- |
| `amortia_proxy_requests_total` | Counter | `path`, `method`, `status_code`, `result` | Total paid and HTTP `402` challenge requests handled |
| `amortia_proxy_metered_wei_total` | Counter | `pricing_mode`, `settlement_token` | Cumulative metered base units billed |
| `amortia_proxy_output_tokens_total` | Counter | `path` | Cumulative metered output tokens across JSON & SSE |
| `amortia_proxy_overhead_ms` | Histogram | `le` (`1..500 ms`) | Sidecar signature verification & receipt-signing overhead |
| `amortia_proxy_upstream_latency_ms` | Histogram | `le` (`10..10000 ms`) | Upstream MCP/A2A execution latency |
| `amortia_proxy_settlements_total` | Counter | `status` | Total Base L2 `settleBatch` attempts by outcome |
| `amortia_proxy_settlement_gas_used_total` | Counter | — | Cumulative L2 gas consumed by batch settlement |
| `amortia_proxy_unit_price_wei` | Gauge | `pricing_mode`, `settlement_token` | Live dynamic unit price |
| `amortia_proxy_utilization` | Gauge | `pricing_mode`, `settlement_token` | Calls observed in the current pricing epoch |
| `amortia_proxy_epoch` | Gauge | `pricing_mode`, `settlement_token` | Current EIP-1559 epoch index |
| `amortia_proxy_active_channels` | Gauge | — | Number of active cumulative payment channels |
| `amortia_proxy_total_metered_wei` | Gauge | — | Total metered amount across active channels |
| `amortia_proxy_total_settled_wei` | Gauge | — | Total settled amount across active channels |
| `amortia_proxy_unsettled_wei` | Gauge | — | Unsettled cumulative balance awaiting Base L2 flush |
| `amortia_proxy_spend_usd_total` | Counter | `agent_id`, `model`, `upstream` | Cumulative LLM & tool spend in USD |
| `amortia_proxy_failovers_total` | Counter | `from_upstream`, `to_upstream` | Total automatic multi-upstream failovers (JSON & pre-first-byte streaming) |
| `amortia_proxy_in_flight_units` | Gauge | `pricing_mode`, `settlement_token` | Active in-flight capacity slots reserved in `VirtualAMMPool` |
| `amortia_proxy_draining` | Gauge | — | Graceful `SIGTERM` draining state (`1` = draining, `0` = ready) |

---

## 2. Auto-Provisioned Prometheus & Grafana 11 Stack

Launch the pre-configured Prometheus + Grafana 11 stack scraping your local `amortia-proxy` (`:8080`) with zero login and the auto-provisioned 10-panel **Amortia AI Gateway & Spend Firewall** dashboard:

```bash
docker compose -f deploy/grafana/docker-compose.yml up -d
```

- **Grafana Dashboard (auto-loaded):** `http://localhost:3000/d/amortia-gateway-v1/amortia-ai-gateway-spend-firewall` (`deploy/grafana/amortia-overview.json`)
- **Prometheus:** `http://localhost:9099` *(configurable via `PROMETHEUS_PORT` / `GRAFANA_PORT`)*

### Kubernetes Scraping & `PrometheusRule` Alerts

The Helm chart (`charts/amortia-proxy`) adds `prometheus.io/scrape: "true"`, `prometheus.io/path: "/metrics"`, and `prometheus.io/port: "8080"` pod annotations by default, and includes optional Prometheus Operator CRDs:

- `ServiceMonitor`: `--set observability.serviceMonitor.enabled=true`
- `PrometheusRule` (5 built-in alerts: `AmortiaBudgetBlocksSpike`, `AmortiaShadowWouldBlockSpike`, `AmortiaUpstreamFailoverActive`, `AmortiaProxyHighOverheadLatency`, `AmortiaReplicaStuckDraining`): `--set observability.prometheusRule.enabled=true`

---

## 3. OpenTelemetry & MLflow 3 GenAI Tracing

Install the observability extras (`pip install "amortia[observability,mlflow]"`)—already pre-installed in the official Docker image—and point `amortia-proxy` at any MLflow 3.6+ server or OTLP/HTTP collector (Grafana Tempo, Jaeger, Langfuse, Datadog):

```bash
amortia-proxy \
  --target http://127.0.0.1:8000 \
  --mlflow-tracking-uri http://127.0.0.1:5001 \
  --mlflow-experiment amortia-prod \
  --log-format json
```

Or target a generic OTLP/HTTP endpoint directly:

```bash
export AMORTIA_OTLP_ENDPOINT="http://otel-collector.monitoring.svc.cluster.local:4318/v1/traces"
export AMORTIA_LOG_FORMAT="json"
```

Each traced request preserves W3C `traceparent` context propagation and annotates spans with `pricing_mode`, `unit_price_wei`, `metered_units`, `output_tokens`, `actual_cost_wei`, `channel_id`, `output_hash`, and `upstream_ms`.

See `examples/06_mlflow_observability/` for a complete Docker Compose stack with MLflow 3 UI on `:5001`.

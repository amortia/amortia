"""Zero-dependency Prometheus / OpenMetrics text-format exporter for amortia.proxy.

Exposes counters, gauges, and latency histograms at `GET /metrics` so Prometheus,
Grafana, Datadog Agent, and Kubernetes Prometheus Operator can scrape live pricing,
overhead, channel accumulation, and Layer-2 settlement telemetry with zero lock-in.
"""

from __future__ import annotations

import threading
from collections import defaultdict
from typing import Any

OVERHEAD_BUCKETS_MS = (1.0, 2.5, 5.0, 10.0, 25.0, 50.0, 100.0, 250.0, 500.0)
UPSTREAM_BUCKETS_MS = (10.0, 25.0, 50.0, 100.0, 250.0, 500.0, 1000.0, 2500.0, 5000.0, 10000.0)


def _escape_label(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _fmt_labels(labels: dict[str, Any]) -> str:
    if not labels:
        return ""
    inner = ",".join(f'{k}="{_escape_label(v)}"' for k, v in labels.items())
    return "{" + inner + "}"


class _Histogram:
    def __init__(self, buckets: tuple[float, ...]) -> None:
        self.buckets = buckets
        self.counts = [0] * (len(buckets) + 1)  # last slot is +Inf
        self.total_sum = 0.0
        self.total_count = 0

    def observe(self, value: float) -> None:
        v = max(0.0, float(value))
        self.total_sum += v
        self.total_count += 1
        for i, upper in enumerate(self.buckets):
            if v <= upper:
                self.counts[i] += 1
        self.counts[-1] += 1

    def render(self, name: str, help_text: str) -> list[str]:
        lines = [f"# HELP {name} {help_text}", f"# TYPE {name} histogram"]
        for i, upper in enumerate(self.buckets):
            lines.append(f'{name}_bucket{{le="{upper:g}"}} {self.counts[i]}')
        lines.append(f'{name}_bucket{{le="+Inf"}} {self.counts[-1]}')
        lines.append(f"{name}_sum {self.total_sum:.6f}")
        lines.append(f"{name}_count {self.total_count}")
        return lines


class ProxyMetricsRegistry:
    """Thread-safe Prometheus metrics collector attached to an EconProxyState."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._requests: dict[tuple[str, str, str, str], int] = defaultdict(int)
        self._metered_wei: dict[tuple[str, str], int] = defaultdict(int)
        self._spend_usd: dict[tuple[str, str, str], float] = defaultdict(float)
        self._failovers: dict[tuple[str, str], int] = defaultdict(int)
        self._output_tokens: dict[str, int] = defaultdict(int)
        self._settlements: dict[str, int] = defaultdict(int)
        self._settlement_gas_total: int = 0
        self._overhead_ms = _Histogram(OVERHEAD_BUCKETS_MS)
        self._upstream_ms = _Histogram(UPSTREAM_BUCKETS_MS)

    def record_request(self, path: str, method: str, status_code: int, result: str) -> None:
        key = (path, method or "unknown", str(status_code), result)
        with self._lock:
            self._requests[key] += 1

    def record_spend_usd(
        self,
        *,
        agent_id: str,
        model: str,
        upstream: str,
        usd: float,
    ) -> None:
        if usd <= 0.0:
            return
        key = (agent_id or "default", model or "unknown", upstream or "default")
        with self._lock:
            self._spend_usd[key] += float(usd)

    def record_failover(self, *, from_upstream: str, to_upstream: str) -> None:
        key = (from_upstream or "primary", to_upstream or "fallback")
        with self._lock:
            self._failovers[key] += 1

    def record_paid_call(
        self,
        *,
        path: str,
        pricing_mode: str,
        settlement_token: str,
        actual_cost_wei: int,
        output_tokens: int,
        overhead_ms: float,
        upstream_ms: float,
    ) -> None:
        with self._lock:
            self._metered_wei[(pricing_mode, settlement_token)] += max(0, int(actual_cost_wei))
            self._output_tokens[path] += max(0, int(output_tokens))
            self._overhead_ms.observe(overhead_ms)
            self._upstream_ms.observe(upstream_ms)

    def record_settlement(self, *, status: str, gas_used: int = 0) -> None:
        with self._lock:
            self._settlements[status] += 1
            self._settlement_gas_total += max(0, int(gas_used))

    def render_prometheus(self, state: Any) -> str:
        """Render all proxy counters, histograms, and live state gauges in OpenMetrics text format."""
        lines: list[str] = []
        with self._lock:
            lines.append("# HELP amortia_proxy_requests_total Total paid/challenge JSON-RPC requests handled.")
            lines.append("# TYPE amortia_proxy_requests_total counter")
            for (path, method, code, result), count in sorted(self._requests.items()):
                lbl = _fmt_labels(
                    {"path": path, "method": method, "status_code": code, "result": result}
                )
                lines.append(f"amortia_proxy_requests_total{lbl} {count}")

            lines.append("# HELP amortia_proxy_metered_wei_total Cumulative metered base units billed.")
            lines.append("# TYPE amortia_proxy_metered_wei_total counter")
            for (mode, token), amount in sorted(self._metered_wei.items()):
                lbl = _fmt_labels({"pricing_mode": mode, "settlement_token": token})
                lines.append(f"amortia_proxy_metered_wei_total{lbl} {amount}")

            lines.append("# HELP amortia_proxy_output_tokens_total Cumulative metered output tokens.")
            lines.append("# TYPE amortia_proxy_output_tokens_total counter")
            for path, tokens in sorted(self._output_tokens.items()):
                lines.append(f'amortia_proxy_output_tokens_total{{{f"path={chr(34)}{_escape_label(path)}{chr(34)}"}}} {tokens}')

            lines.extend(
                self._overhead_ms.render(
                    "amortia_proxy_overhead_ms",
                    "Sidecar verification and receipt-signing overhead in milliseconds.",
                )
            )
            lines.extend(
                self._upstream_ms.render(
                    "amortia_proxy_upstream_latency_ms",
                    "Upstream MCP/A2A execution latency in milliseconds.",
                )
            )

            lines.append("# HELP amortia_proxy_settlements_total Total L2 batch settlement attempts by status.")
            lines.append("# TYPE amortia_proxy_settlements_total counter")
            for status, count in sorted(self._settlements.items()):
                lines.append(f'amortia_proxy_settlements_total{{status="{_escape_label(status)}"}} {count}')

            lines.append("# HELP amortia_proxy_settlement_gas_used_total Cumulative L2 gas used by settleBatch.")
            lines.append("# TYPE amortia_proxy_settlement_gas_used_total counter")
            lines.append(f"amortia_proxy_settlement_gas_used_total {self._settlement_gas_total}")

            lines.append("# HELP amortia_proxy_spend_usd_total Cumulative LLM/tool spend in USD by agent, model, and upstream.")
            lines.append("# TYPE amortia_proxy_spend_usd_total counter")
            for (agent_id, model, upstream), usd in sorted(self._spend_usd.items()):
                lbl = _fmt_labels({"agent_id": agent_id, "model": model, "upstream": upstream})
                lines.append(f"amortia_proxy_spend_usd_total{lbl} {usd:.6f}")

            lines.append("# HELP amortia_proxy_failovers_total Total automatic multi-upstream failovers.")
            lines.append("# TYPE amortia_proxy_failovers_total counter")
            for (src, dst), count in sorted(self._failovers.items()):
                lbl = _fmt_labels({"from_upstream": src, "to_upstream": dst})
                lines.append(f"amortia_proxy_failovers_total{lbl} {count}")

        # Live gauges read directly from EconProxyState
        mode = state.pricing_mode
        token = state.settlement_token or "native"
        total_metered = sum(c.cumulative_metered_wei for c in state.channels.values())
        total_settled = sum(c.last_settled_wei for c in state.channels.values())
        unsettled = max(0, total_metered - total_settled)
        lbl_mode = _fmt_labels({"pricing_mode": mode, "settlement_token": token})

        lines.extend(
            [
                "# HELP amortia_proxy_unit_price_wei Current dynamic unit price in base units.",
                "# TYPE amortia_proxy_unit_price_wei gauge",
                f"amortia_proxy_unit_price_wei{lbl_mode} {state.current_unit_price_wei()}",
                "# HELP amortia_proxy_utilization Calls observed in the current pricing epoch.",
                "# TYPE amortia_proxy_utilization gauge",
                f"amortia_proxy_utilization{lbl_mode} {float(state.calls_in_current_epoch)}",
                "# HELP amortia_proxy_epoch Current EIP-1559 epoch index.",
                "# TYPE amortia_proxy_epoch gauge",
                f"amortia_proxy_epoch{lbl_mode} {state.eip1559.epoch}",
                "# HELP amortia_proxy_active_channels Number of active cumulative payment channels.",
                "# TYPE amortia_proxy_active_channels gauge",
                f"amortia_proxy_active_channels {len(state.channels)}",
                "# HELP amortia_proxy_total_metered_wei Cumulative metered amount across active channels.",
                "# TYPE amortia_proxy_total_metered_wei gauge",
                f"amortia_proxy_total_metered_wei {total_metered}",
                "# HELP amortia_proxy_total_settled_wei Cumulative settled amount across active channels.",
                "# TYPE amortia_proxy_total_settled_wei gauge",
                f"amortia_proxy_total_settled_wei {total_settled}",
                "# HELP amortia_proxy_unsettled_wei Unsettled cumulative balance awaiting Base L2 settleBatch.",
                "# TYPE amortia_proxy_unsettled_wei gauge",
                f"amortia_proxy_unsettled_wei {unsettled}",
                "# HELP amortia_proxy_draining Whether this proxy replica is in graceful SIGTERM draining mode (1=draining, 0=ready).",
                "# TYPE amortia_proxy_draining gauge",
                f"amortia_proxy_draining {1 if getattr(state, 'draining', False) else 0}",
            ]
        )
        if hasattr(state, "pricing_engine") and hasattr(state.pricing_engine, "in_flight_units"):
            lines.extend(
                [
                    "# HELP amortia_proxy_in_flight_units Active in-flight capacity slots reserved in VirtualAMMPool.",
                    "# TYPE amortia_proxy_in_flight_units gauge",
                    f"amortia_proxy_in_flight_units{lbl_mode} {float(state.pricing_engine.in_flight_units)}",
                ]
            )
        return "\n".join(lines) + "\n"

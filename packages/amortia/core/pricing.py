# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Julius Lhamo Landes (Amortia)
"""Composable Pricing Engine abstractions shared by ``amortia.proxy`` and ``amortia.router``.

Separates **how the base unit price evolves** (``PricingEngine``) from **what is measured per call**
(``amortia.core.metering.MeteringSchedule``), so providers can freely compose e.g.:
  - ``fixed`` + ``per_tool`` (predictable per-tool API pricing)
  - ``tiered`` + ``per_call`` (freemium quota + volume discounts OR progressive anti-abuse brackets)
  - ``eip1559`` + ``token_asymmetric`` (congestion-adaptive 4x output-weighted LLM token billing)
  - ``amm`` + ``per_tool`` (convex capacity-barrier pricing across heterogeneous tools)
"""

from __future__ import annotations

import asyncio
import heapq
import json
import time
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

import numpy as np

from amortia.core.schemas import PricingMode


@runtime_checkable
class PricingEngine(Protocol):
    """Protocol implemented by every Amortia base unit-price engine."""

    mode: PricingMode

    def quote_unit_price(
        self,
        *,
        token_usd_price: float = 1.0,
        client_id: str | None = None,
    ) -> float:
        """Return the current base unit price (in base units / wei or USD-scaled units)."""
        ...

    def record_usage(
        self,
        *,
        units_used: float,
        observed_latency_s: float = 0.0,
        client_id: str | None = None,
    ) -> None:
        """Update internal engine state after a completed metered call."""
        ...

    def metadata(self, *, client_id: str | None = None) -> dict[str, Any]:
        """Return engine-specific telemetry exposed in x402 quotes and /econ/status."""
        ...


@dataclass
class FixedPricingEngine:
    """Constant predictable unit price with zero congestion drift."""

    base_fee: float
    total_calls: int = 0
    mode: PricingMode = field(default="fixed", init=False)

    def __post_init__(self) -> None:
        if self.base_fee < 0:
            raise ValueError("base_fee must be non-negative")

    def quote_unit_price(
        self,
        *,
        token_usd_price: float = 1.0,
        client_id: str | None = None,
    ) -> float:
        return self.base_fee * token_usd_price

    def record_usage(
        self,
        *,
        units_used: float,
        observed_latency_s: float = 0.0,
        client_id: str | None = None,
    ) -> None:
        self.total_calls += 1

    def metadata(self, *, client_id: str | None = None) -> dict[str, Any]:
        return {
            "pricing_mode": self.mode,
            "base_fee": self.base_fee,
            "total_calls": self.total_calls,
        }


@dataclass(frozen=True)
class PriceTier:
    """Single graduated pricing bracket.

    ``up_to_calls=100`` covers calls 1..100 (inclusive). ``up_to_calls=None`` is the open-ended
    top bracket covering all calls beyond the previous tier.
    """

    up_to_calls: int | None
    unit_price: float

    def __post_init__(self) -> None:
        if self.up_to_calls is not None and self.up_to_calls <= 0:
            raise ValueError("up_to_calls must be a positive integer or None")
        if self.unit_price < 0:
            raise ValueError("unit_price must be non-negative")


def parse_price_tiers(spec: str | list[dict[str, Any]] | list[PriceTier]) -> list[PriceTier]:
    """Parse tiered pricing brackets from a compact CLI string or JSON list.

    Accepted formats:
      - Compact string: ``"100:0,1000:50000000000000,*:20000000000000"``
      - JSON string: ``'[{"up_to": 100, "price": 0}, {"up_to": null, "price": 50000}]'``
      - Python list of ``PriceTier`` or ``dict`` objects.
    """
    if isinstance(spec, list):
        out: list[PriceTier] = []
        for item in spec:
            if isinstance(item, PriceTier):
                out.append(item)
            elif isinstance(item, dict):
                raw_up = item.get("up_to", item.get("up_to_calls"))
                up_to = None if raw_up in (None, "*", "inf", "") else int(raw_up)
                price = float(item.get("price", item.get("unit_price", 0)))
                out.append(PriceTier(up_to_calls=up_to, unit_price=price))
            else:
                raise TypeError(f"Unsupported tier entry: {item!r}")
        return _validate_tiers(out)

    text = spec.strip()
    if not text:
        raise ValueError("Tier specification cannot be empty")
    if text.startswith("["):
        return parse_price_tiers(json.loads(text))

    parsed: list[PriceTier] = []
    for chunk in text.split(","):
        part = chunk.strip()
        if not part:
            continue
        if ":" not in part:
            raise ValueError(f"Invalid tier bracket {part!r}; expected '<up_to>:<price>' or '*:<price>'")
        lhs, rhs = part.split(":", 1)
        lhs = lhs.strip()
        up_to = None if lhs in ("*", "inf", "unlimited", "null", "None") else int(lhs)
        parsed.append(PriceTier(up_to_calls=up_to, unit_price=float(rhs.strip())))
    return _validate_tiers(parsed)


def _validate_tiers(tiers: list[PriceTier]) -> list[PriceTier]:
    if not tiers:
        raise ValueError("TieredPricingEngine requires at least one PriceTier")
    prev_limit = 0
    seen_open = False
    for idx, t in enumerate(tiers):
        if seen_open:
            raise ValueError("Open-ended tier (up_to_calls=None) must be the final bracket")
        if t.up_to_calls is None:
            seen_open = True
        else:
            if t.up_to_calls <= prev_limit:
                raise ValueError(
                    f"Tier {idx} up_to_calls={t.up_to_calls} must be strictly greater than {prev_limit}"
                )
            prev_limit = t.up_to_calls
    return tiers


class TieredPricingEngine:
    """Graduated volume-discount, freemium-quota, or progressive anti-abuse tier engine.

    Supports both ``scope="per_client"`` (each client wallet gets its own free quota / bracket
    progression) and ``scope="global"`` (shared server-wide call volume brackets).
    """

    mode: PricingMode = "tiered"

    def __init__(
        self,
        tiers: list[PriceTier] | str | list[dict[str, Any]],
        *,
        scope: Literal["per_client", "global"] = "per_client",
    ) -> None:
        self.tiers: list[PriceTier] = parse_price_tiers(tiers)
        if scope not in ("per_client", "global"):
            raise ValueError(f"Unsupported tier scope {scope!r}; choose 'per_client' or 'global'")
        self.scope: Literal["per_client", "global"] = scope
        self.global_calls: int = 0
        self.client_calls: dict[str, int] = defaultdict(int)

    def _call_count(self, client_id: str | None) -> int:
        if self.scope == "global" or not client_id:
            return self.global_calls
        return self.client_calls[client_id.lower()]

    def current_tier(self, client_id: str | None = None) -> tuple[int, PriceTier]:
        """Return ``(tier_index, PriceTier)`` that applies to the *next* call."""
        next_call_num = self._call_count(client_id) + 1
        for idx, tier in enumerate(self.tiers):
            if tier.up_to_calls is None or next_call_num <= tier.up_to_calls:
                return idx, tier
        return len(self.tiers) - 1, self.tiers[-1]

    def quote_unit_price(
        self,
        *,
        token_usd_price: float = 1.0,
        client_id: str | None = None,
    ) -> float:
        _, tier = self.current_tier(client_id)
        return tier.unit_price * token_usd_price

    def record_usage(
        self,
        *,
        units_used: float,
        observed_latency_s: float = 0.0,
        client_id: str | None = None,
    ) -> None:
        self.global_calls += 1
        if client_id:
            self.client_calls[client_id.lower()] += 1

    def metadata(self, *, client_id: str | None = None) -> dict[str, Any]:
        tier_idx, tier = self.current_tier(client_id)
        return {
            "pricing_mode": self.mode,
            "tier_scope": self.scope,
            "active_tier_index": tier_idx,
            "active_tier_up_to": tier.up_to_calls,
            "calls_observed": self._call_count(client_id),
            "tiers": [
                {"up_to": t.up_to_calls, "unit_price": t.unit_price}
                for t in self.tiers
            ],
        }


@dataclass
class EIP1559Controller:
    """EIP-1559-style epoch congestion controller for an MCP/A2A provider."""

    base_fee: float
    target_utilization: float
    max_capacity: float
    step_delta: float = 0.125
    min_fee: float = 1e-6
    epoch: int = 0
    allow_unstable_delta: bool = False
    mode: PricingMode = field(default="eip1559", init=False)

    def __post_init__(self) -> None:
        if not (0.0 < self.target_utilization <= self.max_capacity):
            raise ValueError("target_utilization must lie in (0, max_capacity]")
        max_delta = 1.0 if self.allow_unstable_delta else 0.25
        if not (0.0 < self.step_delta <= max_delta):
            raise ValueError(f"step_delta must lie in (0, {max_delta}]")
        self.base_fee = max(self.base_fee, self.min_fee)

    def step_epoch(self, observed_utilization: float) -> float:
        """Advance one epoch and update the base fee from observed utilization."""
        clamped_u = max(0.0, min(observed_utilization, self.max_capacity))
        delta_ratio = (clamped_u - self.target_utilization) / self.target_utilization
        updated = self.base_fee * (1.0 + self.step_delta * delta_ratio)
        self.base_fee = max(self.min_fee, updated)
        self.epoch += 1
        return self.base_fee

    def quote_usd(self, token_usd_price: float = 1.0) -> float:
        """Return unit price in USD (set token_usd_price != 1.0 for volatile-token mode)."""
        return self.base_fee * token_usd_price

    def quote_unit_price(
        self,
        *,
        token_usd_price: float = 1.0,
        client_id: str | None = None,
    ) -> float:
        return self.quote_usd(token_usd_price)

    def record_usage(
        self,
        *,
        units_used: float,
        observed_latency_s: float = 0.0,
        client_id: str | None = None,
    ) -> None:
        # Epoch stepping is coordinated by EconProxyState.epoch_calls_window
        return None

    def metadata(self, *, client_id: str | None = None) -> dict[str, Any]:
        return {
            "pricing_mode": self.mode,
            "base_fee": self.base_fee,
            "epoch": self.epoch,
            "target_utilization": self.target_utilization,
            "max_capacity": self.max_capacity,
        }


@dataclass
class VirtualAMMPool:
    """Constant-product virtual AMM bonding curve for scarce provider capacity slots.

    Maintains invariant ``V * R = k`` where ``R`` is remaining capacity in the pool
    and ``V`` is the virtual stablecoin reserve.

    Implements **Proposition 1 (Little's-Law Implicit Concurrency Sensing)** from
    Amortia Technical Note #09: when each admitted request enters :meth:`hold_capacity`
    (or :meth:`acquire_capacity`) on arrival and exits on completion, ``R(t) = R_0 - N(t)``
    tracks live in-flight concurrency ``N(t) = lambda * E[S]`` with zero epoch lag,
    giving instantaneous spot price ``p(t) = p_0 * (R_0 / (R_0 - N(t)))^2``.
    """

    capacity_reserve: float
    virtual_usd_reserve: float
    initial_capacity: float | None = None
    min_reserve_fraction: float = 0.05
    mode: PricingMode = field(default="amm", init=False)
    in_flight_units: float = field(default=0.0, init=False)
    _invariant_k: float = field(default=0.0, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.capacity_reserve <= 0 or self.virtual_usd_reserve <= 0:
            raise ValueError("Reserves must be strictly positive")
        if not (0.0 < self.min_reserve_fraction < 1.0):
            raise ValueError("min_reserve_fraction must lie in (0, 1)")
        if self.initial_capacity is None:
            self.initial_capacity = self.capacity_reserve
        self._invariant_k = self.capacity_reserve * self.virtual_usd_reserve

    @property
    def invariant_k(self) -> float:
        return self._invariant_k

    @property
    def min_reserve(self) -> float:
        base_r = self.initial_capacity or self.capacity_reserve
        return max(1e-6, base_r * self.min_reserve_fraction)

    @property
    def marginal_price(self) -> float:
        """Instantaneous spot price V / R per unit capacity."""
        return self.virtual_usd_reserve / self.capacity_reserve

    def _sync_reserves_from_in_flight(self) -> None:
        """Recompute exact closed-form (R, V) along V * R = k from ``in_flight_units``."""
        base_r = self.initial_capacity or self.capacity_reserve
        new_r = min(base_r, max(self.min_reserve, base_r - self.in_flight_units))
        self.capacity_reserve = new_r
        self.virtual_usd_reserve = self._invariant_k / new_r

    def set_external_in_flight(self, units: float) -> float:
        """Synchronize pool reserves from a cluster-wide shared coordinator (e.g. Redis/Valkey).

        Returns the resulting instantaneous marginal spot price ``V / R``.
        """
        self.in_flight_units = max(0.0, float(units))
        self._sync_reserves_from_in_flight()
        return self.marginal_price

    def quote_cost(self, units: float, token_usd_price: float = 1.0) -> float:
        """Return exact USD cost to purchase `units` of capacity along V * R = k."""
        if units <= 0:
            raise ValueError("units must be positive")
        if units >= self.capacity_reserve:
            raise ValueError("Requested units exceed remaining capacity reserve")
        delta_v = (self.virtual_usd_reserve * units) / (self.capacity_reserve - units)
        return delta_v * token_usd_price

    def reserve_capacity(self, units: float, token_usd_price: float = 1.0) -> float:
        """Consume `units` of capacity and return charged USD cost."""
        cost_usd = self.quote_cost(units, token_usd_price=token_usd_price)
        delta_v = cost_usd / token_usd_price
        self.capacity_reserve -= units
        self.virtual_usd_reserve += delta_v
        self.in_flight_units = max(0.0, (self.initial_capacity or self.capacity_reserve) - self.capacity_reserve)
        return cost_usd

    def replenish(self, units: float) -> None:
        """Release completed capacity back into the pool along the constant-product curve."""
        if units <= 0:
            return
        max_r = self.initial_capacity or (self.capacity_reserve + units)
        new_r = min(max_r, self.capacity_reserve + units)
        self.virtual_usd_reserve = self._invariant_k / new_r
        self.capacity_reserve = new_r
        self.in_flight_units = max(0.0, max_r - self.capacity_reserve)

    @contextmanager
    def hold_capacity(self, units: float = 1.0) -> Iterator[float]:
        """Reserve ``units`` on entry and replenish on exit (even on exception).

        Yields the live spot marginal price immediately after reservation. Safe under
        arbitrary concurrency and saturation: if ``in_flight_units`` exceeds ``R_0``,
        ``capacity_reserve`` clamps cleanly at ``min_reserve`` and stays saturated
        until ``in_flight_units`` drops back below ``R_0 - min_reserve``.
        """
        if units <= 0:
            raise ValueError("units must be positive")
        self.in_flight_units += units
        self._sync_reserves_from_in_flight()
        try:
            yield self.marginal_price
        finally:
            self.in_flight_units = max(0.0, self.in_flight_units - units)
            self._sync_reserves_from_in_flight()

    @asynccontextmanager
    async def acquire_capacity(self, units: float = 1.0) -> AsyncIterator[float]:
        """Async variant of :meth:`hold_capacity` for coroutine-based request handlers."""
        with self.hold_capacity(units) as spot_price:
            yield spot_price

    def quote_unit_price(
        self,
        *,
        token_usd_price: float = 1.0,
        client_id: str | None = None,
    ) -> float:
        return self.marginal_price * token_usd_price

    def record_usage(
        self,
        *,
        units_used: float,
        observed_latency_s: float = 0.0,
        client_id: str | None = None,
    ) -> None:
        # In-flight capacity is reserved on entry and replenished on exit via
        # hold_capacity() / acquire_capacity() in EconProxyState (TN-09 Prop. 1).
        return None

    def metadata(self, *, client_id: str | None = None) -> dict[str, Any]:
        base_r = self.initial_capacity or self.capacity_reserve
        util = max(0.0, min(1.0, (base_r - self.capacity_reserve) / base_r)) if base_r > 0 else 0.0
        return {
            "pricing_mode": self.mode,
            "marginal_price": self.marginal_price,
            "capacity_reserve": self.capacity_reserve,
            "initial_capacity": base_r,
            "in_flight_units": self.in_flight_units,
            "utilization_ratio": round(util, 6),
            "virtual_usd_reserve": self.virtual_usd_reserve,
        }


@dataclass
class LatencyPIDController:
    """Tail-latency velocity-form log-price PI/PID SLA controller.

    Solves heavy-tailed LLM / RAG / reasoning congestion where call-count EIP-1559 is blind:
    one 10-second reasoning prompt saturates GPU queues far more than 20 fast lookups.

    Implements the control-theoretic design proved in Amortia Technical Note #05:
      1. **Velocity-Form Log-Price PI (default ``ki=0.0``):** Because multiplicative updates
         ``p_{t+1} = p_t * (1 + u_t)`` already embed an integrator in log-price space
         (``ln p_{t+1} - ln p_t ≈ u_t``), setting ``ki=0`` with ``kp, kd > 0`` avoids the
         multiplicative double-integrator (``-180°`` phase lag) sawtooth trap while preserving
         zero steady-state tracking error.
      2. **Fixed-Cadence Epoch Sampling & Zero-Traffic Idle Decay:** When ``epoch_seconds > 0``
         (or when driven externally via :meth:`step_epoch`), completions are buffered per wall-clock
         epoch and empty epochs smoothly decay ``base_fee`` by ``idle_decay_frac``, eliminating
         the per-call zero-traffic freeze deadlock even when arrivals drop to zero.
      3. **Configurable SLA Headroom (``headroom_ratio``):** Optionally controls around
         ``L_ctrl = headroom_ratio * target_latency_ms`` (e.g. ``0.75`` for 25% burst headroom).
    """

    base_fee: float
    target_latency_ms: float = 250.0
    kp: float = 0.14
    ki: float = 0.0
    kd: float = 0.28
    window_size: int = 20
    latency_quantile: float = 0.95
    min_fee: float | None = None
    max_fee: float | None = None
    max_step_fraction: float = 0.25
    integral_clamp: float = 4.0
    epoch_seconds: float = 0.0
    idle_decay_frac: float = 0.15
    headroom_ratio: float = 1.0
    min_epoch_samples: int = 8
    clock: Callable[[], float] = field(default=time.monotonic, repr=False)
    mode: PricingMode = field(default="latency_pid", init=False)
    _samples_ms: deque[float] = field(init=False, repr=False)
    _epoch_samples_ms: list[float] = field(default_factory=list, init=False, repr=False)
    _integral: float = field(default=0.0, init=False, repr=False)
    _prev_error: float = field(default=0.0, init=False, repr=False)
    _last_tail_ms: float = field(default=0.0, init=False, repr=False)
    _updates: int = field(default=0, init=False, repr=False)
    _last_epoch_ts: float = field(default=0.0, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.base_fee <= 0:
            raise ValueError("base_fee must be strictly positive")
        if self.target_latency_ms <= 0:
            raise ValueError("target_latency_ms must be strictly positive")
        if not (0.0 < self.latency_quantile <= 1.0):
            raise ValueError("latency_quantile must lie in (0, 1]")
        if not (0.0 < self.max_step_fraction <= 0.5):
            raise ValueError("max_step_fraction must lie in (0, 0.5]")
        if self.epoch_seconds < 0.0:
            raise ValueError("epoch_seconds must be non-negative")
        if not (0.0 <= self.idle_decay_frac < 1.0):
            raise ValueError("idle_decay_frac must lie in [0, 1)")
        if not (0.1 <= self.headroom_ratio <= 1.0):
            raise ValueError("headroom_ratio must lie in [0.1, 1.0]")
        if self.min_fee is None:
            self.min_fee = max(1.0, self.base_fee * 0.1)
        if self.max_fee is None:
            self.max_fee = self.base_fee * 25.0
        if self.max_fee < self.min_fee:
            raise ValueError("max_fee must be >= min_fee")
        self.base_fee = max(self.min_fee, min(self.max_fee, self.base_fee))
        self._samples_ms = deque(maxlen=max(2, self.window_size))
        self._epoch_samples_ms = []
        self._last_epoch_ts = float(self.clock())

    @property
    def control_target_ms(self) -> float:
        """Effective internal latency setpoint ``L_ctrl = headroom_ratio * target_latency_ms``."""
        return self.target_latency_ms * self.headroom_ratio

    @property
    def tail_latency_ms(self) -> float:
        if not self._samples_ms:
            return 0.0
        return float(np.quantile(np.asarray(self._samples_ms, dtype=float), self.latency_quantile))

    def _apply_control_step(self, tail_ms: float) -> float:
        self._last_tail_ms = tail_ms
        ctrl_target = self.control_target_ms
        error = (tail_ms - ctrl_target) / ctrl_target
        if self.ki != 0.0:
            self._integral = max(
                -self.integral_clamp,
                min(self.integral_clamp, self._integral + error),
            )
        else:
            self._integral = 0.0
        derivative = (error - self._prev_error) if self._updates > 0 else 0.0
        self._prev_error = error
        self._updates += 1

        raw_u = self.kp * error + self.ki * self._integral + self.kd * derivative
        clamped_u = max(-self.max_step_fraction, min(self.max_step_fraction, raw_u))
        lo = float(self.min_fee if self.min_fee is not None else 1.0)
        hi = float(self.max_fee if self.max_fee is not None else self.base_fee * 25.0)
        self.base_fee = max(lo, min(hi, self.base_fee * (1.0 + clamped_u)))
        return self.base_fee

    def _apply_idle_decay(self, n_idle_epochs: int = 1) -> float:
        if n_idle_epochs <= 0:
            return self.base_fee
        self._samples_ms.clear()
        self._epoch_samples_ms.clear()
        self._prev_error = -0.5
        decay = (1.0 - self.idle_decay_frac) ** n_idle_epochs
        self._integral *= decay
        self._last_tail_ms = 0.0
        lo = float(self.min_fee if self.min_fee is not None else 1.0)
        self.base_fee = max(lo, self.base_fee * decay)
        return self.base_fee

    def step_epoch(self) -> float:
        """Advance one fixed-cadence control epoch with zero-traffic idle decay.

        If no completions were observed since the previous epoch, clears stale window
        samples and decays ``base_fee`` by ``idle_decay_frac`` so the controller can
        never suffer a zero-traffic freeze.
        """
        if not self._epoch_samples_ms:
            return self._apply_idle_decay(1)
        buf = (
            self._epoch_samples_ms
            if len(self._epoch_samples_ms) >= self.min_epoch_samples
            else list(self._samples_ms)
        )
        tail_ms = float(np.quantile(np.asarray(buf, dtype=float), self.latency_quantile))
        self._epoch_samples_ms.clear()
        return self._apply_control_step(tail_ms)

    def _advance_wall_clock_epochs(self) -> None:
        if self.epoch_seconds <= 0.0:
            return
        now = float(self.clock())
        elapsed = now - self._last_epoch_ts
        if elapsed < self.epoch_seconds:
            return
        n_epochs = int(elapsed // self.epoch_seconds)
        self._last_epoch_ts += n_epochs * self.epoch_seconds
        if self._epoch_samples_ms:
            self.step_epoch()
            n_epochs -= 1
        if n_epochs > 0:
            self._apply_idle_decay(n_epochs)

    def observe_latency(self, observed_latency_ms: float) -> float:
        """Record an upstream execution latency (ms) and return the updated unit price."""
        lat_ms = max(0.0, float(observed_latency_ms))
        self._samples_ms.append(lat_ms)
        self._epoch_samples_ms.append(lat_ms)
        if self.epoch_seconds > 0.0:
            self._advance_wall_clock_epochs()
            return self.base_fee
        self._epoch_samples_ms.clear()
        return self._apply_control_step(self.tail_latency_ms)

    def quote_unit_price(
        self,
        *,
        token_usd_price: float = 1.0,
        client_id: str | None = None,
    ) -> float:
        if self.epoch_seconds > 0.0:
            self._advance_wall_clock_epochs()
        return self.base_fee * token_usd_price

    def record_usage(
        self,
        *,
        units_used: float,
        observed_latency_s: float = 0.0,
        client_id: str | None = None,
    ) -> None:
        self.observe_latency(observed_latency_s * 1000.0)

    def metadata(self, *, client_id: str | None = None) -> dict[str, Any]:
        if self.epoch_seconds > 0.0:
            self._advance_wall_clock_epochs()
        return {
            "pricing_mode": self.mode,
            "base_fee": round(self.base_fee, 4),
            "target_latency_ms": self.target_latency_ms,
            "control_target_ms": round(self.control_target_ms, 3),
            "headroom_ratio": self.headroom_ratio,
            "tail_latency_ms": round(self._last_tail_ms, 3),
            "latency_quantile": self.latency_quantile,
            "samples": len(self._samples_ms),
            "epoch_seconds": self.epoch_seconds,
            "idle_decay_frac": self.idle_decay_frac,
            "epoch_updates": self._updates,
            "integral": round(self._integral, 4),
            "kp": self.kp,
            "ki": self.ki,
            "kd": self.kd,
        }


@dataclass(frozen=True)
class PriorityLane:
    """Explicit SLA priority lane backed by an EIP-1559 base fee + additive priority tip."""

    name: str
    tip_multiplier: float  # tip_wei = round(base_fee * tip_multiplier)
    rank: int  # Lower rank = higher scheduling priority (0 = urgent, 1 = standard, 2 = economy)

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("PriorityLane name cannot be empty")
        if self.tip_multiplier < 0:
            raise ValueError("tip_multiplier must be non-negative")


DEFAULT_PRIORITY_LANES: dict[str, PriorityLane] = {
    "urgent": PriorityLane(name="urgent", tip_multiplier=1.0, rank=0),
    "standard": PriorityLane(name="standard", tip_multiplier=0.25, rank=1),
    "economy": PriorityLane(name="economy", tip_multiplier=0.0, rank=2),
}


def parse_priority_lanes(
    spec: str | dict[str, Any] | list[PriorityLane] | None,
) -> dict[str, PriorityLane]:
    """Parse priority lane tip multipliers from CLI string ``'economy=0,standard=0.25,urgent=1.0'`` or JSON."""
    if spec is None:
        return dict(DEFAULT_PRIORITY_LANES)
    if isinstance(spec, list):
        return {lane.name.lower(): lane for lane in spec}
    if isinstance(spec, dict):
        # Assign ranks in descending tip_multiplier order (highest tip = rank 0 = highest priority)
        pairs: list[tuple[str, float]] = []
        for k, v in spec.items():
            name = str(k).strip().lower()
            if isinstance(v, PriorityLane):
                pairs.append((name, v.tip_multiplier))
            elif isinstance(v, dict):
                pairs.append((name, float(v.get("tip_multiplier", v.get("tip", 0.0)))))
            else:
                pairs.append((name, float(v)))
        pairs.sort(key=lambda item: -item[1])
        return {
            name: PriorityLane(name=name, tip_multiplier=mult, rank=idx)
            for idx, (name, mult) in enumerate(pairs)
        }

    text = spec.strip()
    if not text:
        return dict(DEFAULT_PRIORITY_LANES)
    if text.startswith("{"):
        return parse_priority_lanes(json.loads(text))

    raw: dict[str, float] = {}
    for chunk in text.split(","):
        part = chunk.strip()
        if not part:
            continue
        sep = "=" if "=" in part else ":"
        if sep not in part:
            raise ValueError(f"Invalid priority lane entry {part!r}; expected '<lane>=<tip_multiplier>'")
        k, v = part.split(sep, 1)
        raw[k.strip().lower()] = float(v.strip())
    return parse_priority_lanes(raw)


class AsyncPriorityGate:
    """Priority-ordered async concurrency gate so higher-tip lanes jump ahead when saturated."""

    def __init__(self, max_concurrent: int) -> None:
        self.max_concurrent = max(1, int(max_concurrent))
        self._in_flight = 0
        self._seq = 0
        self._waiters: list[tuple[int, int, int, asyncio.Future[None]]] = []

    @asynccontextmanager
    async def acquire(self, *, rank: int, tip_wei: int = 0) -> AsyncIterator[None]:
        if self._in_flight < self.max_concurrent and not self._waiters:
            self._in_flight += 1
        else:
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[None] = loop.create_future()
            self._seq += 1
            # Min-heap: lowest rank first, then highest tip (-tip_wei), then FIFO arrival seq
            heapq.heappush(self._waiters, (rank, -int(tip_wei), self._seq, fut))
            try:
                await fut
            except BaseException:
                if not fut.done():
                    fut.cancel()
                raise
        try:
            yield
        finally:
            while self._waiters:
                _, _, _, nxt = heapq.heappop(self._waiters)
                if not nxt.done():
                    nxt.set_result(None)
                    break
            else:
                self._in_flight = max(0, self._in_flight - 1)


class PriorityLaneController:
    """EIP-1559 base fee + explicit SLA priority lanes (`economy`, `standard`, `urgent`).

    Activates `min_tip_wei` in x402 quotes and lets latency-sensitive agents pay a priority
    tip to jump ahead of queued lower-priority requests when upstream concurrency saturates.
    """

    mode: PricingMode = "priority_lanes"

    def __init__(
        self,
        base_controller: EIP1559Controller,
        *,
        lanes: dict[str, PriorityLane] | str | None = None,
        default_lane: str = "standard",
    ) -> None:
        self.base_controller = base_controller
        self.lanes: dict[str, PriorityLane] = (
            dict(lanes) if isinstance(lanes, dict) else parse_priority_lanes(lanes)
        )
        if not self.lanes:
            self.lanes = dict(DEFAULT_PRIORITY_LANES)
        eff_default = default_lane.strip().lower()
        self.default_lane = eff_default if eff_default in self.lanes else next(iter(self.lanes))

    def resolve_lane(self, lane_name: str | None = None) -> PriorityLane:
        key = (lane_name or self.default_lane).strip().lower()
        return self.lanes.get(key, self.lanes[self.default_lane])

    def quote_lane(
        self,
        lane_name: str | None = None,
        *,
        token_usd_price: float = 1.0,
    ) -> tuple[float, float, PriorityLane]:
        """Return ``(base_unit_price, min_tip_price, PriorityLane)`` for a lane."""
        lane = self.resolve_lane(lane_name)
        base = self.base_controller.quote_usd(token_usd_price)
        tip = base * lane.tip_multiplier
        return base, tip, lane

    def quote_unit_price(
        self,
        *,
        token_usd_price: float = 1.0,
        client_id: str | None = None,
        priority_lane: str | None = None,
    ) -> float:
        base, tip, _ = self.quote_lane(priority_lane, token_usd_price=token_usd_price)
        return base + tip

    def record_usage(
        self,
        *,
        units_used: float,
        observed_latency_s: float = 0.0,
        client_id: str | None = None,
    ) -> None:
        return None

    def metadata(
        self,
        *,
        client_id: str | None = None,
        token_usd_price: float = 1.0,
    ) -> dict[str, Any]:
        base = self.base_controller.quote_usd(token_usd_price)
        base_int = max(1, round(base)) if base > 0 else 0
        lane_table: dict[str, dict[str, Any]] = {}
        for name, lane in sorted(self.lanes.items(), key=lambda kv: kv[1].rank):
            tip_int = max(0, round(base * lane.tip_multiplier))
            lane_table[name] = {
                "rank": lane.rank,
                "tip_multiplier": lane.tip_multiplier,
                "min_tip_wei": tip_int,
                "total_unit_price_wei": base_int + tip_int,
            }
        return {
            "pricing_mode": self.mode,
            "default_lane": self.default_lane,
            "base_fee_wei": base_int,
            "epoch": self.base_controller.epoch,
            "lanes": lane_table,
        }


def default_tiers_for_base_fee(base_fee: float) -> list[PriceTier]:
    """Sensible default graduated volume-discount schedule when ``--pricing tiered`` is used without ``--tiers``."""
    return [
        PriceTier(up_to_calls=10, unit_price=float(base_fee)),
        PriceTier(up_to_calls=100, unit_price=float(base_fee) * 0.75),
        PriceTier(up_to_calls=None, unit_price=float(base_fee) * 0.50),
    ]

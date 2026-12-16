# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Julius Lhamo Landes (Amortia)
"""Composable Metering Schedules (orthogonal to ``PricingEngine``).

Defines *what* is measured per MCP/A2A call and how usage maps to billable units & cost:
  - ``legacy_output``: default 10-output-token unit blocks (100% backwards-compatible)
  - ``per_call``: exact 1.0 unit per call regardless of response length
  - ``per_tool``: per-MCP-tool / per-A2A-skill fixed overrides or weight multipliers
  - ``token_asymmetric``: distinct weights for ``input_tokens``, ``output_tokens`` (default 4x),
    and ``cached_tokens`` (default 0.25x), auto-extracting OpenAI/Anthropic/vLLM/MCP ``usage``
    dicts with deterministic fallback estimation.

Tool weights and fixed per-tool overrides compose cleanly with ANY metering mode and ANY
``PricingEngine`` (``fixed``, ``tiered``, ``eip1559``, ``amm``).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from amortia.core.schemas import MeteringMode

# Default reference LLM upstream pricing table: model_prefix -> (input_usd_per_1M, output_usd_per_1M)
# Supports longest-prefix matching (e.g. "claude-sonnet-4-5-20260101" -> "claude-sonnet-4").
# Cached input tokens are automatically discounted (default 0.25x input rate).
DEFAULT_MODEL_RATES_USD_PER_1M: dict[str, tuple[float, float]] = {
    # OpenAI (Chat Completions, Responses & Reasoning)
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "gpt-4.1-nano": (0.10, 0.40),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1": (2.00, 8.00),
    "gpt-5-mini": (0.25, 2.00),
    "gpt-5": (1.25, 10.00),
    "o3-mini": (1.10, 4.40),
    "o3": (2.00, 8.00),
    "o4-mini": (1.10, 4.40),
    # Anthropic Claude (3.5 / 3.7 / 4.x)
    "claude-3-5-haiku": (0.80, 4.00),
    "claude-3-5-sonnet": (3.00, 15.00),
    "claude-3-7-sonnet": (3.00, 15.00),
    "claude-haiku-4": (0.80, 4.00),
    "claude-sonnet-4": (3.00, 15.00),
    "claude-opus-4": (15.00, 75.00),
    # Google Gemini (2.0 / 2.5 / 3.x)
    "gemini-2.0-flash": (0.10, 0.40),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.5-pro": (1.25, 10.00),
    "gemini-3-flash": (0.25, 1.50),
    "gemini-3-pro": (2.00, 12.00),
    # DeepSeek (V3 / R1)
    "deepseek-chat": (0.27, 1.10),
    "deepseek-v3": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
    "deepseek-r1": (0.55, 2.19),
    # Moonshot / Kimi
    "kimi-k2": (0.60, 2.50),
    "kimi-k2.5": (0.60, 2.50),
    "kimi-k3": (0.80, 3.00),
    "moonshot-v1": (0.60, 2.00),
    # Qwen / xAI / Meta open weights
    "qwen3": (0.30, 1.20),
    "qwen2.5": (0.20, 0.60),
    "grok-3-mini": (0.30, 0.50),
    "grok-3": (3.00, 15.00),
    "llama-3.3-70b": (0.40, 0.80),
    # Embeddings (input tokens billed; output = 0)
    "text-embedding-3-small": (0.02, 0.0),
    "text-embedding-3-large": (0.13, 0.0),
    "text-embedding-ada-002": (0.10, 0.0),
    "gemini-embedding-001": (0.15, 0.0),
    "voyage-3-large": (0.18, 0.0),
    "voyage-3-lite": (0.02, 0.0),
    "voyage-3": (0.06, 0.0),
    "nomic-embed-text": (0.01, 0.0),
    "bge-": (0.01, 0.0),
    # Audio & Image token-billed models
    "gpt-image-1": (5.00, 40.00),
    "gpt-4o-transcribe": (2.50, 10.00),
    "gpt-4o-mini-transcribe": (1.25, 5.00),
    "gpt-4o-mini-tts": (0.60, 12.00),
}

# Reference unit pricing for media endpoints when token usage is absent
DEFAULT_IMAGE_RATES_USD: dict[str, float] = {
    "gpt-image-1": 0.04,
    "dall-e-3": 0.04,
    "dall-e-2": 0.02,
}
DEFAULT_TTS_USD_PER_1M_CHARS: dict[str, float] = {
    "tts-1-hd": 30.0,
    "tts-1": 15.0,
    "gpt-4o-mini-tts": 15.0,
}
DEFAULT_STT_USD_PER_MIN: dict[str, float] = {
    "whisper-1": 0.006,
    "gpt-4o-transcribe": 0.006,
    "gpt-4o-mini-transcribe": 0.003,
}


@dataclass(frozen=True)
class UsageBreakdown:
    """Normalized token/call usage extracted from an MCP, A2A, OpenAI, Anthropic, or Gemini call."""

    input_tokens: int
    output_tokens: int
    cached_tokens: int = 0
    explicit_usage: bool = False
    reasoning_tokens: int = 0


@dataclass(frozen=True)
class OutcomeEvaluation:
    """Objective SLA / delivery check result for ``outcome`` conditional billing."""

    passed: bool
    reason: str
    http_status: int
    observed_latency_ms: float


def evaluate_outcome(
    *,
    http_status: int,
    resp_json: dict[str, Any] | None,
    observed_latency_ms: float = 0.0,
    deadline_ms: float | None = None,
    required_keys: tuple[str, ...] | list[str] = (),
) -> OutcomeEvaluation:
    """Evaluate objective delivery conditions: 2xx HTTP, no JSON-RPC error, SLA deadline, required schema keys."""
    if not (200 <= int(http_status) < 300):
        return OutcomeEvaluation(
            passed=False,
            reason=f"upstream_http_{int(http_status)}",
            http_status=int(http_status),
            observed_latency_ms=observed_latency_ms,
        )
    if isinstance(resp_json, dict) and resp_json.get("error") is not None:
        return OutcomeEvaluation(
            passed=False,
            reason="jsonrpc_error",
            http_status=int(http_status),
            observed_latency_ms=observed_latency_ms,
        )
    if deadline_ms is not None and observed_latency_ms > deadline_ms:
        return OutcomeEvaluation(
            passed=False,
            reason="sla_deadline_exceeded",
            http_status=int(http_status),
            observed_latency_ms=observed_latency_ms,
        )
    if required_keys:
        result = resp_json.get("result") if isinstance(resp_json, dict) else None
        if not isinstance(result, dict):
            return OutcomeEvaluation(
                passed=False,
                reason="schema_missing_result_object",
                http_status=int(http_status),
                observed_latency_ms=observed_latency_ms,
            )
        missing = [k for k in required_keys if k not in result]
        if missing:
            return OutcomeEvaluation(
                passed=False,
                reason=f"schema_missing_keys:{','.join(missing)}",
                http_status=int(http_status),
                observed_latency_ms=observed_latency_ms,
            )
    return OutcomeEvaluation(
        passed=True,
        reason="ok",
        http_status=int(http_status),
        observed_latency_ms=observed_latency_ms,
    )


@dataclass(frozen=True)
class MeteredCallCost:
    """Computed billing breakdown for one completed MCP/A2A request."""

    metering_mode: MeteringMode
    tool_name: str
    effective_unit_price_wei: int
    billable_units: float
    raw_cost_wei: int
    actual_cost_wei: int
    usage: UsageBreakdown
    tool_multiplier: float = 1.0
    upstream_cost_wei: int | None = None
    outcome: OutcomeEvaluation | None = None


def extract_upstream_cost_wei(
    *,
    upstream_headers: Mapping[str, str] | None,
    resp_json: dict[str, Any] | None,
    usage: UsageBreakdown,
    usd_to_wei_rate: float = 1_000_000.0,
    model_rates_usd_per_1m: Mapping[str, tuple[float, float]] | None = None,
) -> int | None:
    """Extract actual upstream execution cost in base units for ``cost_plus`` metering.

    Resolution order:
      1. ``X-Upstream-Cost-Wei`` response header (exact integer base units)
      2. ``X-Upstream-Cost-Usd`` response header (converted via ``usd_to_wei_rate``, default 1e6 = USDC micro-units)
      3. Response JSON ``upstream_cost_wei`` / ``cost_wei`` or ``upstream_cost_usd`` / ``cost_usd`` / ``total_cost_usd``
      4. Built-in / custom ``model`` + token ``usage`` rate lookup (OpenAI / Anthropic / Gemini / LiteLLM style)
    """
    if upstream_headers:
        lower_hdrs = {k.lower(): v for k, v in upstream_headers.items()}
        if "x-upstream-cost-wei" in lower_hdrs:
            try:
                return max(0, int(float(lower_hdrs["x-upstream-cost-wei"].strip())))
            except ValueError:
                pass
        if "x-upstream-cost-usd" in lower_hdrs:
            try:
                usd = max(0.0, float(lower_hdrs["x-upstream-cost-usd"].strip()))
                return max(0, round(usd * usd_to_wei_rate))
            except ValueError:
                pass

    resp = resp_json or {}
    result = resp.get("result")
    blocks: list[dict[str, Any]] = []
    if isinstance(result, dict):
        for key in ("meta", "metadata", "usage"):
            blk = result.get(key)
            if isinstance(blk, dict):
                blocks.append(blk)
        blocks.append(result)
    blocks.append(resp)

    for blk in blocks:
        for k in ("upstream_cost_wei", "cost_wei"):
            if k in blk and blk[k] is not None:
                return max(0, int(float(blk[k])))
        for k in ("upstream_cost_usd", "cost_usd", "total_cost_usd"):
            if k in blk and blk[k] is not None:
                return max(0, round(max(0.0, float(blk[k])) * usd_to_wei_rate))

    # Fallback: model + token usage lookup
    model_name: str | None = None
    for blk in blocks:
        if isinstance(blk.get("model"), str) and blk["model"].strip():
            model_name = blk["model"].strip().lower()
            break
    if model_name and (usage.input_tokens > 0 or usage.output_tokens > 0):
        rates = dict(DEFAULT_MODEL_RATES_USD_PER_1M)
        if model_rates_usd_per_1m:
            rates.update({k.lower(): v for k, v in model_rates_usd_per_1m.items()})
        matched: tuple[float, float] | None = rates.get(model_name)
        if matched is None:
            # Longest prefix match (e.g. "gpt-4o-mini-2026-01" -> "gpt-4o-mini")
            for prefix in sorted(rates.keys(), key=len, reverse=True):
                if model_name.startswith(prefix):
                    matched = rates[prefix]
                    break
        if matched is not None:
            in_rate, out_rate = matched
            uncached_in = max(0, usage.input_tokens - usage.cached_tokens)
            effective_in_tokens = uncached_in + usage.cached_tokens * 0.25
            usd = (effective_in_tokens * in_rate + usage.output_tokens * out_rate) / 1_000_000.0
            return max(0, round(usd * usd_to_wei_rate))

    return None


def parse_tool_map(spec: str | dict[str, Any] | None, *, as_int: bool = False) -> dict[str, Any]:
    """Parse per-tool mappings from JSON or ``toolA=1.5,toolB=10`` CLI/env strings."""
    if spec is None:
        return {}
    if isinstance(spec, dict):
        return {str(k).strip(): (int(v) if as_int else float(v)) for k, v in spec.items() if str(k).strip()}

    text = spec.strip()
    if not text:
        return {}
    if text.startswith("{"):
        return parse_tool_map(json.loads(text), as_int=as_int)

    out: dict[str, Any] = {}
    for chunk in text.split(","):
        part = chunk.strip()
        if not part:
            continue
        sep = "=" if "=" in part else ":"
        if sep not in part:
            raise ValueError(f"Invalid tool mapping {part!r}; expected '<tool>=<value>'")
        k, v = part.split(sep, 1)
        key = k.strip()
        if not key:
            raise ValueError(f"Empty tool name in mapping {part!r}")
        out[key] = int(v.strip()) if as_int else float(v.strip())
    return out


def _estimate_tokens_from_obj(obj: Any) -> int:
    if obj is None:
        return 1
    if isinstance(obj, str):
        text = obj
    else:
        text = json.dumps(obj, sort_keys=True, separators=(",", ":"))
    # Deterministic ~4 chars/token heuristic matching OpenAI/tiktoken averages
    return max(1, (len(text) + 3) // 4)


def extract_usage(
    req_body: dict[str, Any] | None,
    resp_json: dict[str, Any] | None,
    *,
    estimate_if_missing: bool = False,
) -> UsageBreakdown:
    """Extract normalized ``(input_tokens, output_tokens, cached_tokens, reasoning_tokens)`` across providers.

    Supports MCP (``result.meta``, ``result.usage``), A2A (``result.metadata``),
    OpenAI Chat/Responses (``prompt_tokens``, ``completion_tokens``, ``prompt_tokens_details.cached_tokens``,
    ``completion_tokens_details.reasoning_tokens``), DeepSeek (``prompt_cache_hit_tokens``),
    Anthropic (``input_tokens``, ``output_tokens``, ``cache_read_input_tokens``, ``cache_creation_input_tokens``),
    and Google Gemini (``usageMetadata.promptTokenCount``, ``candidatesTokenCount``,
    ``cachedContentTokenCount``, ``thoughtsTokenCount``).
    """
    resp = resp_json or {}
    result = resp.get("result")
    candidate_blocks: list[dict[str, Any]] = []
    if isinstance(result, dict):
        for key in ("usage", "meta", "metadata", "usageMetadata"):
            blk = result.get(key)
            if isinstance(blk, dict):
                candidate_blocks.append(blk)
    for top_key in ("usage", "usageMetadata"):
        top_blk = resp.get(top_key)
        if isinstance(top_blk, dict):
            candidate_blocks.append(top_blk)

    in_tok: int | None = None
    out_tok: int | None = None
    cached_tok: int = 0
    reasoning_tok: int = 0
    explicit = False

    for blk in candidate_blocks:
        if out_tok is None:
            for k in ("output_tokens", "completion_tokens"):
                if k in blk and blk[k] is not None:
                    out_tok = max(0, int(blk[k]))
                    explicit = True
                    break
            if out_tok is None and "candidatesTokenCount" in blk and blk["candidatesTokenCount"] is not None:
                cand_tok = max(0, int(blk["candidatesTokenCount"]))
                thoughts_tok = max(0, int(blk.get("thoughtsTokenCount") or 0))
                # Gemini bills thoughtsTokenCount as output tokens separately from candidatesTokenCount
                out_tok = cand_tok + thoughts_tok
                reasoning_tok = max(reasoning_tok, thoughts_tok)
                explicit = True
        if in_tok is None:
            for k in ("input_tokens", "prompt_tokens", "promptTokenCount"):
                if k in blk and blk[k] is not None:
                    in_tok = max(0, int(blk[k]))
                    explicit = True
                    break
        # OpenAI /v1/embeddings returns prompt_tokens + total_tokens (with no completion_tokens -> 0 output)
        if (
            in_tok is not None
            and out_tok is None
            and "total_tokens" in blk
            and blk["total_tokens"] is not None
            and int(blk["total_tokens"]) == in_tok
        ):
            out_tok = 0

        for k in ("cached_tokens", "cache_read_input_tokens", "prompt_cache_hit_tokens", "cachedContentTokenCount"):
            if k in blk and blk[k] is not None:
                cached_tok = max(cached_tok, int(blk[k]))
        for details_key in ("prompt_tokens_details", "input_tokens_details"):
            details = blk.get(details_key)
            if isinstance(details, dict) and details.get("cached_tokens") is not None:
                cached_tok = max(cached_tok, int(details["cached_tokens"]))
        for out_details_key in ("completion_tokens_details", "output_tokens_details"):
            out_details = blk.get(out_details_key)
            if isinstance(out_details, dict) and out_details.get("reasoning_tokens") is not None:
                reasoning_tok = max(reasoning_tok, int(out_details["reasoning_tokens"]))
        if blk.get("thoughtsTokenCount") is not None:
            reasoning_tok = max(reasoning_tok, int(blk["thoughtsTokenCount"]))

    if estimate_if_missing:
        if in_tok is None:
            params = (req_body or {}).get("params")
            in_tok = _estimate_tokens_from_obj(params if params is not None else req_body)
        if out_tok is None:
            out_tok = _estimate_tokens_from_obj(result if result is not None else resp)
    else:
        if in_tok is None:
            in_tok = 0
        if out_tok is None:
            out_tok = 10  # Legacy default block = 1 unit

    cached_tok = min(cached_tok, in_tok)
    return UsageBreakdown(
        input_tokens=in_tok,
        output_tokens=out_tok,
        cached_tokens=cached_tok,
        explicit_usage=explicit,
        reasoning_tokens=reasoning_tok,
    )


@dataclass
class MeteringSchedule:
    """Orthogonal metering specification translating usage + tool weights into billable cost."""

    mode: MeteringMode = "legacy_output"
    tool_multipliers: dict[str, float] = field(default_factory=dict)
    tool_fixed_prices: dict[str, int] = field(default_factory=dict)
    input_token_weight: float = 1.0
    output_token_weight: float = 4.0
    cached_token_weight: float = 0.25
    tokens_per_unit: int = 1000
    cost_plus_margin: float = 0.20
    usd_to_wei_rate: float = 1_000_000.0  # 1 USD = 1,000,000 USDC micro-units by default
    cost_plus_floor_wei: int = 0
    model_rates_usd_per_1m: dict[str, tuple[float, float]] = field(default_factory=dict)
    outcome_deadline_ms: float | None = None
    outcome_failure_floor_wei: int = 0
    outcome_required_keys: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.mode not in (
            "legacy_output",
            "per_call",
            "per_tool",
            "token_asymmetric",
            "cost_plus",
            "outcome",
        ):
            raise ValueError(f"Unsupported metering mode: {self.mode!r}")
        if self.tokens_per_unit <= 0:
            raise ValueError("tokens_per_unit must be positive")
        if self.cost_plus_margin < 0:
            raise ValueError("cost_plus_margin must be non-negative")
        if self.usd_to_wei_rate <= 0:
            raise ValueError("usd_to_wei_rate must be positive")
        if self.cost_plus_floor_wei < 0:
            raise ValueError("cost_plus_floor_wei must be non-negative")
        if self.outcome_failure_floor_wei < 0:
            raise ValueError("outcome_failure_floor_wei must be non-negative")
        if self.outcome_deadline_ms is not None and self.outcome_deadline_ms <= 0:
            raise ValueError("outcome_deadline_ms must be strictly positive")
        if self.input_token_weight < 0 or self.output_token_weight < 0 or self.cached_token_weight < 0:
            raise ValueError("token weights must be non-negative")
        for tool, mult in self.tool_multipliers.items():
            if mult < 0:
                raise ValueError(f"Negative tool multiplier for {tool!r}: {mult}")
        for tool, price in self.tool_fixed_prices.items():
            if price < 0:
                raise ValueError(f"Negative fixed price for {tool!r}: {price}")

    def tool_multiplier(self, tool_name: str) -> float:
        if not tool_name:
            return 1.0
        return float(self.tool_multipliers.get(tool_name, 1.0))

    def effective_unit_price_wei(self, base_unit_price_wei: int, tool_name: str = "") -> int:
        """Compute the effective per-unit quote price for a given tool (applying fixed override or weight)."""
        if tool_name and tool_name in self.tool_fixed_prices:
            return max(0, int(self.tool_fixed_prices[tool_name]))
        mult = self.tool_multiplier(tool_name)
        if base_unit_price_wei == 0 or mult == 0:
            return 0
        return max(1, round(base_unit_price_wei * mult))

    def meter_call(
        self,
        *,
        base_unit_price_wei: int,
        max_call_cost_wei: int,
        tool_name: str = "",
        req_body: dict[str, Any] | None = None,
        resp_json: dict[str, Any] | None = None,
        upstream_headers: Mapping[str, str] | None = None,
        upstream_status: int = 200,
        observed_latency_ms: float = 0.0,
        explicit_output_tokens: int | None = None,
        is_sse: bool = False,
    ) -> MeteredCallCost:
        """Calculate exact billable units and final clamped ``actual_cost_wei <= max_call_cost_wei``."""
        eff_price = self.effective_unit_price_wei(base_unit_price_wei, tool_name)
        mult = self.tool_multiplier(tool_name)

        if explicit_output_tokens is not None:
            in_tok = (
                _estimate_tokens_from_obj((req_body or {}).get("params") or req_body)
                if self.mode == "token_asymmetric"
                else 0
            )
            usage = UsageBreakdown(
                input_tokens=in_tok,
                output_tokens=max(0, int(explicit_output_tokens)),
                cached_tokens=0,
                explicit_usage=True,
            )
        else:
            usage = extract_usage(
                req_body,
                resp_json,
                estimate_if_missing=(self.mode == "token_asymmetric"),
            )

        upstream_cost: int | None = None
        if self.mode == "cost_plus":
            upstream_cost = extract_upstream_cost_wei(
                upstream_headers=upstream_headers,
                resp_json=resp_json,
                usage=usage,
                usd_to_wei_rate=self.usd_to_wei_rate,
                model_rates_usd_per_1m=self.model_rates_usd_per_1m or None,
            )
            if upstream_cost is not None:
                marked_up = round(upstream_cost * (1.0 + self.cost_plus_margin) * mult)
                raw_cost = max(self.cost_plus_floor_wei, marked_up)
                billable_units = round(raw_cost / max(1, eff_price), 6) if eff_price > 0 else 1.0
            else:
                # Fallback if upstream omitted cost headers & model info: charge base unit floor
                billable_units = 1.0
                raw_cost = max(self.cost_plus_floor_wei, eff_price)
            actual_cost = min(max_call_cost_wei, raw_cost)
            return MeteredCallCost(
                metering_mode=self.mode,
                tool_name=tool_name,
                effective_unit_price_wei=eff_price,
                billable_units=round(billable_units, 6),
                raw_cost_wei=raw_cost,
                actual_cost_wei=actual_cost,
                usage=usage,
                tool_multiplier=mult,
                upstream_cost_wei=upstream_cost,
            )

        if self.mode == "outcome":
            outcome_eval = evaluate_outcome(
                http_status=upstream_status,
                resp_json=resp_json,
                observed_latency_ms=observed_latency_ms,
                deadline_ms=self.outcome_deadline_ms,
                required_keys=self.outcome_required_keys,
            )
            if outcome_eval.passed:
                billable_units = 1.0
                raw_cost = eff_price
            else:
                billable_units = 0.0
                raw_cost = self.outcome_failure_floor_wei
            actual_cost = min(max_call_cost_wei, raw_cost)
            return MeteredCallCost(
                metering_mode=self.mode,
                tool_name=tool_name,
                effective_unit_price_wei=eff_price,
                billable_units=billable_units,
                raw_cost_wei=raw_cost,
                actual_cost_wei=actual_cost,
                usage=usage,
                tool_multiplier=mult,
                upstream_cost_wei=upstream_cost,
                outcome=outcome_eval,
            )

        if self.mode == "per_call" or self.mode == "per_tool":
            billable_units = 1.0
        elif self.mode == "token_asymmetric":
            non_cached_in = max(0, usage.input_tokens - usage.cached_tokens)
            weighted_tokens = (
                non_cached_in * self.input_token_weight
                + usage.cached_tokens * self.cached_token_weight
                + usage.output_tokens * self.output_token_weight
            )
            billable_units = max(0.0, weighted_tokens / float(self.tokens_per_unit))
        else:
            # legacy_output: matches original Amortia/v0.2 behavior 1:1
            if is_sse:
                billable_units = float(max(1, (usage.output_tokens + 9) // 10))
            else:
                billable_units = float(max(1, usage.output_tokens // 10))

        if eff_price == 0 or billable_units == 0:
            raw_cost = 0
        else:
            raw_cost = max(1, round(eff_price * billable_units))

        actual_cost = min(max_call_cost_wei, raw_cost)
        return MeteredCallCost(
            metering_mode=self.mode,
            tool_name=tool_name,
            effective_unit_price_wei=eff_price,
            billable_units=round(billable_units, 6),
            raw_cost_wei=raw_cost,
            actual_cost_wei=actual_cost,
            usage=usage,
            tool_multiplier=mult,
            upstream_cost_wei=upstream_cost,
        )

    def metadata(self) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "metering_mode": self.mode,
        }
        if self.tool_multipliers:
            meta["tool_multipliers"] = dict(self.tool_multipliers)
        if self.tool_fixed_prices:
            meta["tool_fixed_prices"] = dict(self.tool_fixed_prices)
        if self.mode == "token_asymmetric":
            meta["token_rates"] = {
                "input_weight": self.input_token_weight,
                "output_weight": self.output_token_weight,
                "cached_weight": self.cached_token_weight,
                "tokens_per_unit": self.tokens_per_unit,
            }
        if self.mode == "cost_plus":
            meta["cost_plus"] = {
                "margin": self.cost_plus_margin,
                "usd_to_wei_rate": self.usd_to_wei_rate,
                "floor_wei": self.cost_plus_floor_wei,
            }
        if self.mode == "outcome":
            meta["outcome"] = {
                "deadline_ms": self.outcome_deadline_ms,
                "failure_floor_wei": self.outcome_failure_floor_wei,
                "required_keys": list(self.outcome_required_keys),
            }
        return meta

"""Declarative local spend-firewall and governance policy engine (``amortia.yaml``).

Enables zero-crypto, zero-cloud enterprise spend controls directly inside ``amortia-proxy``
and ``wrap_asgi_app()``:
- Global & per-agent kill-switches
- Rolling 1-hour & 24-hour USD spend budgets, 1-hour token budgets, and 1-minute call rate limits
- Per-call maximum USD ceilings
- Tool allow/deny lists and LLM model allowlists
- Optional ``mtime`` hot-reloading from disk (``amortia.yaml`` / ``amortia.json``)
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class AgentPolicy:
    """Declarative spend, rate, tool, and model constraints for one agent (or ``default``)."""

    kill_switch: bool = False
    max_spend_usd_per_hour: float | None = None
    max_spend_usd_per_day: float | None = None
    max_tokens_per_hour: int | None = None
    max_calls_per_minute: int | None = None
    max_call_cost_usd: float | None = None
    allowed_tools: tuple[str, ...] = ()
    denied_tools: tuple[str, ...] = ()
    allowed_models: tuple[str, ...] = ()
    priority_lane: str | None = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> AgentPolicy:
        def _opt_float(key: str) -> float | None:
            v = raw.get(key)
            return None if v is None else float(v)

        def _opt_int(key: str) -> int | None:
            v = raw.get(key)
            return None if v is None else int(v)

        return cls(
            kill_switch=bool(raw.get("kill_switch", False)),
            max_spend_usd_per_hour=_opt_float("max_spend_usd_per_hour"),
            max_spend_usd_per_day=_opt_float("max_spend_usd_per_day"),
            max_tokens_per_hour=_opt_int("max_tokens_per_hour"),
            max_calls_per_minute=_opt_int("max_calls_per_minute"),
            max_call_cost_usd=_opt_float("max_call_cost_usd"),
            allowed_tools=tuple(str(x) for x in (raw.get("allowed_tools") or [])),
            denied_tools=tuple(str(x) for x in (raw.get("denied_tools") or [])),
            allowed_models=tuple(str(x) for x in (raw.get("allowed_models") or [])),
            priority_lane=str(raw["priority_lane"]) if raw.get("priority_lane") else None,
        )


@dataclass(frozen=True)
class PolicyConfig:
    """Top-level ``amortia.yaml`` policy document."""

    default_action: str = "allow"  # "allow" | "deny"
    global_kill_switch: bool = False
    agents: dict[str, AgentPolicy] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PolicyConfig:
        default_action = str(data.get("default_action", "allow")).strip().lower()
        if default_action not in ("allow", "deny"):
            raise ValueError(f"Unsupported default_action {default_action!r}; use 'allow' or 'deny'")
        raw_agents = data.get("agents") or {}
        if not isinstance(raw_agents, dict):
            raise TypeError("'agents' must be a mapping of agent_id -> policy")
        agents = {
            str(agent_id): AgentPolicy.from_dict(cfg or {})
            for agent_id, cfg in raw_agents.items()
        }
        return cls(
            default_action=default_action,
            global_kill_switch=bool(data.get("global_kill_switch", False)),
            agents=agents,
        )


@dataclass(frozen=True)
class PolicyDecision:
    """Result of evaluating a request against :class:`LocalPolicyEngine`."""

    allowed: bool
    http_status: int
    decision: str
    reason: str
    agent_id: str
    remaining_hour_usd: float | None = None
    remaining_day_usd: float | None = None
    priority_lane: str | None = None


def load_policy_file(path: str | Path) -> PolicyConfig:
    """Parse an ``amortia.yaml`` or ``amortia.json`` file into a :class:`PolicyConfig`."""
    p = Path(path).expanduser()
    raw_text = p.read_text(encoding="utf-8")
    if p.suffix.lower() == ".json":
        parsed = json.loads(raw_text)
    else:
        parsed = yaml.safe_load(raw_text)
    if parsed is None:
        parsed = {}
    if not isinstance(parsed, dict):
        raise TypeError(f"Policy file {p} must contain a top-level YAML/JSON mapping")
    return PolicyConfig.from_dict(parsed)


class LocalPolicyEngine:
    """Thread-safe local spend-firewall and governance evaluator with optional file hot-reload."""

    def __init__(
        self,
        config: PolicyConfig | None = None,
        *,
        policy_path: str | Path | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.policy_path: Path | None = Path(policy_path).expanduser() if policy_path else None
        self._last_mtime_ns: int | None = None
        if config is not None:
            self._config = config
        elif self.policy_path is not None:
            self._config = load_policy_file(self.policy_path)
            self._last_mtime_ns = self.policy_path.stat().st_mtime_ns
        else:
            self._config = PolicyConfig()
        # Per-agent rolling 24h usage events: (unix_ts, usd, tokens)
        self._usage: dict[str, deque[tuple[float, float, int]]] = {}

    @property
    def config(self) -> PolicyConfig:
        with self._lock:
            return self._config

    def reload_if_changed(self, *, force: bool = False) -> bool:
        """Reload ``amortia.yaml`` from disk when modified (or when ``force=True``)."""
        if self.policy_path is None:
            return False
        with self._lock:
            if not self.policy_path.exists():
                return False
            mtime = self.policy_path.stat().st_mtime_ns
            if not force and self._last_mtime_ns == mtime:
                return False
            self._config = load_policy_file(self.policy_path)
            self._last_mtime_ns = mtime
            return True

    def _resolve_policy(self, agent_id: str) -> AgentPolicy | None:
        if agent_id in self._config.agents:
            return self._config.agents[agent_id]
        return self._config.agents.get("default")

    def _prune_and_sum(self, agent_id: str, now: float) -> tuple[float, float, int, int]:
        """Return ``(spend_day_usd, spend_hour_usd, tokens_hour, calls_minute)``."""
        dq = self._usage.get(agent_id)
        if not dq:
            return 0.0, 0.0, 0, 0
        cutoff_day = now - 86_400.0
        while dq and dq[0][0] < cutoff_day:
            dq.popleft()
        cutoff_hour = now - 3_600.0
        cutoff_min = now - 60.0
        day_usd = 0.0
        hour_usd = 0.0
        hour_tok = 0
        min_calls = 0
        for ts, usd, tok in dq:
            day_usd += usd
            if ts >= cutoff_hour:
                hour_usd += usd
                hour_tok += tok
            if ts >= cutoff_min:
                min_calls += 1
        return day_usd, hour_usd, hour_tok, min_calls

    def authorize(
        self,
        agent_id: str | None = None,
        *,
        tool_name: str = "",
        model: str = "",
        estimated_usd: float = 0.0,
        estimated_tokens: int = 0,
    ) -> PolicyDecision:
        """Evaluate whether a request should be admitted under the active local policy."""
        self.reload_if_changed()
        eff_agent = (agent_id or "default").strip() or "default"
        est_usd = max(0.0, float(estimated_usd))
        est_tok = max(0, int(estimated_tokens))
        now = time.time()

        with self._lock:
            if self._config.global_kill_switch:
                return PolicyDecision(
                    allowed=False,
                    http_status=403,
                    decision="BLOCK_GLOBAL_KILL_SWITCH",
                    reason="Global emergency kill-switch is active",
                    agent_id=eff_agent,
                )

            policy = self._resolve_policy(eff_agent)
            if policy is None:
                if self._config.default_action == "deny":
                    return PolicyDecision(
                        allowed=False,
                        http_status=403,
                        decision="BLOCK_UNREGISTERED_AGENT",
                        reason=f"Agent {eff_agent!r} is not listed in amortia policy (default_action=deny)",
                        agent_id=eff_agent,
                    )
                return PolicyDecision(
                    allowed=True,
                    http_status=200,
                    decision="ALLOW",
                    reason="default_allow",
                    agent_id=eff_agent,
                )

            if policy.kill_switch:
                return PolicyDecision(
                    allowed=False,
                    http_status=403,
                    decision="BLOCK_KILL_SWITCH",
                    reason=f"Emergency kill-switch active for agent {eff_agent!r}",
                    agent_id=eff_agent,
                    priority_lane=policy.priority_lane,
                )

            if tool_name:
                if policy.denied_tools and tool_name in policy.denied_tools:
                    return PolicyDecision(
                        allowed=False,
                        http_status=403,
                        decision="BLOCK_TOOL_DENIED",
                        reason=f"Tool {tool_name!r} is explicitly denied for agent {eff_agent!r}",
                        agent_id=eff_agent,
                        priority_lane=policy.priority_lane,
                    )
                if policy.allowed_tools and tool_name not in policy.allowed_tools:
                    return PolicyDecision(
                        allowed=False,
                        http_status=403,
                        decision="BLOCK_TOOL_NOT_ALLOWED",
                        reason=f"Tool {tool_name!r} is not in allowed_tools for agent {eff_agent!r}",
                        agent_id=eff_agent,
                        priority_lane=policy.priority_lane,
                    )

            if model and policy.allowed_models and model not in policy.allowed_models:
                return PolicyDecision(
                    allowed=False,
                    http_status=403,
                    decision="BLOCK_MODEL_DENIED",
                    reason=f"Model {model!r} is not in allowed_models for agent {eff_agent!r}",
                    agent_id=eff_agent,
                    priority_lane=policy.priority_lane,
                )

            if policy.max_call_cost_usd is not None and est_usd > policy.max_call_cost_usd:
                return PolicyDecision(
                    allowed=False,
                    http_status=403,
                    decision="BLOCK_MAX_CALL_COST",
                    reason=(
                        f"Estimated call cost ${est_usd:.4f} exceeds max_call_cost_usd "
                        f"${policy.max_call_cost_usd:.4f}"
                    ),
                    agent_id=eff_agent,
                    priority_lane=policy.priority_lane,
                )

            day_usd, hour_usd, hour_tok, min_calls = self._prune_and_sum(eff_agent, now)
            rem_hour = (
                max(0.0, policy.max_spend_usd_per_hour - hour_usd)
                if policy.max_spend_usd_per_hour is not None
                else None
            )
            rem_day = (
                max(0.0, policy.max_spend_usd_per_day - day_usd)
                if policy.max_spend_usd_per_day is not None
                else None
            )

            if policy.max_calls_per_minute is not None and min_calls >= policy.max_calls_per_minute:
                return PolicyDecision(
                    allowed=False,
                    http_status=429,
                    decision="BLOCK_RATE_LIMIT",
                    reason=(
                        f"Agent {eff_agent!r} reached {min_calls}/{policy.max_calls_per_minute} "
                        "calls/min limit"
                    ),
                    agent_id=eff_agent,
                    remaining_hour_usd=rem_hour,
                    remaining_day_usd=rem_day,
                    priority_lane=policy.priority_lane,
                )

            if (
                policy.max_tokens_per_hour is not None
                and (hour_tok + est_tok) > policy.max_tokens_per_hour
            ):
                return PolicyDecision(
                    allowed=False,
                    http_status=429,
                    decision="BLOCK_TOKEN_BUDGET",
                    reason=(
                        f"Agent {eff_agent!r} hourly token budget exceeded "
                        f"({hour_tok + est_tok}/{policy.max_tokens_per_hour})"
                    ),
                    agent_id=eff_agent,
                    remaining_hour_usd=rem_hour,
                    remaining_day_usd=rem_day,
                    priority_lane=policy.priority_lane,
                )

            if (
                policy.max_spend_usd_per_hour is not None
                and (hour_usd + est_usd) > policy.max_spend_usd_per_hour
            ):
                return PolicyDecision(
                    allowed=False,
                    http_status=402,
                    decision="BLOCK_HOURLY_BUDGET",
                    reason=(
                        f"Agent {eff_agent!r} hourly spend budget exceeded "
                        f"(${hour_usd + est_usd:.4f} > ${policy.max_spend_usd_per_hour:.4f})"
                    ),
                    agent_id=eff_agent,
                    remaining_hour_usd=rem_hour,
                    remaining_day_usd=rem_day,
                    priority_lane=policy.priority_lane,
                )

            if (
                policy.max_spend_usd_per_day is not None
                and (day_usd + est_usd) > policy.max_spend_usd_per_day
            ):
                return PolicyDecision(
                    allowed=False,
                    http_status=402,
                    decision="BLOCK_DAILY_BUDGET",
                    reason=(
                        f"Agent {eff_agent!r} daily spend budget exceeded "
                        f"(${day_usd + est_usd:.4f} > ${policy.max_spend_usd_per_day:.4f})"
                    ),
                    agent_id=eff_agent,
                    remaining_hour_usd=rem_hour,
                    remaining_day_usd=rem_day,
                    priority_lane=policy.priority_lane,
                )

            return PolicyDecision(
                allowed=True,
                http_status=200,
                decision="ALLOW",
                reason="ok",
                agent_id=eff_agent,
                remaining_hour_usd=rem_hour,
                remaining_day_usd=rem_day,
                priority_lane=policy.priority_lane,
            )

    def record_usage(
        self,
        agent_id: str | None = None,
        *,
        actual_usd: float = 0.0,
        actual_tokens: int = 0,
    ) -> None:
        """Record completed call spend and token usage into rolling windows."""
        eff_agent = (agent_id or "default").strip() or "default"
        now = time.time()
        with self._lock:
            dq = self._usage.setdefault(eff_agent, deque())
            dq.append((now, max(0.0, float(actual_usd)), max(0, int(actual_tokens))))
            self._prune_and_sum(eff_agent, now)

    def summary(self) -> dict[str, Any]:
        """Return safe inspection metadata for ``GET /admin/policy`` and ``/econ/status``."""
        now = time.time()
        with self._lock:
            agents_out: dict[str, Any] = {}
            for aid, pol in self._config.agents.items():
                day_usd, hour_usd, hour_tok, min_calls = self._prune_and_sum(aid, now)
                agents_out[aid] = {
                    "kill_switch": pol.kill_switch,
                    "max_spend_usd_per_hour": pol.max_spend_usd_per_hour,
                    "max_spend_usd_per_day": pol.max_spend_usd_per_day,
                    "max_tokens_per_hour": pol.max_tokens_per_hour,
                    "max_calls_per_minute": pol.max_calls_per_minute,
                    "spent_hour_usd": round(hour_usd, 6),
                    "spent_day_usd": round(day_usd, 6),
                    "tokens_hour": hour_tok,
                    "calls_minute": min_calls,
                }
            return {
                "policy_path": str(self.policy_path) if self.policy_path else None,
                "default_action": self._config.default_action,
                "global_kill_switch": self._config.global_kill_switch,
                "agents": agents_out,
            }

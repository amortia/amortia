"""Declarative local & distributed spend-firewall, routing, and governance engine (``amortia.yaml``).

Enables zero-crypto, zero-cloud enterprise spend controls directly inside ``amortia-proxy``
and ``wrap_asgi_app()``:
- Global & per-agent kill-switches
- ``mode: enforce | shadow`` (dry-run rollout logging & headers without blocking traffic)
- Rolling 1-hour & 24-hour USD spend budgets, 1-hour token budgets, and 1-minute call rate limits
- Distributed Redis/Valkey Lua sliding-window counters across Kubernetes HPA replicas (with
  seamless in-memory fallback when no Redis client is configured)
- Virtual API Keys (``amk_...``, ``${ENV_VAR}``, or ``sha256:<hex>``) binding callers to
  unspoofable ``agent_id`` / ``team`` / ``cost_center`` while injecting real upstream provider keys
- Multi-provider ``upstreams:`` model-prefix routing (OpenAI, Anthropic, Gemini, DeepSeek, Kimi/Moonshot,
  OpenRouter, vLLM) with smart base-URL path normalization (no double ``/v1`` or ``/v1beta`` bugs)
- Tool allow/deny lists and LLM model allowlists (supporting glob patterns like ``claude-*``)
- Optional ``mtime`` hot-reloading from disk (``amortia.yaml`` / ``amortia.json``)
"""

from __future__ import annotations

import fnmatch
import hashlib
import hmac
import json
import os
import re
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

ProviderKind = Literal["openai", "anthropic", "gemini"]
PolicyMode = Literal["enforce", "shadow"]

_ENV_VAR_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$|^\$([A-Za-z_][A-Za-z0-9_]*)$")

_REDIS_POLICY_RECORD_LUA = """
-- KEYS[1] = usage ZSET key
-- ARGV[1] = now_ms, ARGV[2] = cutoff_day_ms, ARGV[3] = member ("id:usd_micros:tokens")
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', tonumber(ARGV[2]))
redis.call('ZADD', KEYS[1], tonumber(ARGV[1]), ARGV[3])
redis.call('PEXPIRE', KEYS[1], 90000000)
return 1
"""

_REDIS_POLICY_SUM_LUA = """
-- KEYS[1] = usage ZSET key
-- ARGV[1] = cutoff_day_ms, ARGV[2] = cutoff_hour_ms, ARGV[3] = cutoff_min_ms
local cutoff_day = tonumber(ARGV[1])
local cutoff_hour = tonumber(ARGV[2])
local cutoff_min = tonumber(ARGV[3])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', cutoff_day)
local raw = redis.call('ZRANGE', KEYS[1], 0, -1, 'WITHSCORES')
local day_usd = 0
local hour_usd = 0
local hour_tok = 0
local min_calls = 0
for i = 1, #raw, 2 do
  local member = raw[i]
  local score = tonumber(raw[i + 1]) or 0
  local p1 = string.find(member, ':', 1, true)
  local p2 = p1 and string.find(member, ':', p1 + 1, true) or nil
  local usd_micros = 0
  local tok = 0
  if p1 and p2 then
    usd_micros = tonumber(string.sub(member, p1 + 1, p2 - 1)) or 0
    tok = tonumber(string.sub(member, p2 + 1)) or 0
  end
  day_usd = day_usd + usd_micros
  if score >= cutoff_hour then
    hour_usd = hour_usd + usd_micros
    hour_tok = hour_tok + tok
  end
  if score >= cutoff_min then
    min_calls = min_calls + 1
  end
end
return {tostring(day_usd), tostring(hour_usd), tostring(hour_tok), tostring(min_calls)}
"""


def _expand_secret_ref(raw: str) -> str:
    """Resolve ``${ENV_VAR}`` or ``$ENV_VAR`` references cleanly (returning empty string if unset)."""
    text = raw.strip()
    match = _ENV_VAR_RE.match(text)
    if match:
        env_name = match.group(1) or match.group(2)
        return os.environ.get(env_name, "").strip()
    return text


def join_upstream_url(base_url: str, endpoint_path: str) -> str:
    """Join an upstream base URL and API path without duplicating version suffixes.

    Fixes common OpenAI-compatible & Gemini base-URL pitfalls:
    - ``https://api.openai.com/v1`` + ``/v1/chat/completions`` -> ``.../v1/chat/completions``
    - ``https://api.moonshot.ai/v1`` + ``/v1/chat/completions`` -> ``.../v1/chat/completions``
    - ``https://api.deepseek.com/v1`` + ``/v1/chat/completions`` -> ``.../v1/chat/completions``
    - ``https://openrouter.ai/api/v1`` + ``/v1/chat/completions`` -> ``.../api/v1/chat/completions``
    - ``https://generativelanguage.googleapis.com/v1beta/openai`` + ``/v1/chat/completions``
      -> ``https://generativelanguage.googleapis.com/v1beta/openai/chat/completions``
    - ``https://generativelanguage.googleapis.com/v1beta`` + ``/v1beta/models/...``
      -> ``https://generativelanguage.googleapis.com/v1beta/models/...``
    - ``http://localhost:8000`` + ``/v1/chat/completions`` -> ``http://localhost:8000/v1/chat/completions``
    """
    base = base_url.rstrip("/")
    path = endpoint_path if endpoint_path.startswith("/") else f"/{endpoint_path}"
    lower_base = base.lower()

    if path.startswith("/v1/") and lower_base.endswith(
        ("/v1", "/v1beta/openai", "/openai", "/api/v1")
    ):
        path = path[3:]  # Strip redundant leading "/v1"
    elif path.startswith("/v1beta/") and lower_base.endswith("/v1beta"):
        path = path[7:]  # Strip redundant leading "/v1beta"
    elif path.startswith("/v1alpha/") and lower_base.endswith("/v1alpha"):
        path = path[8:]  # Strip redundant leading "/v1alpha"

    return f"{base}{path}"


def _matches_any_pattern(value: str, patterns: tuple[str, ...]) -> bool:
    if not patterns:
        return False
    val_l = value.lower()
    return any(
        val_l == pat.lower() or fnmatch.fnmatch(val_l, pat.lower())
        for pat in patterns
    )


@dataclass(frozen=True)
class VirtualKeyBinding:
    """Binding between a virtual API key (``amk_...`` or ``sha256:...``) and an enterprise agent."""

    key_spec: str
    agent_id: str
    team: str | None = None
    cost_center: str | None = None
    priority_lane: str | None = None
    allowed_models: tuple[str, ...] = ()

    def matches(self, candidate: str) -> bool:
        """Constant-time check against plaintext, ``${ENV}``, or ``sha256:<hex>`` key spec."""
        if not candidate:
            return False
        spec = self.key_spec.strip()
        if spec.lower().startswith("sha256:"):
            expected_hex = spec.split(":", 1)[1].strip().lower()
            cand_hex = hashlib.sha256(candidate.encode("utf-8")).hexdigest().lower()
            return bool(expected_hex) and hmac.compare_digest(cand_hex, expected_hex)
        resolved = _expand_secret_ref(spec)
        return bool(resolved) and hmac.compare_digest(candidate, resolved)


@dataclass(frozen=True)
class UpstreamRoute:
    """Named upstream LLM/MCP provider configuration for multi-provider routing."""

    name: str
    base_url: str
    provider: ProviderKind = "openai"
    api_key_env: str | None = None
    api_key: str | None = None
    models: tuple[str, ...] = ()
    default: bool = False
    extra_headers: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, name: str, raw: dict[str, Any]) -> UpstreamRoute:
        provider_raw = str(raw.get("provider", "openai")).strip().lower()
        if provider_raw not in ("openai", "anthropic", "gemini"):
            raise ValueError(
                f"Upstream {name!r} has unsupported provider {provider_raw!r}; "
                "use 'openai', 'anthropic', or 'gemini'"
            )
        base_url = str(raw.get("base_url") or raw.get("url") or "").strip().rstrip("/")
        if not base_url:
            raise ValueError(f"Upstream {name!r} requires a non-empty 'base_url'")
        models = tuple(str(m).strip() for m in (raw.get("models") or []) if str(m).strip())
        extra_hdrs = {
            str(k): str(v) for k, v in (raw.get("extra_headers") or raw.get("headers") or {}).items()
        }
        return cls(
            name=name,
            base_url=base_url,
            provider=provider_raw,  # type: ignore[arg-type]
            api_key_env=str(raw["api_key_env"]).strip() if raw.get("api_key_env") else None,
            api_key=str(raw["api_key"]).strip() if raw.get("api_key") else None,
            models=models,
            default=bool(raw.get("default", False)),
            extra_headers=extra_hdrs,
        )

    def resolve_api_key(self) -> str | None:
        if self.api_key_env:
            val = os.environ.get(self.api_key_env, "").strip()
            if val:
                return val
        if self.api_key:
            val = _expand_secret_ref(self.api_key)
            if val:
                return val
        return None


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
    """Top-level ``amortia.yaml`` policy, virtual-key, and multi-provider routing document."""

    default_action: str = "allow"  # "allow" | "deny"
    mode: PolicyMode = "enforce"  # "enforce" | "shadow"
    global_kill_switch: bool = False
    require_api_key: bool = False
    audit_hash_only: bool = False
    admin_token: str | None = None
    admin_token_env: str | None = None
    agents: dict[str, AgentPolicy] = field(default_factory=dict)
    api_keys: tuple[VirtualKeyBinding, ...] = ()
    upstreams: dict[str, UpstreamRoute] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PolicyConfig:
        default_action = str(data.get("default_action", "allow")).strip().lower()
        if default_action not in ("allow", "deny"):
            raise ValueError(f"Unsupported default_action {default_action!r}; use 'allow' or 'deny'")

        mode_raw = str(data.get("mode", "enforce")).strip().lower()
        if mode_raw not in ("enforce", "shadow"):
            raise ValueError(f"Unsupported policy mode {mode_raw!r}; use 'enforce' or 'shadow'")

        raw_agents = data.get("agents") or {}
        if not isinstance(raw_agents, dict):
            raise TypeError("'agents' must be a mapping of agent_id -> policy")
        agents = {
            str(agent_id): AgentPolicy.from_dict(cfg or {})
            for agent_id, cfg in raw_agents.items()
        }

        raw_keys = data.get("api_keys") or {}
        key_bindings: list[VirtualKeyBinding] = []
        if isinstance(raw_keys, dict):
            for key_spec, val in raw_keys.items():
                if isinstance(val, str):
                    key_bindings.append(VirtualKeyBinding(key_spec=str(key_spec), agent_id=val))
                elif isinstance(val, dict):
                    aid = str(val.get("agent_id") or "").strip()
                    if not aid:
                        raise ValueError(f"api_keys entry {key_spec!r} requires a non-empty 'agent_id'")
                    key_bindings.append(
                        VirtualKeyBinding(
                            key_spec=str(key_spec),
                            agent_id=aid,
                            team=str(val["team"]) if val.get("team") else None,
                            cost_center=str(val["cost_center"]) if val.get("cost_center") else None,
                            priority_lane=str(val["priority_lane"]) if val.get("priority_lane") else None,
                            allowed_models=tuple(str(m) for m in (val.get("allowed_models") or [])),
                        )
                    )
                else:
                    raise TypeError(f"Invalid api_keys entry for {key_spec!r}")
        elif isinstance(raw_keys, list):
            for item in raw_keys:
                if not isinstance(item, dict) or not item.get("key") or not item.get("agent_id"):
                    raise TypeError("List entries in 'api_keys' must be dicts with 'key' and 'agent_id'")
                key_bindings.append(
                    VirtualKeyBinding(
                        key_spec=str(item["key"]),
                        agent_id=str(item["agent_id"]),
                        team=str(item["team"]) if item.get("team") else None,
                        cost_center=str(item["cost_center"]) if item.get("cost_center") else None,
                        priority_lane=str(item["priority_lane"]) if item.get("priority_lane") else None,
                        allowed_models=tuple(str(m) for m in (item.get("allowed_models") or [])),
                    )
                )
        else:
            raise TypeError("'api_keys' must be a mapping or list")

        raw_upstreams = data.get("upstreams") or {}
        if not isinstance(raw_upstreams, dict):
            raise TypeError("'upstreams' must be a mapping of name -> upstream config")
        upstreams = {
            str(name): UpstreamRoute.from_dict(str(name), cfg or {})
            for name, cfg in raw_upstreams.items()
        }

        return cls(
            default_action=default_action,
            mode=mode_raw,  # type: ignore[arg-type]
            global_kill_switch=bool(data.get("global_kill_switch", False)),
            require_api_key=bool(data.get("require_api_key", False)),
            audit_hash_only=bool(data.get("audit_hash_only", False)),
            admin_token=str(data["admin_token"]).strip() if data.get("admin_token") else None,
            admin_token_env=str(data["admin_token_env"]).strip() if data.get("admin_token_env") else None,
            agents=agents,
            api_keys=tuple(key_bindings),
            upstreams=upstreams,
        )

    def resolve_admin_token(self) -> str | None:
        if self.admin_token_env:
            val = os.environ.get(self.admin_token_env, "").strip()
            if val:
                return val
        if self.admin_token:
            val = _expand_secret_ref(self.admin_token)
            if val:
                return val
        return None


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
    would_block: bool = False
    blocked_decision: str | None = None
    blocked_http_status: int | None = None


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
    """Thread-safe local & Redis-distributed spend-firewall, virtual-key, and routing engine."""

    def __init__(
        self,
        config: PolicyConfig | None = None,
        *,
        policy_path: str | Path | None = None,
        redis_client: Any | None = None,
        redis_key_prefix: str = "amortia",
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
        # Per-agent rolling 24h usage events (in-memory fallback): (unix_ts, usd, tokens)
        self._usage: dict[str, deque[tuple[float, float, int]]] = {}
        self._redis = redis_client
        self._redis_key_prefix = redis_key_prefix.rstrip(":") or "amortia"

    @property
    def is_distributed(self) -> bool:
        return self._redis is not None

    def attach_redis(self, redis_client: Any, *, key_prefix: str | None = None) -> None:
        """Attach a shared Redis/Valkey client for multi-replica rolling budget enforcement."""
        with self._lock:
            self._redis = redis_client
            if key_prefix:
                self._redis_key_prefix = key_prefix.rstrip(":") or "amortia"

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

    def resolve_api_key(self, token: str | None) -> VirtualKeyBinding | None:
        """Look up a Virtual API Key (``amk_...``) using constant-time verification."""
        if not token:
            return None
        self.reload_if_changed()
        cand = token.strip()
        if not cand:
            return None
        with self._lock:
            for binding in self._config.api_keys:
                if binding.matches(cand):
                    return binding
        return None

    def resolve_upstream(
        self,
        model: str = "",
        *,
        provider_hint: ProviderKind | None = None,
    ) -> UpstreamRoute | None:
        """Resolve the best matching upstream route for ``model`` (or ``provider_hint``)."""
        self.reload_if_changed()
        with self._lock:
            upstreams = self._config.upstreams
            if not upstreams:
                return None

            model_l = model.strip().lower()
            if model_l:
                best_route: UpstreamRoute | None = None
                best_score = -1
                for route in upstreams.values():
                    for pat in route.models:
                        pat_l = pat.lower()
                        if model_l == pat_l or fnmatch.fnmatch(model_l, pat_l):
                            # Prefer exact matches, then longer literal prefixes, then matching provider_hint
                            literal_len = len(pat_l.replace("*", "").replace("?", ""))
                            score = literal_len * 10 + (1000 if model_l == pat_l else 0)
                            if provider_hint and route.provider == provider_hint:
                                score += 5
                            if score > best_score:
                                best_score = score
                                best_route = route
                if best_route is not None:
                    return best_route

            if provider_hint:
                for route in upstreams.values():
                    if route.provider == provider_hint and route.default:
                        return route
                for route in upstreams.values():
                    if route.provider == provider_hint:
                        return route

            for route in upstreams.values():
                if route.default:
                    return route
            return None

    def _resolve_policy(self, agent_id: str) -> AgentPolicy | None:
        if agent_id in self._config.agents:
            return self._config.agents[agent_id]
        return self._config.agents.get("default")

    def _redis_usage_key(self, agent_id: str) -> str:
        return f"{self._redis_key_prefix}:policy:usage:{agent_id}"

    @staticmethod
    def _decode_str(val: Any) -> str:
        if isinstance(val, (bytes, bytearray)):
            return val.decode("utf-8")
        return str(val)

    def _prune_and_sum(self, agent_id: str, now: float) -> tuple[float, float, int, int]:
        """Return ``(spend_day_usd, spend_hour_usd, tokens_hour, calls_minute)``."""
        if self._redis is not None:
            now_ms = int(now * 1000.0)
            res = self._redis.eval(
                _REDIS_POLICY_SUM_LUA,
                1,
                self._redis_usage_key(agent_id),
                str(now_ms - 86_400_000),
                str(now_ms - 3_600_000),
                str(now_ms - 60_000),
            )
            day_micros = int(float(self._decode_str(res[0])))
            hour_micros = int(float(self._decode_str(res[1])))
            hour_tok = int(float(self._decode_str(res[2])))
            min_calls = int(float(self._decode_str(res[3])))
            return day_micros / 1_000_000.0, hour_micros / 1_000_000.0, hour_tok, min_calls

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

    def _finalize_block(self, dec: PolicyDecision) -> PolicyDecision:
        """Convert a blocking decision into a pass-through shadow decision when ``mode == 'shadow'``."""
        if self._config.mode == "shadow" and not dec.allowed:
            return PolicyDecision(
                allowed=True,
                http_status=200,
                decision=f"SHADOW_{dec.decision}",
                reason=dec.reason,
                agent_id=dec.agent_id,
                remaining_hour_usd=dec.remaining_hour_usd,
                remaining_day_usd=dec.remaining_day_usd,
                priority_lane=dec.priority_lane,
                would_block=True,
                blocked_decision=dec.decision,
                blocked_http_status=dec.http_status,
            )
        return dec

    def authorize(
        self,
        agent_id: str | None = None,
        *,
        tool_name: str = "",
        model: str = "",
        estimated_usd: float = 0.0,
        estimated_tokens: int = 0,
        key_binding: VirtualKeyBinding | None = None,
    ) -> PolicyDecision:
        """Evaluate whether a request should be admitted under the active local/distributed policy."""
        self.reload_if_changed()
        eff_agent = (
            key_binding.agent_id
            if key_binding is not None
            else ((agent_id or "default").strip() or "default")
        )
        est_usd = max(0.0, float(estimated_usd))
        est_tok = max(0, int(estimated_tokens))
        now = time.time()

        with self._lock:
            if self._config.global_kill_switch:
                return self._finalize_block(
                    PolicyDecision(
                        allowed=False,
                        http_status=403,
                        decision="BLOCK_GLOBAL_KILL_SWITCH",
                        reason="Global emergency kill-switch is active",
                        agent_id=eff_agent,
                    )
                )

            if (
                key_binding is not None
                and model
                and key_binding.allowed_models
                and not _matches_any_pattern(model, key_binding.allowed_models)
            ):
                return self._finalize_block(
                    PolicyDecision(
                        allowed=False,
                        http_status=403,
                        decision="BLOCK_KEY_MODEL_DENIED",
                        reason=f"Model {model!r} is not permitted for this API key (agent {eff_agent!r})",
                        agent_id=eff_agent,
                        priority_lane=key_binding.priority_lane,
                    )
                )

            policy = self._resolve_policy(eff_agent)
            eff_lane = (
                (key_binding.priority_lane if key_binding and key_binding.priority_lane else None)
                or (policy.priority_lane if policy else None)
            )
            if policy is None:
                if self._config.default_action == "deny":
                    return self._finalize_block(
                        PolicyDecision(
                            allowed=False,
                            http_status=403,
                            decision="BLOCK_UNREGISTERED_AGENT",
                            reason=f"Agent {eff_agent!r} is not listed in amortia policy (default_action=deny)",
                            agent_id=eff_agent,
                            priority_lane=eff_lane,
                        )
                    )
                return PolicyDecision(
                    allowed=True,
                    http_status=200,
                    decision="ALLOW",
                    reason="default_allow",
                    agent_id=eff_agent,
                    priority_lane=eff_lane,
                )

            if policy.kill_switch:
                return self._finalize_block(
                    PolicyDecision(
                        allowed=False,
                        http_status=403,
                        decision="BLOCK_KILL_SWITCH",
                        reason=f"Emergency kill-switch active for agent {eff_agent!r}",
                        agent_id=eff_agent,
                        priority_lane=eff_lane,
                    )
                )

            if tool_name:
                if policy.denied_tools and _matches_any_pattern(tool_name, policy.denied_tools):
                    return self._finalize_block(
                        PolicyDecision(
                            allowed=False,
                            http_status=403,
                            decision="BLOCK_TOOL_DENIED",
                            reason=f"Tool {tool_name!r} is explicitly denied for agent {eff_agent!r}",
                            agent_id=eff_agent,
                            priority_lane=eff_lane,
                        )
                    )
                if policy.allowed_tools and not _matches_any_pattern(tool_name, policy.allowed_tools):
                    return self._finalize_block(
                        PolicyDecision(
                            allowed=False,
                            http_status=403,
                            decision="BLOCK_TOOL_NOT_ALLOWED",
                            reason=f"Tool {tool_name!r} is not in allowed_tools for agent {eff_agent!r}",
                            agent_id=eff_agent,
                            priority_lane=eff_lane,
                        )
                    )

            if model and policy.allowed_models and not _matches_any_pattern(model, policy.allowed_models):
                return self._finalize_block(
                    PolicyDecision(
                        allowed=False,
                        http_status=403,
                        decision="BLOCK_MODEL_DENIED",
                        reason=f"Model {model!r} is not in allowed_models for agent {eff_agent!r}",
                        agent_id=eff_agent,
                        priority_lane=eff_lane,
                    )
                )

            if policy.max_call_cost_usd is not None and est_usd > policy.max_call_cost_usd:
                return self._finalize_block(
                    PolicyDecision(
                        allowed=False,
                        http_status=403,
                        decision="BLOCK_MAX_CALL_COST",
                        reason=(
                            f"Estimated call cost ${est_usd:.4f} exceeds max_call_cost_usd "
                            f"${policy.max_call_cost_usd:.4f}"
                        ),
                        agent_id=eff_agent,
                        priority_lane=eff_lane,
                    )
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
                return self._finalize_block(
                    PolicyDecision(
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
                        priority_lane=eff_lane,
                    )
                )

            if (
                policy.max_tokens_per_hour is not None
                and (
                    hour_tok >= policy.max_tokens_per_hour
                    or (hour_tok + est_tok) > policy.max_tokens_per_hour
                )
            ):
                return self._finalize_block(
                    PolicyDecision(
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
                        priority_lane=eff_lane,
                    )
                )

            if (
                policy.max_spend_usd_per_hour is not None
                and (
                    hour_usd >= policy.max_spend_usd_per_hour
                    or (hour_usd + est_usd) > policy.max_spend_usd_per_hour
                )
            ):
                return self._finalize_block(
                    PolicyDecision(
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
                        priority_lane=eff_lane,
                    )
                )

            if (
                policy.max_spend_usd_per_day is not None
                and (
                    day_usd >= policy.max_spend_usd_per_day
                    or (day_usd + est_usd) > policy.max_spend_usd_per_day
                )
            ):
                return self._finalize_block(
                    PolicyDecision(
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
                        priority_lane=eff_lane,
                    )
                )

            return PolicyDecision(
                allowed=True,
                http_status=200,
                decision="ALLOW",
                reason="ok",
                agent_id=eff_agent,
                remaining_hour_usd=rem_hour,
                remaining_day_usd=rem_day,
                priority_lane=eff_lane,
            )

    def record_usage(
        self,
        agent_id: str | None = None,
        *,
        actual_usd: float = 0.0,
        actual_tokens: int = 0,
    ) -> None:
        """Record completed call spend and token usage into local or Redis sliding windows."""
        eff_agent = (agent_id or "default").strip() or "default"
        now = time.time()
        usd_val = max(0.0, float(actual_usd))
        tok_val = max(0, int(actual_tokens))
        with self._lock:
            if self._redis is not None:
                now_ms = int(now * 1000.0)
                usd_micros = round(usd_val * 1_000_000.0)
                member = f"{uuid.uuid4().hex[:12]}:{usd_micros}:{tok_val}"
                self._redis.eval(
                    _REDIS_POLICY_RECORD_LUA,
                    1,
                    self._redis_usage_key(eff_agent),
                    str(now_ms),
                    str(now_ms - 86_400_000),
                    member,
                )
                return
            dq = self._usage.setdefault(eff_agent, deque())
            dq.append((now, usd_val, tok_val))
            self._prune_and_sum(eff_agent, now)

    def summary(self) -> dict[str, Any]:
        """Return safe inspection metadata (never leaking raw API keys) for ``GET /admin/policy``."""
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
            upstreams_out = {
                name: {
                    "provider": route.provider,
                    "base_url": route.base_url,
                    "models": list(route.models),
                    "default": route.default,
                    "has_api_key": route.resolve_api_key() is not None,
                }
                for name, route in self._config.upstreams.items()
            }
            return {
                "policy_path": str(self.policy_path) if self.policy_path else None,
                "mode": self._config.mode,
                "default_action": self._config.default_action,
                "global_kill_switch": self._config.global_kill_switch,
                "require_api_key": self._config.require_api_key,
                "audit_hash_only": self._config.audit_hash_only,
                "distributed_counters": self._redis is not None,
                "virtual_key_count": len(self._config.api_keys),
                "upstreams": upstreams_out,
                "agents": agents_out,
            }

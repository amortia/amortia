"""Asynchronous Budget Threshold, Kill-Switch & Shadow-Mode Alert Webhooks.

Supports Slack incoming webhooks, PagerDuty Events API v2, and generic JSON HTTP webhooks
(with optional HMAC-SHA256 ``X-Amortia-Signature`` verification) configured declaratively
under ``webhooks:`` in ``amortia.yaml``.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx

WebhookFormat = Literal["auto", "generic", "slack", "pagerduty"]
WebhookEventType = Literal[
    "budget_warning",
    "budget_exceeded",
    "kill_switch",
    "shadow_would_block",
]

DEFAULT_WEBHOOK_EVENTS: tuple[str, ...] = (
    "budget_warning",
    "budget_exceeded",
    "kill_switch",
    "shadow_would_block",
)
DEFAULT_BUDGET_THRESHOLDS: tuple[float, ...] = (0.5, 0.8, 1.0)

_ENV_REF_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$|^\$([A-Za-z_][A-Za-z0-9_]*)$")


def _expand_env(raw: str | None) -> str:
    if not raw:
        return ""
    s = raw.strip()
    m = _ENV_REF_RE.match(s)
    if m:
        return os.environ.get(m.group(1) or m.group(2), "").strip()
    return s


@dataclass(frozen=True)
class WebhookConfig:
    """Declarative webhook destination parsed from ``amortia.yaml`` ``webhooks:``."""

    url: str
    format: WebhookFormat = "auto"
    events: tuple[str, ...] = DEFAULT_WEBHOOK_EVENTS
    thresholds: tuple[float, ...] = DEFAULT_BUDGET_THRESHOLDS
    cooldown_seconds: float = 300.0
    secret: str | None = None
    secret_env: str | None = None
    routing_key: str | None = None
    routing_key_env: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    timeout_s: float = 5.0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> WebhookConfig:
        url = str(raw.get("url") or "").strip()
        if not url:
            raise ValueError("Webhook config requires a non-empty 'url'")
        fmt = str(raw.get("format", "auto")).strip().lower()
        if fmt not in ("auto", "generic", "slack", "pagerduty"):
            raise ValueError(f"Unsupported webhook format {fmt!r}; use auto|generic|slack|pagerduty")
        events = tuple(str(e).strip() for e in (raw.get("events") or DEFAULT_WEBHOOK_EVENTS) if str(e).strip())
        raw_thresh = raw.get("thresholds")
        if raw_thresh is None:
            thresholds = DEFAULT_BUDGET_THRESHOLDS
        else:
            thresholds = tuple(sorted({float(t) for t in raw_thresh if float(t) > 0}))
        hdrs = {str(k): str(v) for k, v in (raw.get("headers") or {}).items()}
        return cls(
            url=url,
            format=fmt,  # type: ignore[arg-type]
            events=events,
            thresholds=thresholds,
            cooldown_seconds=max(0.0, float(raw.get("cooldown_seconds", 300.0))),
            secret=str(raw["secret"]).strip() if raw.get("secret") else None,
            secret_env=str(raw["secret_env"]).strip() if raw.get("secret_env") else None,
            routing_key=str(raw["routing_key"]).strip() if raw.get("routing_key") else None,
            routing_key_env=str(raw["routing_key_env"]).strip() if raw.get("routing_key_env") else None,
            headers=hdrs,
            timeout_s=max(0.5, float(raw.get("timeout_s", 5.0))),
        )

    def resolve_url(self) -> str:
        return _expand_env(self.url)

    def resolve_format(self, resolved_url: str) -> Literal["generic", "slack", "pagerduty"]:
        if self.format != "auto":
            return self.format  # type: ignore[return-value]
        low = resolved_url.lower()
        if "hooks.slack.com" in low:
            return "slack"
        if "events.pagerduty.com" in low:
            return "pagerduty"
        return "generic"

    def resolve_secret(self) -> str | None:
        if self.secret_env:
            val = os.environ.get(self.secret_env, "").strip()
            if val:
                return val
        val = _expand_env(self.secret)
        return val or None

    def resolve_routing_key(self) -> str | None:
        if self.routing_key_env:
            val = os.environ.get(self.routing_key_env, "").strip()
            if val:
                return val
        val = _expand_env(self.routing_key)
        return val or None


@dataclass(frozen=True)
class WebhookAlert:
    """Normalized alert payload emitted on budget threshold crossings, kill-switches, or shadow hits."""

    event: str  # budget_warning | budget_exceeded | kill_switch | shadow_would_block
    agent_id: str
    severity: Literal["info", "warning", "critical"]
    summary: str
    reason: str
    decision: str = ""
    window: str | None = None  # "1h_usd" | "24h_usd" | "1h_tokens"
    threshold: float | None = None
    current_value: float | None = None
    limit_value: float | None = None
    utilization_pct: float | None = None
    timestamp: int = field(default_factory=lambda: int(time.time()))


def format_webhook_payload(
    alert: WebhookAlert,
    fmt: Literal["generic", "slack", "pagerduty"],
    *,
    routing_key: str | None = None,
) -> dict[str, Any]:
    """Render a :class:`WebhookAlert` into Slack, PagerDuty v2, or generic JSON schema."""
    if fmt == "slack":
        icon = ":rotating_light:" if alert.severity == "critical" else ":warning:"
        fields: list[dict[str, str]] = [
            {"type": "mrkdwn", "text": f"*Agent:*\n`{alert.agent_id}`"},
            {"type": "mrkdwn", "text": f"*Event:*\n`{alert.event}`"},
        ]
        if alert.utilization_pct is not None and alert.limit_value is not None:
            fields.append(
                {
                    "type": "mrkdwn",
                    "text": f"*Utilization ({alert.window}):*\n`{alert.utilization_pct:.1f}%` (`{alert.current_value:.4f} / {alert.limit_value:.4f}`)",
                }
            )
        if alert.decision:
            fields.append({"type": "mrkdwn", "text": f"*Decision:*\n`{alert.decision}`"})
        return {
            "text": f"{icon} [Amortia] {alert.summary}",
            "blocks": [
                {"type": "section", "text": {"type": "mrkdwn", "text": f"{icon} *Amortia Alert:* {alert.summary}"}},
                {"type": "section", "fields": fields},
                {"type": "context", "elements": [{"type": "mrkdwn", "text": alert.reason}]},
            ],
        }

    if fmt == "pagerduty":
        pd_sev = "critical" if alert.severity == "critical" else ("warning" if alert.severity == "warning" else "info")
        return {
            "routing_key": routing_key or "",
            "event_action": "trigger",
            "dedup_key": f"amortia:{alert.agent_id}:{alert.event}:{alert.window or 'policy'}:{alert.threshold or 0}",
            "payload": {
                "summary": f"[Amortia] {alert.summary}",
                "source": "amortia-proxy",
                "severity": pd_sev,
                "custom_details": {
                    "agent_id": alert.agent_id,
                    "event": alert.event,
                    "decision": alert.decision,
                    "reason": alert.reason,
                    "window": alert.window,
                    "threshold": alert.threshold,
                    "current_value": alert.current_value,
                    "limit_value": alert.limit_value,
                    "utilization_pct": alert.utilization_pct,
                },
            },
        }

    return {
        "source": "amortia-proxy",
        "event": alert.event,
        "severity": alert.severity,
        "agent_id": alert.agent_id,
        "summary": alert.summary,
        "reason": alert.reason,
        "decision": alert.decision,
        "window": alert.window,
        "threshold": alert.threshold,
        "current_value": alert.current_value,
        "limit_value": alert.limit_value,
        "utilization_pct": alert.utilization_pct,
        "timestamp": alert.timestamp,
    }


class WebhookDispatcher:
    """Non-blocking, cooldown-deduplicated alert dispatcher for ``amortia-proxy``."""

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._lock = threading.RLock()
        self._last_sent: dict[tuple[str, str, str, str, float], float] = {}
        self._transport = transport
        self._pending_tasks: set[asyncio.Task[Any]] = set()

    def _should_send(self, cfg: WebhookConfig, resolved_url: str, alert: WebhookAlert, now: float) -> bool:
        if not resolved_url:
            return False
        if alert.event not in cfg.events:
            return False
        if (
            alert.event == "budget_warning"
            and alert.threshold is not None
            and not any(abs(alert.threshold - t) < 1e-6 for t in cfg.thresholds)
        ):
            return False
        dedup_key = (
            resolved_url,
            alert.agent_id,
            alert.event,
            alert.window or "",
            float(alert.threshold or 0.0),
        )
        with self._lock:
            prev = self._last_sent.get(dedup_key)
            if prev is not None and (now - prev) < cfg.cooldown_seconds:
                return False
            self._last_sent[dedup_key] = now
            return True

    async def deliver(self, webhooks: tuple[WebhookConfig, ...], alerts: list[WebhookAlert]) -> int:
        """Deliver eligible alerts asynchronously; returns count of HTTP posts attempted."""
        if not webhooks or not alerts:
            return 0
        now = time.time()
        sent = 0
        for alert in alerts:
            for cfg in webhooks:
                url = cfg.resolve_url()
                if not self._should_send(cfg, url, alert, now):
                    continue
                fmt = cfg.resolve_format(url)
                payload = format_webhook_payload(alert, fmt, routing_key=cfg.resolve_routing_key())
                body_bytes = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
                hdrs = {"Content-Type": "application/json", "User-Agent": "amortia-proxy/webhooks"}
                for hk, hv in cfg.headers.items():
                    hdrs[hk] = _expand_env(hv) if hv.startswith("$") else hv
                secret = cfg.resolve_secret()
                if secret:
                    sig = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
                    hdrs["X-Amortia-Signature"] = f"sha256={sig}"
                with suppress(Exception):
                    # Webhook delivery failures must never break live agent traffic
                    async with httpx.AsyncClient(
                        timeout=cfg.timeout_s, transport=self._transport
                    ) as client:
                        await client.post(url, content=body_bytes, headers=hdrs)
                    sent += 1
        return sent

    def fire_and_forget(self, webhooks: tuple[WebhookConfig, ...], alerts: list[WebhookAlert]) -> None:
        """Schedule asynchronous webhook delivery on the running event loop without adding request latency."""
        if not webhooks or not alerts:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self.deliver(webhooks, alerts))
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)

    async def drain(self) -> None:
        """Await any in-flight background webhook tasks (useful for graceful shutdown & tests)."""
        if not self._pending_tasks:
            return
        await asyncio.gather(*list(self._pending_tasks), return_exceptions=True)

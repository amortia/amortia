"""End-to-end tests for the v1.0.0 GA sprint:
- YAML shorthands (deployment, region for Vertex, aws_access_key_env) & apiVersion: amortia/v1
- AWS EventStream binary codec + Bedrock converse-stream -> OpenAI SSE translation
- Pre-first-byte streaming failover (Azure OpenAI 429 -> AWS Bedrock SigV4 converse-stream)
- Google Vertex AI regional streaming (:streamGenerateContent?alt=sse)
- Live FinOps Prometheus metrics (spend_usd_total, failovers_total, draining) & Grafana JSON accuracy
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from eth_account import Account
from fastapi import FastAPI, Request, Response
from fastapi.responses import StreamingResponse

from amortia.core.audit import AuditLedger, verify_audit_ledger
from amortia.core.cloud_auth import (
    AWSEventStreamDecoder,
    bedrock_converse_stream_event_to_openai_sse,
    encode_aws_eventstream_frame,
)
from amortia.core.policy import LocalPolicyEngine, PolicyConfig
from amortia.proxy.app import EconProxyState, create_proxy_app

PROVIDER_PK = "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"
PROVIDER_ADDR = Account.from_key(PROVIDER_PK).address
DUMMY_CONTRACT = "0x1111111111111111111111111111111111111111"
REPO_ROOT = Path(__file__).resolve().parents[1]


def test_yaml_shorthands_and_api_version_v1(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CUSTOM_AWS_AK", "AKIA_CUSTOM")
    monkeypatch.setenv("CUSTOM_AWS_SK", "SECRET_CUSTOM")
    cfg = PolicyConfig.from_dict(
        {
            "apiVersion": "amortia/v1",
            "upstreams": {
                "az": {
                    "provider": "azure_openai",
                    "base_url": "https://bank-ch.openai.azure.com",
                    "deployment": "gpt-4o-switzerland-north",
                    "models": ["gpt-4o*"],
                },
                "vx": {
                    "provider": "vertex_ai",
                    "region": "europe-west6",
                    "project_id": "bank-ch-prod",
                    "models": ["gemini-*"],
                },
                "br": {
                    "provider": "bedrock",
                    "region": "eu-central-2",
                    "aws_access_key_env": "CUSTOM_AWS_AK",
                    "aws_secret_key_env": "CUSTOM_AWS_SK",
                },
            },
        }
    )
    assert cfg.api_version == "amortia/v1"
    assert cfg.upstreams["az"].resolve_deployment("gpt-4o") == "gpt-4o-switzerland-north"
    assert cfg.upstreams["vx"].location == "europe-west6"
    assert cfg.upstreams["vx"].base_url == "https://europe-west6-aiplatform.googleapis.com"
    ak, sk, _ = cfg.upstreams["br"].resolve_aws_credentials()
    assert (ak, sk) == ("AKIA_CUSTOM", "SECRET_CUSTOM")

    with pytest.raises(ValueError, match="apiVersion"):
        PolicyConfig.from_dict({"apiVersion": "amortia/v99"})


def test_aws_eventstream_incremental_chunk_decoding() -> None:
    f1 = encode_aws_eventstream_frame("contentBlockDelta", {"delta": {"text": "Hello "}})
    f2 = encode_aws_eventstream_frame("contentBlockDelta", {"delta": {"text": "Zurich!"}})
    f3 = encode_aws_eventstream_frame("messageStop", {"stopReason": "end_turn"})
    f4 = encode_aws_eventstream_frame("metadata", {"usage": {"inputTokens": 300, "outputTokens": 80}})
    wire = f1 + f2 + f3 + f4

    decoder = AWSEventStreamDecoder()
    decoded: list[tuple[str, dict[str, Any]]] = []
    # Split wire across tiny 7-byte chunks to verify arbitrary TCP boundary handling
    for i in range(0, len(wire), 7):
        for hdrs, payload in decoder.feed(wire[i : i + 7]):
            decoded.append((hdrs[":event-type"], json.loads(payload.decode("utf-8"))))

    assert [ev for ev, _ in decoded] == [
        "contentBlockDelta",
        "contentBlockDelta",
        "messageStop",
        "metadata",
    ]
    sse_lines = [
        bedrock_converse_stream_event_to_openai_sse(ev, p, model_name="gpt-4o", req_id="br-1")
        for ev, p in decoded
    ]
    combined = b"".join(x for x in sse_lines if x).decode("utf-8")
    assert '"content":"Hello "' in combined
    assert '"content":"Zurich!"' in combined
    assert '"finish_reason":"end_turn"' in combined
    assert '"prompt_tokens":300,"completion_tokens":80' in combined


@pytest.mark.asyncio
async def test_streaming_pre_first_byte_failover_azure_to_bedrock_converse_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZ_KEY", "az-secret-ch")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAIOSFODNN7EXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY")

    seen: dict[str, Any] = {}
    upstream = FastAPI()

    @upstream.post("/azure/openai/deployments/{dep}/chat/completions")
    async def azure_fail(dep: str, req: Request) -> Response:
        seen["azure_dep"] = dep
        seen["azure_key"] = req.headers.get("api-key")
        return Response(content='{"error":"429"}', status_code=429, media_type="application/json")

    @upstream.post("/bedrock/model/{model_id:path}/converse-stream")
    async def bedrock_stream(model_id: str, req: Request) -> StreamingResponse:
        seen["bedrock_model"] = model_id
        seen["bedrock_sigv4"] = req.headers.get("authorization", "")

        async def _gen():
            yield encode_aws_eventstream_frame("contentBlockDelta", {"delta": {"text": "Hello "}})
            yield encode_aws_eventstream_frame("contentBlockDelta", {"delta": {"text": "Zurich!"}})
            yield encode_aws_eventstream_frame("messageStop", {"stopReason": "end_turn"})
            yield encode_aws_eventstream_frame(
                "metadata", {"usage": {"inputTokens": 300, "outputTokens": 80}}
            )

        return StreamingResponse(_gen(), media_type="application/vnd.amazon.eventstream")

    @upstream.post(
        "/vertex/v1/projects/{proj}/locations/{loc}/publishers/google/models/{model_act:path}"
    )
    async def vertex_stream(proj: str, loc: str, model_act: str, req: Request) -> StreamingResponse:
        seen["vertex"] = (proj, loc, model_act, req.headers.get("authorization"), req.query_params.get("alt"))

        async def _gen():
            yield (
                b'data: {"candidates":[{"content":{"parts":[{"text":"Gruezi from Vertex"}]}}],'
                b'"usageMetadata":{"promptTokenCount":250,"candidatesTokenCount":50}}\n\n'
            )

        return StreamingResponse(_gen(), media_type="text/event-stream")

    policy_cfg = PolicyConfig.from_dict(
        {
            "apiVersion": "amortia/v1",
            "require_api_key": True,
            "audit_hash_only": True,
            "api_keys": {
                "amk_v1_stream": {
                    "agent_id": "swiss-copilot",
                    "team": "wealth",
                    "cost_center": "cc-ch-1",
                }
            },
            "upstreams": {
                "azure_ch": {
                    "provider": "azure_openai",
                    "base_url": "http://upstream/azure",
                    "api_key_env": "AZ_KEY",
                    "deployment": "gpt-4o-ch",
                    "models": ["gpt-4o*"],
                    "fallbacks": ["bedrock_zh"],
                },
                "bedrock_zh": {
                    "provider": "bedrock",
                    "base_url": "http://upstream/bedrock",
                    "region": "eu-central-2",
                    "model_map": {"gpt-4o": "anthropic.claude-sonnet-4-20250514-v1:0"},
                },
                "vertex_zh": {
                    "provider": "vertex_ai",
                    "base_url": "http://upstream/vertex",
                    "region": "europe-west6",
                    "project_id": "ch-bank-prod",
                    "api_key": "ya29.fake-vertex-oauth-token",
                    "models": ["gemini-*"],
                },
            },
        }
    )

    audit_path = tmp_path / "v100_stream_audit.jsonl"
    state = EconProxyState(
        upstream_url="http://upstream",
        provider_private_key=PROVIDER_PK,
        chain_id=31337,
        settlement_contract=DUMMY_CONTRACT,
        metering_mode="cost_plus",
        audit_ledger=AuditLedger(audit_path),
        policy_engine=LocalPolicyEngine(policy_cfg),
    )
    proxy_app = create_proxy_app(state, upstream_transport=httpx.ASGITransport(app=upstream))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy"
    ) as client:
        # 1. OpenAI stream hits Azure (using deployment shorthand!), gets 429, fails over pre-first-byte to Bedrock converse-stream
        r1 = await client.post(
            "/v1/chat/completions",
            headers={
                "Authorization": "Bearer amk_v1_stream",
                "X-Amortia-User-Id": "alice@bank.ch",
                "X-Amortia-Session-Id": "sess-stream-1",
            },
            json={
                "model": "gpt-4o",
                "stream": True,
                "messages": [{"role": "user", "content": "Say hello"}],
            },
        )
        assert r1.status_code == 200
        assert r1.headers["x-amortia-upstream"] == "bedrock_zh"
        assert r1.headers["x-amortia-failover-from"] == "azure_ch"
        assert r1.headers["x-amortia-streaming"] == "bedrock-converse-sse-v1"
        assert r1.headers["x-amortia-user-id"] == "alice@bank.ch"
        assert seen["azure_dep"] == "gpt-4o-ch"
        assert seen["azure_key"] == "az-secret-ch"
        assert seen["bedrock_model"] == "anthropic.claude-sonnet-4-20250514-v1:0"
        assert seen["bedrock_sigv4"].startswith("AWS4-HMAC-SHA256 ")
        assert '"content":"Hello "' in r1.text
        assert '"content":"Zurich!"' in r1.text
        assert "data: [DONE]" in r1.text

        # 2. Gemini streaming routes directly to Vertex AI europe-west6 with OAuth Bearer token
        r2 = await client.post(
            "/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse",
            headers={"x-goog-api-key": "amk_v1_stream"},
            json={"contents": [{"parts": [{"text": "Hello Vertex"}]}]},
        )
        assert r2.status_code == 200
        assert r2.headers["x-amortia-upstream"] == "vertex_zh"
        assert seen["vertex"] == (
            "ch-bank-prod",
            "europe-west6",
            "gemini-2.5-pro:streamGenerateContent",
            "Bearer ya29.fake-vertex-oauth-token",
            "sse",
        )
        assert "Gruezi from Vertex" in r2.text

        # 3. Verify new v1.0 Prometheus metrics are live on /metrics
        m = await client.get("/metrics")
        assert m.status_code == 200
        assert 'amortia_proxy_failovers_total{from_upstream="azure_ch",to_upstream="bedrock_zh"} 1' in m.text
        assert 'amortia_proxy_spend_usd_total{agent_id="swiss-copilot",model="gpt-4o",upstream="openai"}' in m.text
        assert "amortia_proxy_draining 0" in m.text

    report = verify_audit_ledger(audit_path)
    assert report.valid is True
    assert report.total_records == 2
    assert report.verified_receipts == 2


def test_grafana_dashboard_and_prometheus_rule_metrics_match_exporter() -> None:
    dash_path = REPO_ROOT / "deploy" / "grafana" / "amortia-overview.json"
    rule_path = REPO_ROOT / "charts" / "amortia-proxy" / "templates" / "prometheusrule.yaml"
    assert dash_path.exists()
    assert rule_path.exists()

    dash = json.loads(dash_path.read_text(encoding="utf-8"))
    assert len(dash["panels"]) >= 8

    # Collect all amortia_proxy_* metric names referenced in Grafana + PrometheusRule
    # and enforce unique refIds per panel (Grafana drops duplicate refIds!)
    referenced: set[str] = set()
    for panel in dash["panels"]:
        targets = panel.get("targets", [])
        ref_ids = [t.get("refId") for t in targets]
        assert len(ref_ids) == len(set(ref_ids)), f"Duplicate refIds in panel {panel.get('title')!r}: {ref_ids}"
        for tgt in targets:
            referenced.update(re.findall(r"amortia_proxy_[a-z0-9_]+", tgt.get("expr", "")))
    referenced.update(re.findall(r"amortia_proxy_[a-z0-9_]+", rule_path.read_text(encoding="utf-8")))

    metrics_src = (REPO_ROOT / "packages" / "amortia" / "proxy" / "metrics.py").read_text(encoding="utf-8")
    for metric in referenced:
        base = metric.removesuffix("_bucket").removesuffix("_sum").removesuffix("_count")
        assert base in metrics_src, f"Metric {metric!r} referenced in dashboard/alert missing from metrics.py"

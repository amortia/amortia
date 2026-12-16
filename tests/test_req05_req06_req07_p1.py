"""Tests for REQ-05 (Failover & Circuit Breaker), REQ-06 (Azure/Vertex/Bedrock SigV4) & REQ-07 (FinOps CLI + Postgres Policy)."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from amortia.core.audit import main as audit_cli_main
from amortia.core.audit import summarize_audit_ledger, verify_audit_ledger
from amortia.core.cloud_auth import sign_aws_sigv4
from amortia.core.policy import LocalPolicyEngine, PolicyConfig
from amortia.proxy.app import EconProxyState, create_proxy_app

PROVIDER_PK = "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"
DUMMY_CONTRACT = "0x0000000000000000000000000000000000001234"


# ---------------------------------------------------------------------------
# REQ-05: Automatic Multi-Upstream Failover + Model Rewrite + Circuit Breaker
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_req05_failover_model_rewrite_and_circuit_breaker(tmp_path: Path) -> None:
    hits = {"primary": 0, "backup": 0}
    backup_models: list[str] = []
    mock_app = FastAPI()

    @mock_app.post("/primary/v1/chat/completions")
    async def primary_overloaded(req: Request) -> JSONResponse:
        hits["primary"] += 1
        return JSONResponse(status_code=529, content={"error": "overloaded"})

    @mock_app.post("/backup/v1/chat/completions")
    async def backup_ok(req: Request) -> JSONResponse:
        hits["backup"] += 1
        body = await req.json()
        backup_models.append(str(body.get("model")))
        return JSONResponse(
            {
                "id": f"fb_{hits['backup']}",
                "model": body["model"],
                "choices": [{"message": {"role": "assistant", "content": "served-by-backup"}}],
                "usage": {"prompt_tokens": 500, "completion_tokens": 100},
            }
        )

    policy_file = tmp_path / "amortia.yaml"
    policy_file.write_text(
        """
mode: enforce
upstreams:
  primary_llm:
    provider: openai
    base_url: http://up.local/primary/v1
    models: ["gpt-4o*"]
    fallback: backup_llm
    circuit_breaker_threshold: 2
    circuit_breaker_cooldown_s: 60
  backup_llm:
    provider: openai
    base_url: http://up.local/backup/v1
    model_map:
      gpt-4o: openai/gpt-4o-backup
agents:
  default:
    max_spend_usd_per_hour: 10.0
""",
        encoding="utf-8",
    )

    audit_path = tmp_path / "failover.jsonl"
    state = EconProxyState(
        upstream_url="http://up.local",
        provider_private_key=PROVIDER_PK,
        settlement_contract=DUMMY_CONTRACT,
        chain_id=84532,
        metering_mode="cost_plus",
        policy_file=str(policy_file),
        audit_sink_url=str(audit_path),
    )
    proxy_app = create_proxy_app(state, upstream_transport=httpx.ASGITransport(app=mock_app))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy.local") as client:
        payload = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}

        # Call 1 & 2: hit primary (529), fail over cleanly to backup with rewritten model!
        for _ in range(2):
            r = await client.post("/v1/chat/completions", json=payload)
            assert r.status_code == 200
            assert r.headers["X-Amortia-Upstream"] == "backup_llm"
            assert r.headers["X-Amortia-Failover-From"] == "primary_llm"
        assert hits == {"primary": 2, "backup": 2}
        assert backup_models == ["openai/gpt-4o-backup", "openai/gpt-4o-backup"]

        # Call 3: primary circuit is NOW OPEN (threshold=2) -> goes STRAIGHT to backup with 0 primary hits!
        r3 = await client.post("/v1/chat/completions", json=payload)
        assert r3.status_code == 200
        assert r3.headers["X-Amortia-Upstream"] == "backup_llm"
        assert hits == {"primary": 2, "backup": 3}

    rep = verify_audit_ledger(audit_path)
    assert rep.valid and rep.total_records == 3


# ---------------------------------------------------------------------------
# REQ-06: Enterprise Cloud IAM Upstreams (Azure OpenAI, Vertex AI & AWS Bedrock)
# ---------------------------------------------------------------------------


def test_req06_aws_sigv4_deterministic_signature() -> None:
    fixed_dt = dt.datetime(2026, 12, 16, 12, 0, 0, tzinfo=dt.UTC)
    hdrs = sign_aws_sigv4(
        method="POST",
        url="https://bedrock-runtime.eu-central-2.amazonaws.com/model/anthropic.claude-sonnet-4-v1:0/converse",
        body=b'{"messages":[]}',
        region="eu-central-2",
        service="bedrock",
        access_key="AKIAIOSFODNN7EXAMPLE",
        secret_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        session_token="FwoGZXIvYXdzEBYaDExample",
        extra_headers={"Content-Type": "application/json"},
        now_utc=fixed_dt,
    )
    assert hdrs["X-Amz-Date"] == "20261216T120000Z"
    assert hdrs["X-Amz-Security-Token"] == "FwoGZXIvYXdzEBYaDExample"
    assert hdrs["Authorization"].startswith(
        "AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20261216/eu-central-2/bedrock/aws4_request,"
    )
    assert "SignedHeaders=content-type;host;x-amz-content-sha256;x-amz-date;x-amz-security-token" in hdrs["Authorization"]


@pytest.mark.asyncio
async def test_req06_azure_openai_vertex_ai_and_aws_bedrock_routing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_AZ_KEY", "az-zurich-secret-key")
    monkeypatch.setenv("TEST_VERTEX_TOK", "ya29.zurich-vertex-oauth")
    monkeypatch.setenv("TEST_AWS_AK", "AKIAEXAMPLE123456789")
    monkeypatch.setenv("TEST_AWS_SK", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY")

    captured: list[dict[str, Any]] = []
    cloud_mock = FastAPI()

    @cloud_mock.post("/azure/openai/deployments/{deployment}/chat/completions")
    async def mock_azure(req: Request, deployment: str) -> JSONResponse:
        captured.append(
            {
                "cloud": "azure",
                "deployment": deployment,
                "api_version": req.query_params.get("api-version"),
                "api_key": req.headers.get("api-key"),
            }
        )
        return JSONResponse(
            {
                "id": "az_1",
                "model": "gpt-4o",
                "choices": [{"message": {"role": "assistant", "content": "Hello from Azure Switzerland North"}}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 200},
            }
        )

    @cloud_mock.post("/vertex/v1/projects/{project}/locations/{location}/publishers/google/models/{model_and_action:path}")
    async def mock_vertex(req: Request, project: str, location: str, model_and_action: str) -> JSONResponse:
        captured.append(
            {
                "cloud": "vertex",
                "project": project,
                "location": location,
                "model_and_action": model_and_action,
                "auth": req.headers.get("authorization"),
            }
        )
        return JSONResponse(
            {
                "responseId": "vtx_1",
                "candidates": [{"content": {"parts": [{"text": "Hello from Vertex Zurich"}]}}],
                "usageMetadata": {"promptTokenCount": 800, "candidatesTokenCount": 150, "thoughtsTokenCount": 50},
            }
        )

    @cloud_mock.post("/bedrock/model/{model_id:path}/converse")
    async def mock_bedrock(req: Request, model_id: str) -> JSONResponse:
        body = await req.json()
        captured.append(
            {
                "cloud": "bedrock",
                "model_id": model_id,
                "auth": req.headers.get("authorization"),
                "amz_date": req.headers.get("x-amz-date"),
                "messages": body.get("messages"),
            }
        )
        return JSONResponse(
            {
                "output": {"message": {"role": "assistant", "content": [{"text": "Hello from AWS Bedrock Zurich"}]}},
                "stopReason": "end_turn",
                "usage": {"inputTokens": 600, "outputTokens": 120},
            }
        )

    policy_file = tmp_path / "amortia.yaml"
    policy_file.write_text(
        """
mode: enforce
audit_hash_only: true
upstreams:
  azure_ch:
    provider: azure_openai
    base_url: http://cloud.local/azure
    api_key_env: TEST_AZ_KEY
    api_version: "2024-10-21"
    models: ["gpt-*"]
    deployment_map:
      gpt-4o: my-zurich-gpt4o
  vertex_ch:
    provider: vertex_ai
    base_url: http://cloud.local/vertex
    project_id: finma-prod-ch
    location: europe-west6
    api_key_env: TEST_VERTEX_TOK
    models: ["gemini-*"]
  bedrock_ch:
    provider: bedrock
    base_url: http://cloud.local/bedrock
    aws_region: eu-central-2
    aws_access_key_id_env: TEST_AWS_AK
    aws_secret_access_key_env: TEST_AWS_SK
    models: ["bedrock-*"]
    model_map:
      bedrock-claude: anthropic.claude-sonnet-4-v1:0
agents:
  default:
    max_spend_usd_per_hour: 10.0
""",
        encoding="utf-8",
    )

    pq_path = tmp_path / "cloud_iam_audit.parquet"
    pytest.importorskip("pyarrow.parquet")
    state = EconProxyState(
        upstream_url="http://cloud.local",
        provider_private_key=PROVIDER_PK,
        settlement_contract=DUMMY_CONTRACT,
        chain_id=84532,
        metering_mode="cost_plus",
        policy_file=str(policy_file),
        audit_sink_url=str(pq_path),
    )
    proxy_app = create_proxy_app(state, upstream_transport=httpx.ASGITransport(app=cloud_mock))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy.local") as client:
        # 1. Azure OpenAI regional deployment
        r_az = await client.post(
            "/v1/chat/completions",
            headers={"X-Amortia-Team": "banking-ch", "X-Amortia-User-Id": "u_zurich_1"},
            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi azure"}]},
        )
        assert r_az.status_code == 200
        assert r_az.headers["X-Amortia-Upstream"] == "azure_ch"
        assert captured[-1] == {
            "cloud": "azure",
            "deployment": "my-zurich-gpt4o",
            "api_version": "2024-10-21",
            "api_key": "az-zurich-secret-key",
        }

        # 2. Google Vertex AI Zurich (europe-west6)
        r_vtx = await client.post(
            "/v1beta/models/gemini-2.5-pro:generateContent",
            headers={"X-Amortia-Team": "banking-ch", "X-Amortia-User-Id": "u_zurich_2"},
            json={"contents": [{"parts": [{"text": "hi vertex"}]}]},
        )
        assert r_vtx.status_code == 200
        assert r_vtx.headers["X-Amortia-Upstream"] == "vertex_ch"
        assert captured[-1]["project"] == "finma-prod-ch"
        assert captured[-1]["location"] == "europe-west6"
        assert captured[-1]["auth"] == "Bearer ya29.zurich-vertex-oauth"

        # 3. AWS Bedrock Converse with SigV4 (eu-central-2)
        r_br = await client.post(
            "/v1/chat/completions",
            headers={"X-Amortia-Team": "risk-ch", "X-Amortia-User-Id": "u_zurich_1"},
            json={"model": "bedrock-claude", "messages": [{"role": "user", "content": "hi bedrock"}]},
        )
        assert r_br.status_code == 200
        assert r_br.headers["X-Amortia-Upstream"] == "bedrock_ch"
        assert r_br.json()["choices"][0]["message"]["content"] == "Hello from AWS Bedrock Zurich"
        assert r_br.json()["usage"]["prompt_tokens"] == 600
        assert r_br.json()["usage"]["completion_tokens"] == 120
        assert captured[-1]["model_id"] == "anthropic.claude-sonnet-4-v1:0"
        assert "eu-central-2/bedrock/aws4_request" in captured[-1]["auth"]

    state.graceful_shutdown()
    assert verify_audit_ledger(pq_path).valid

    # Also test REQ-07 FinOps `summarize_audit_ledger` & `amortia-audit summary` CLI on this Parquet!
    by_team = summarize_audit_ledger(pq_path, group_by="team")
    assert by_team["total_records"] == 3
    team_map = {g["key"]: g for g in by_team["groups"]}
    assert team_map["banking-ch"]["calls"] == 2
    assert team_map["risk-ch"]["calls"] == 1

    by_user = summarize_audit_ledger(pq_path, group_by="user")
    user_map = {g["key"]: g for g in by_user["groups"]}
    assert user_map["u_zurich_1"]["calls"] == 2
    assert user_map["u_zurich_2"]["calls"] == 1


def test_req07_amortia_audit_summary_cli_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Build a 2-record JSONL ledger and invoke `amortia-audit summary --by model --json`
    rec_base = {
        "index": 0,
        "recorded_at": 1700000000,
        "protocol": "openai",
        "endpoint": "https://api.openai.com/v1/chat/completions",
        "agent_did": None,
        "chain_id": 84532,
        "settlement_contract": DUMMY_CONTRACT,
        "task_hash": "0x" + "1" * 64,
        "output_hash": "0x" + "2" * 64,
        "voucher": None,
        "receipt": {"actual_cost": 4000, "client": "eng-bot", "provider": DUMMY_CONTRACT},
        "prev_record_hash": "0x" + "0" * 64,
        "record_hash": "0x" + "3" * 64,
        "l2_tx_hash": None,
        "metadata": {
            "agent_id": "eng-bot",
            "model": "claude-sonnet-4-5",
            "team": "platform",
            "input_tokens": 1000,
            "output_tokens": 200,
            "cached_tokens": 400,
            "cost_usd": 0.004,
        },
    }
    ledger_file = tmp_path / "finops.jsonl"
    ledger_file.write_text(json.dumps(rec_base) + "\n", encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        audit_cli_main(["summary", str(ledger_file), "--by", "model", "--json"])
    assert exc.value.code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["total_cost_usd"] == pytest.approx(0.004)
    assert out["groups"][0]["key"] == "claude-sonnet-4-5"
    assert out["groups"][0]["cached_tokens"] == 400


# ---------------------------------------------------------------------------
# REQ-07b: PostgreSQL-Backed Distributed Policy Counters Across Replicas
# ---------------------------------------------------------------------------


class _SQLiteBackedFakePostgresStore:
    """Minimal DB-API shim translating Postgres %s placeholders & BIGSERIAL to SQLite for unit tests."""

    def __init__(self, db_path: Path) -> None:
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)

    @contextmanager
    def _acquire_conn(self):
        class _CurWrap:
            def __init__(self, raw):
                self._raw = raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self._raw.close()

            def execute(self, sql: str, params: tuple[Any, ...] = ()):
                q = sql.replace("BIGSERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT").replace("%s", "?")
                return self._raw.execute(q, params)

            def fetchone(self):
                return self._raw.fetchone()

        class _ConnWrap:
            def __init__(self, c):
                self._c = c

            def cursor(self):
                return _CurWrap(self._c.cursor())

            def commit(self):
                self._c.commit()

        yield _ConnWrap(self._conn)


def test_req07_postgres_distributed_policy_counters_across_replicas(tmp_path: Path) -> None:
    pg_store = _SQLiteBackedFakePostgresStore(tmp_path / "shared_pg.db")
    cfg = PolicyConfig.from_dict(
        {"agents": {"pg-agent": {"max_spend_usd_per_hour": 1.00, "max_calls_per_minute": 3}}}
    )
    pod_a = LocalPolicyEngine(cfg, postgres_store=pg_store)
    pod_b = LocalPolicyEngine(cfg, postgres_store=pg_store)
    assert pod_a.is_distributed and pod_a.counter_backend == "postgres"

    assert pod_a.authorize("pg-agent", estimated_usd=0.65).allowed is True
    pod_a.record_usage("pg-agent", actual_usd=0.65, actual_tokens=1200)

    # Pod B immediately sees Pod A's $0.65 spend in Postgres and blocks $0.45 (> $1.00 cap)!
    dec_b = pod_b.authorize("pg-agent", estimated_usd=0.45)
    assert dec_b.allowed is False
    assert dec_b.decision == "BLOCK_HOURLY_BUDGET"
    assert dec_b.remaining_hour_usd == pytest.approx(0.35, abs=1e-4)

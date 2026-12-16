"""Tests for REQ-01: OpenAI /v1/embeddings, /v1/images/generations & /v1/audio/* passthrough."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from amortia.core.audit import verify_audit_ledger
from amortia.core.metering import extract_upstream_cost_wei, extract_usage
from amortia.proxy.app import EconProxyState, create_proxy_app

PROVIDER_PK = "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"
DUMMY_CONTRACT = "0x0000000000000000000000000000000000001234"


def _build_media_mock() -> tuple[FastAPI, list[dict[str, Any]]]:
    captured: list[dict[str, Any]] = []
    app = FastAPI()

    @app.post("/v1/embeddings")
    async def mock_embeddings(req: Request) -> JSONResponse:
        b = await req.json()
        captured.append({"path": "/v1/embeddings", "auth": req.headers.get("authorization"), "model": b.get("model")})
        return JSONResponse(
            {
                "object": "list",
                "model": b["model"],
                "data": [{"object": "embedding", "index": 0, "embedding": [0.01, -0.02, 0.03]}],
                "usage": {"prompt_tokens": 10_000, "total_tokens": 10_000},
            }
        )

    @app.post("/v1/images/generations")
    async def mock_images(req: Request) -> JSONResponse:
        b = await req.json()
        captured.append({"path": "/v1/images/generations", "auth": req.headers.get("authorization"), "model": b.get("model")})
        n = int(b.get("n") or 1)
        return JSONResponse({"created": 1700000000, "data": [{"url": f"https://img/{i}.png"} for i in range(n)]})

    @app.post("/v1/audio/speech")
    async def mock_speech(req: Request) -> Response:
        b = await req.json()
        captured.append({"path": "/v1/audio/speech", "auth": req.headers.get("authorization"), "model": b.get("model")})
        return Response(content=b"ID3\x03\x00fake-mp3-audio-bytes", media_type="audio/mpeg")

    @app.post("/v1/audio/transcriptions")
    async def mock_transcriptions(req: Request) -> JSONResponse:
        raw = await req.body()
        captured.append(
            {
                "path": "/v1/audio/transcriptions",
                "auth": req.headers.get("authorization"),
                "content_type": req.headers.get("content-type"),
                "has_wav_bytes": b"FAKE-WAV-DATA" in raw,
            }
        )
        return JSONResponse({"text": "Hello from Whisper", "duration": 60.0})

    @app.post("/v1/audio/translations")
    async def mock_translations(req: Request) -> JSONResponse:
        raw = await req.body()
        captured.append(
            {
                "path": "/v1/audio/translations",
                "auth": req.headers.get("authorization"),
                "has_wav_bytes": b"FAKE-WAV-DATA" in raw,
            }
        )
        return JSONResponse({"text": "Translated hello", "duration": 30.0})

    return app, captured


def test_embedding_usage_and_cost_extraction() -> None:
    resp = {
        "model": "text-embedding-3-small",
        "usage": {"prompt_tokens": 50_000, "total_tokens": 50_000},
    }
    u = extract_usage({}, resp)
    assert u.input_tokens == 50_000
    assert u.output_tokens == 0  # Embeddings must NOT default to 10 output tokens
    cost_wei = extract_upstream_cost_wei(upstream_headers={}, resp_json=resp, usage=u)
    # 50,000 * $0.02 / 1,000,000 = $0.001000 = 1,000 micro-USDC
    assert cost_wei == 1_000


@pytest.mark.asyncio
async def test_req01_embeddings_images_and_audio_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("pyarrow.parquet")
    monkeypatch.setenv("TEST_OAI_KEY", "sk-real-openai-media-secret")

    policy_file = tmp_path / "amortia.yaml"
    policy_file.write_text(
        """
mode: enforce
default_action: deny
require_api_key: true
audit_hash_only: true
api_keys:
  amk_rag_01:
    agent_id: rag-pipeline
    team: search
upstreams:
  openai:
    provider: openai
    base_url: http://mock-media.local/v1
    api_key_env: TEST_OAI_KEY
    models: ["text-embedding-*", "dall-e-*", "tts-*", "whisper-*"]
    default: true
agents:
  rag-pipeline:
    max_spend_usd_per_hour: 5.0
    allowed_models: ["text-embedding-3-small", "dall-e-3", "tts-1", "whisper-1"]
""",
        encoding="utf-8",
    )

    upstream_app, captured = _build_media_mock()
    audit_path = tmp_path / "media_audit.parquet"

    state = EconProxyState(
        upstream_url="http://mock-media.local/v1",
        provider_private_key=PROVIDER_PK,
        settlement_contract=DUMMY_CONTRACT,
        chain_id=84532,
        metering_mode="cost_plus",
        policy_file=str(policy_file),
        audit_sink_url=str(audit_path),
    )
    proxy_app = create_proxy_app(state, upstream_transport=httpx.ASGITransport(app=upstream_app))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy.local") as client:
        hdr = {"Authorization": "Bearer amk_rag_01"}

        # 1. /v1/embeddings (allowed model -> 200 OK, exact $0.000200, 0 output tokens)
        r_emb = await client.post(
            "/v1/embeddings",
            headers=hdr,
            json={"model": "text-embedding-3-small", "input": "Amortia spend firewall for RAG"},
        )
        assert r_emb.status_code == 200
        assert r_emb.headers["X-Amortia-Input-Tokens"] == "10000"
        assert r_emb.headers["X-Amortia-Output-Tokens"] == "0"
        assert r_emb.headers["X-Amortia-Cost-Usd"] == "0.000200"
        assert "X-PAYMENT-RESPONSE" in r_emb.headers
        assert captured[-1]["auth"] == "Bearer sk-real-openai-media-secret"

        # Denied embedding model -> 403 BLOCK_MODEL_DENIED
        r_emb_deny = await client.post(
            "/v1/embeddings",
            headers=hdr,
            json={"model": "text-embedding-3-large", "input": "blocked"},
        )
        assert r_emb_deny.status_code == 403
        assert r_emb_deny.headers["X-Amortia-Decision"] == "BLOCK_MODEL_DENIED"

        # 2. /v1/images/generations (dall-e-3, n=2 -> $0.080000)
        r_img = await client.post(
            "/v1/images/generations",
            headers=hdr,
            json={"model": "dall-e-3", "prompt": "Architecture diagram", "n": 2},
        )
        assert r_img.status_code == 200
        assert len(r_img.json()["data"]) == 2
        assert r_img.headers["X-Amortia-Cost-Usd"] == "0.080000"
        assert "X-PAYMENT-RESPONSE" in r_img.headers

        # 3. /v1/audio/speech (binary MP3 passthrough, 1000 chars @ $15/1M = $0.015000)
        r_tts = await client.post(
            "/v1/audio/speech",
            headers=hdr,
            json={"model": "tts-1", "voice": "alloy", "input": "a" * 1000},
        )
        assert r_tts.status_code == 200
        assert r_tts.content == b"ID3\x03\x00fake-mp3-audio-bytes"
        assert r_tts.headers["X-Amortia-Input-Chars"] == "1000"
        assert r_tts.headers["X-Amortia-Cost-Usd"] == "0.015000"
        assert "X-PAYMENT-RESPONSE" in r_tts.headers

        # 4. /v1/audio/transcriptions (multipart/form-data preserving audio bytes, 60s @ $0.006/min)
        r_stt = await client.post(
            "/v1/audio/transcriptions",
            headers=hdr,
            data={"model": "whisper-1", "response_format": "verbose_json"},
            files={"file": ("clip.wav", b"FAKE-WAV-DATA-1234", "audio/wav")},
        )
        assert r_stt.status_code == 200
        assert r_stt.json()["text"] == "Hello from Whisper"
        assert r_stt.headers["X-Amortia-Cost-Usd"] == "0.006000"
        assert captured[-1]["has_wav_bytes"] is True

        # 5. /v1/audio/translations (30s @ $0.006/min = $0.003000)
        r_tr = await client.post(
            "/v1/audio/translations",
            headers=hdr,
            data={"model": "whisper-1"},
            files={"file": ("clip.wav", b"FAKE-WAV-DATA-5678", "audio/wav")},
        )
        assert r_tr.status_code == 200
        assert r_tr.headers["X-Amortia-Cost-Usd"] == "0.003000"
        assert captured[-1]["has_wav_bytes"] is True

    # Flush Parquet and verify all 5 zero-crypto signed receipts offline!
    state.graceful_shutdown()
    rep = verify_audit_ledger(audit_path)
    assert rep.valid, f"Media audit verification failed: {rep.errors}"
    assert rep.total_records == 5
    assert rep.verified_receipts == 5

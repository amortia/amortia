"""Zero-dependency Enterprise Cloud IAM Upstreams: AWS Bedrock SigV4, Azure OpenAI & Google Vertex AI.

Allows regulated EU/Swiss enterprises to route standard OpenAI, Anthropic, and Gemini SDK calls
through regional cloud endpoints (e.g. Azure Switzerland North, GCP ``europe-west6`` Zurich,
AWS Bedrock ``eu-central-2`` Zurich) without adding heavyweight cloud SDK dependencies.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import os
from typing import Any
from urllib.parse import quote, urlsplit


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def sign_aws_sigv4(
    *,
    method: str,
    url: str,
    body: bytes,
    region: str,
    service: str = "bedrock",
    access_key: str,
    secret_key: str,
    session_token: str | None = None,
    extra_headers: dict[str, str] | None = None,
    now_utc: dt.datetime | None = None,
) -> dict[str, str]:
    """Compute AWS Signature Version 4 (``AWS4-HMAC-SHA256``) headers using stdlib only."""
    now = now_utc or dt.datetime.now(dt.UTC)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")

    parsed = urlsplit(url)
    host = parsed.netloc
    # AWS SigV4 requires double-encoding for non-S3 services on path segments with colons (e.g. bedrock model IDs)
    raw_path = parsed.path or "/"
    canonical_uri = quote(raw_path, safe="/-_.~")
    canonical_querystring = parsed.query

    payload_hash = hashlib.sha256(body).hexdigest()
    hdrs: dict[str, str] = {
        "host": host,
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_hash,
    }
    if session_token:
        hdrs["x-amz-security-token"] = session_token
    if extra_headers:
        for k, v in extra_headers.items():
            lk = k.lower().strip()
            if lk not in ("authorization",):
                hdrs[lk] = v.strip()

    sorted_keys = sorted(hdrs.keys())
    canonical_headers = "".join(f"{k}:{hdrs[k]}\n" for k in sorted_keys)
    signed_headers = ";".join(sorted_keys)

    canonical_request = (
        f"{method.upper()}\n{canonical_uri}\n{canonical_querystring}\n"
        f"{canonical_headers}\n{signed_headers}\n{payload_hash}"
    )
    credential_scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = (
        f"AWS4-HMAC-SHA256\n{amz_date}\n{credential_scope}\n"
        f"{hashlib.sha256(canonical_request.encode()).hexdigest()}"
    )

    k_date = _hmac_sha256(f"AWS4{secret_key}".encode(), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    k_signing = _hmac_sha256(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    auth_header = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )

    out_headers = dict(extra_headers or {})
    out_headers["X-Amz-Date"] = amz_date
    out_headers["X-Amz-Content-Sha256"] = payload_hash
    out_headers["Authorization"] = auth_header
    if session_token:
        out_headers["X-Amz-Security-Token"] = session_token
    return out_headers


def resolve_vertex_access_token(explicit_token: str | None = None) -> str | None:
    """Resolve a Google Vertex AI OAuth2 bearer token (explicit, env, or google-auth ADC)."""
    if explicit_token and explicit_token.strip():
        return explicit_token.strip()
    for env_name in ("GOOGLE_OAUTH_ACCESS_TOKEN", "VERTEX_ACCESS_TOKEN"):
        val = os.environ.get(env_name, "").strip()
        if val:
            return val
    try:
        import google.auth  # type: ignore[import-not-found]
        from google.auth.transport.requests import Request as GoogleAuthRequest  # type: ignore[import-not-found]

        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        if not creds.valid:
            creds.refresh(GoogleAuthRequest())
        return str(creds.token) if creds.token else None
    except Exception:  # noqa: BLE001
        return None


def build_azure_openai_url(
    base_url: str,
    endpoint_path: str,
    *,
    deployment: str,
    api_version: str = "2024-10-21",
) -> tuple[str, dict[str, str]]:
    """Build an Azure OpenAI regional deployment URL + ``api-version`` query param."""
    sub = endpoint_path.lstrip("/").removeprefix("v1/")
    base = base_url.rstrip("/")
    url = f"{base}/openai/deployments/{quote(deployment, safe='')}/{sub}"
    return url, {"api-version": api_version}


def build_vertex_ai_url(
    base_url: str,
    *,
    project_id: str,
    location: str,
    model_name: str,
    action: str = "generateContent",
    publisher: str = "google",
) -> str:
    """Build a Google Cloud Vertex AI regional endpoint URL (e.g. ``europe-west6`` Zurich)."""
    base = base_url.rstrip("/") if base_url else f"https://{location}-aiplatform.googleapis.com"
    return (
        f"{base}/v1/projects/{quote(project_id, safe='')}/locations/{quote(location, safe='')}"
        f"/publishers/{publisher}/models/{quote(model_name, safe='.-_')}:{action}"
    )


def openai_to_bedrock_converse(body: dict[str, Any]) -> dict[str, Any]:
    """Translate an OpenAI ``/v1/chat/completions`` request body into AWS Bedrock Converse format."""
    messages_out: list[dict[str, Any]] = []
    system_blocks: list[dict[str, str]] = []
    for msg in body.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").lower()
        raw_content = msg.get("content", "")
        if isinstance(raw_content, list):
            text_parts = [
                str(p.get("text", ""))
                for p in raw_content
                if isinstance(p, dict) and p.get("type") == "text"
            ]
            text = "\n".join(text_parts)
        else:
            text = str(raw_content)
        if role == "system":
            system_blocks.append({"text": text})
        else:
            b_role = "assistant" if role == "assistant" else "user"
            messages_out.append({"role": b_role, "content": [{"text": text}]})

    req: dict[str, Any] = {"messages": messages_out}
    if system_blocks:
        req["system"] = system_blocks
    inf_cfg: dict[str, Any] = {}
    if body.get("max_tokens") or body.get("max_completion_tokens"):
        inf_cfg["maxTokens"] = int(body.get("max_tokens") or body.get("max_completion_tokens"))
    if body.get("temperature") is not None:
        inf_cfg["temperature"] = float(body["temperature"])
    if body.get("top_p") is not None:
        inf_cfg["topP"] = float(body["top_p"])
    if inf_cfg:
        req["inferenceConfig"] = inf_cfg
    return req


def bedrock_converse_to_openai(resp: dict[str, Any], *, model_name: str, req_id: str) -> dict[str, Any]:
    """Translate an AWS Bedrock Converse JSON response back into standard OpenAI chat format."""
    msg = ((resp.get("output") or {}).get("message") or {})
    content_blocks = msg.get("content") or []
    text = "".join(str(b.get("text", "")) for b in content_blocks if isinstance(b, dict))
    usage = resp.get("usage") or {}
    in_tok = int(usage.get("inputTokens") or 0)
    out_tok = int(usage.get("outputTokens") or 0)
    return {
        "id": req_id,
        "object": "chat.completion",
        "model": model_name,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": str(resp.get("stopReason") or "stop"),
            }
        ],
        "usage": {
            "prompt_tokens": in_tok,
            "completion_tokens": out_tok,
            "total_tokens": in_tok + out_tok,
        },
    }

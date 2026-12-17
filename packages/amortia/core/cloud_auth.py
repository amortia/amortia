"""Zero-dependency Enterprise Cloud IAM Upstreams: AWS Bedrock SigV4, Azure OpenAI & Google Vertex AI.

Allows regulated EU/Swiss enterprises to route standard OpenAI, Anthropic, and Gemini SDK calls
through regional cloud endpoints (e.g. Azure Switzerland North, GCP ``europe-west6`` Zurich,
AWS Bedrock ``eu-central-2`` Zurich) without adding heavyweight cloud SDK dependencies.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import os
import struct
import zlib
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


def encode_aws_eventstream_frame(
    event_type: str,
    payload: dict[str, Any] | bytes,
    *,
    message_type: str = "event",
    content_type: str = "application/json",
) -> bytes:
    """Encode a valid AWS ``application/vnd.amazon.eventstream`` binary frame (stdlib only)."""
    payload_bytes = (
        payload
        if isinstance(payload, (bytes, bytearray))
        else json.dumps(payload, separators=(",", ":")).encode("utf-8")
    )
    hdr_buf = bytearray()
    for name, val in (
        (":event-type", event_type),
        (":content-type", content_type),
        (":message-type", message_type),
    ):
        nb = name.encode("utf-8")
        vb = val.encode("utf-8")
        hdr_buf.append(len(nb))
        hdr_buf.extend(nb)
        hdr_buf.append(7)  # type 7 = UTF-8 string
        hdr_buf.extend(struct.pack("!H", len(vb)))
        hdr_buf.extend(vb)

    headers_bytes = bytes(hdr_buf)
    total_len = 12 + len(headers_bytes) + len(payload_bytes) + 4
    prelude = struct.pack("!II", total_len, len(headers_bytes))
    prelude_crc = struct.pack("!I", zlib.crc32(prelude) & 0xFFFFFFFF)
    body_before_crc = prelude + prelude_crc + headers_bytes + bytes(payload_bytes)
    msg_crc = struct.pack("!I", zlib.crc32(body_before_crc) & 0xFFFFFFFF)
    return body_before_crc + msg_crc


class AWSEventStreamDecoder:
    """Incremental zero-dependency decoder for AWS Bedrock ``converse-stream`` binary EventStream."""

    def __init__(self) -> None:
        self._buf = bytearray()

    @staticmethod
    def _parse_headers(raw: memoryview) -> dict[str, str]:
        headers: dict[str, str] = {}
        pos = 0
        end = len(raw)
        while pos < end:
            name_len = raw[pos]
            pos += 1
            if pos + name_len + 1 > end:
                break
            name = bytes(raw[pos : pos + name_len]).decode("utf-8", errors="ignore")
            pos += name_len
            vtype = raw[pos]
            pos += 1
            if vtype in (0, 1):  # bool true / false (0 bytes)
                headers[name] = "true" if vtype == 0 else "false"
            elif vtype == 2:  # int8
                pos += 1
            elif vtype == 3:  # int16
                pos += 2
            elif vtype == 4:  # int32
                pos += 4
            elif vtype in (5, 8):  # int64 / timestamp
                pos += 8
            elif vtype in (6, 7):  # bytes / string
                if pos + 2 > end:
                    break
                slen = struct.unpack("!H", raw[pos : pos + 2])[0]
                pos += 2
                if pos + slen > end:
                    break
                if vtype == 7:
                    headers[name] = bytes(raw[pos : pos + slen]).decode("utf-8", errors="ignore")
                pos += slen
            elif vtype == 9:  # UUID (16 bytes)
                pos += 16
            else:
                break
        return headers

    def feed(self, chunk: bytes) -> list[tuple[dict[str, str], bytes]]:
        """Feed raw HTTP stream bytes and return any complete ``(headers, payload)`` frames."""
        self._buf.extend(chunk)
        frames: list[tuple[dict[str, str], bytes]] = []
        while len(self._buf) >= 16:
            total_len, headers_len = struct.unpack("!II", self._buf[:8])
            if total_len < 16 or headers_len > total_len - 16:
                # Corrupt/non-eventstream data: abort incremental framing
                self._buf.clear()
                break
            if len(self._buf) < total_len:
                break
            hdr_bytes = bytes(self._buf[12 : 12 + headers_len])
            payload_bytes = bytes(self._buf[12 + headers_len : total_len - 4])
            frames.append((self._parse_headers(memoryview(hdr_bytes)), payload_bytes))
            del self._buf[:total_len]
        return frames


def bedrock_converse_stream_event_to_openai_sse(
    event_type: str,
    payload: dict[str, Any],
    *,
    model_name: str,
    req_id: str,
) -> bytes | None:
    """Translate a decoded Bedrock ``converse-stream`` event into an OpenAI SSE ``data:`` frame."""
    ev = event_type.strip()
    if ev == "contentBlockDelta" or "delta" in payload:
        delta = payload.get("delta") if isinstance(payload.get("delta"), dict) else {}
        text = delta.get("text")
        if text:
            chunk_obj = {
                "id": req_id,
                "object": "chat.completion.chunk",
                "model": model_name,
                "choices": [{"index": 0, "delta": {"content": str(text)}, "finish_reason": None}],
            }
            return f"data: {json.dumps(chunk_obj, separators=(',', ':'))}\n\n".encode()
        return None
    if ev == "messageStop" or "stopReason" in payload:
        reason = str(payload.get("stopReason") or "stop")
        chunk_obj = {
            "id": req_id,
            "object": "chat.completion.chunk",
            "model": model_name,
            "choices": [{"index": 0, "delta": {}, "finish_reason": reason}],
        }
        return f"data: {json.dumps(chunk_obj, separators=(',', ':'))}\n\n".encode()
    if ev == "metadata" or "usage" in payload:
        usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
        in_tok = int(usage.get("inputTokens") or 0)
        out_tok = int(usage.get("outputTokens") or 0)
        if in_tok > 0 or out_tok > 0:
            chunk_obj = {
                "id": req_id,
                "object": "chat.completion.chunk",
                "model": model_name,
                "choices": [],
                "usage": {
                    "prompt_tokens": in_tok,
                    "completion_tokens": out_tok,
                    "total_tokens": in_tok + out_tok,
                },
            }
            return f"data: {json.dumps(chunk_obj, separators=(',', ':'))}\n\n".encode()
    return None

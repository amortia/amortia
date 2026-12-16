#!/usr/bin/env python3
"""Export the live FastAPI OpenAPI 3.1 schema for ``amortia-proxy`` to ``openapi.json``.

Usage:
    PYTHONPATH=packages python scripts/export_openapi.py --out _site/openapi.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from amortia import __version__
from amortia.proxy.app import EconProxyState, create_proxy_app
from amortia.proxy.cli import DEFAULT_DEV_PK, DEFAULT_DUMMY_CONTRACT


def export_openapi(out_path: Path) -> Path:
    state = EconProxyState(
        upstream_url="https://api.openai.com/v1",
        provider_private_key=DEFAULT_DEV_PK,
        settlement_contract=DEFAULT_DUMMY_CONTRACT,
        chain_id=84532,
        pricing_mode="eip1559",
        metering_mode="cost_plus",
    )
    app = create_proxy_app(state)
    schema = app.openapi()
    schema["info"] = {
        "title": "Amortia Proxy HTTP API",
        "version": __version__,
        "description": (
            "Non-invasive spend-firewall, multi-provider LLM gateway (Anthropic Claude, Google Gemini, "
            "OpenAI, DeepSeek, Kimi/Moonshot, vLLM), universal /authz gateway hook, W3C DID identity, "
            "cryptographic SHA-256 receipt signing, and Base L2 USDC settlement sidecar."
        ),
        "license": {"name": "Apache-2.0", "url": "https://www.apache.org/licenses/LICENSE-2.0"},
        "contact": {"name": "Amortia", "url": "https://amortia.cloud", "email": "julius.landes@amortia.cloud"},
    }
    schema["servers"] = [{"url": "http://127.0.0.1:8080", "description": "Local amortia-proxy sidecar"}]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return out_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Export amortia-proxy OpenAPI 3.1 JSON schema")
    parser.add_argument("--out", default="_site/openapi.json", help="Destination path for openapi.json")
    args = parser.parse_args()
    written = export_openapi(Path(args.out).resolve())
    print(f"[export_openapi] Wrote {written} ({written.stat().st_size:,} B)")


if __name__ == "__main__":
    main()

"""CLI entrypoint (`amortia-proxy`) to wrap or scaffold any unmodified MCP or A2A server.

Supports:
  - `amortia-proxy --target http://localhost:8000 ...` (start the sidecar directly)
  - `amortia-proxy init [options]` (one-command scaffolding for `.env.amortia`,
    `docker-compose.amortia.yml`, and `verify_sidecar.sh` with persistent SQLite/Postgres
    voucher storage and USDC/ETH presets)
  - 12-factor container environment variables (`AMORTIA_*`, with `ECON_*` fallback) and
    built-in network presets (`anvil`, `base-sepolia`, `base-mainnet`).
"""

from __future__ import annotations

import argparse
import os
import stat
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

import uvicorn
from eth_account import Account
from fastapi import FastAPI

from amortia.core.cloud import CloudControlPlaneClient
from amortia.core.env import get_env
from amortia.core.identity import BASE_SEPOLIA_ERC8004_REGISTRY, DEFAULT_ANVIL_ERC8004_REGISTRY
from amortia.core.metering import parse_tool_map
from amortia.core.schemas import MeteringMode, PricingMode
from amortia.proxy.app import EconProxyState, create_proxy_app
from amortia.proxy.telemetry import ProxyTelemetry, TelemetryConfig

DEFAULT_DEV_PK = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
DEFAULT_DUMMY_CONTRACT = "0x0000000000000000000000000000000000001234"

# Canonical Circle USDC contract addresses on Base L2
BASE_SEPOLIA_USDC = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"
BASE_MAINNET_USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"

NETWORK_PRESETS: dict[str, dict[str, object]] = {
    "anvil": {
        "chain_id": 31337,
        "settlement_contract": DEFAULT_DUMMY_CONTRACT,
        "erc8004_registry": DEFAULT_ANVIL_ERC8004_REGISTRY,
        "sla_contract": None,
        "rpc_url": "http://127.0.0.1:8545",
        "usdc_token": None,
    },
    "base-sepolia": {
        "chain_id": 84532,
        "settlement_contract": "0x82120fFb9F3e073Cc34e7829E2a59295313D9417",
        "erc8004_registry": BASE_SEPOLIA_ERC8004_REGISTRY,
        "sla_contract": "0x57b8217e491fE1F2d13d04fb7b56e3e08D5d1e15",
        "rpc_url": "https://sepolia.base.org",
        "usdc_token": BASE_SEPOLIA_USDC,
    },
    "base-mainnet": {
        "chain_id": 8453,
        "settlement_contract": DEFAULT_DUMMY_CONTRACT,
        "erc8004_registry": DEFAULT_ANVIL_ERC8004_REGISTRY,
        "sla_contract": None,
        "rpc_url": "https://mainnet.base.org",
        "usdc_token": BASE_MAINNET_USDC,
    },
}


def _env_int(name: str, default: int | None) -> int | None:
    raw = get_env(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw)


def _env_float(name: str, default: float) -> float:
    raw = get_env(name)
    if raw is None or raw.strip() == "":
        return default
    return float(raw)


def build_parser() -> argparse.ArgumentParser:
    env_target = get_env("AMORTIA_TARGET")
    env_network = get_env("AMORTIA_NETWORK", "anvil") or "anvil"
    parser = argparse.ArgumentParser(
        prog="amortia-proxy",
        description=(
            "Wrap any unmodified MCP or A2A server with W3C DID identity, EIP-1559 / Virtual AMM "
            "x402 pricing, durable voucher storage, and Layer-2 settlement. "
            "Run `amortia-proxy init` to scaffold a ready-to-run Docker sidecar bundle."
        ),
    )
    parser.add_argument(
        "--target",
        default=env_target,
        required=env_target is None,
        help="Upstream MCP/A2A base URL (or env AMORTIA_TARGET, e.g., http://localhost:8000)",
    )
    parser.add_argument(
        "--network",
        choices=sorted(NETWORK_PRESETS.keys()),
        default=env_network if env_network in NETWORK_PRESETS else "anvil",
        help="Preset network defaults (or env AMORTIA_NETWORK: anvil | base-sepolia | base-mainnet)",
    )
    parser.add_argument(
        "--host",
        default=get_env("AMORTIA_HOST", "127.0.0.1"),
        help="Bind host (or env AMORTIA_HOST; default: 127.0.0.1, set 0.0.0.0 in containers)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=_env_int("AMORTIA_PORT", 8080),
        help="Bind port (or env AMORTIA_PORT; default: 8080)",
    )
    parser.add_argument(
        "--pricing",
        choices=["fixed", "tiered", "eip1559", "amm", "latency_pid", "priority_lanes"],
        default=get_env("AMORTIA_PRICING", "eip1559"),
        help=(
            "Pricing engine: fixed | tiered | eip1559 | amm | latency_pid | priority_lanes "
            "(env AMORTIA_PRICING; default: eip1559)"
        ),
    )
    parser.add_argument(
        "--priority-lanes",
        default=get_env("AMORTIA_PRIORITY_LANES"),
        help="Priority lane tip multipliers, e.g. 'economy=0,standard=0.25,urgent=1.0' (env AMORTIA_PRIORITY_LANES)",
    )
    parser.add_argument(
        "--default-priority-lane",
        default=get_env("AMORTIA_DEFAULT_PRIORITY_LANE", "standard"),
        help="Default lane when X-Amortia-Priority header is omitted (default: standard)",
    )
    parser.add_argument(
        "--max-concurrent",
        type=int,
        default=_env_int("AMORTIA_MAX_CONCURRENT", None),
        help="Optional upstream concurrency limit enabling priority-lane queue jumping (env AMORTIA_MAX_CONCURRENT)",
    )
    parser.add_argument(
        "--target-latency-ms",
        type=float,
        default=_env_float("AMORTIA_TARGET_LATENCY_MS", 250.0),
        help="Target p95 upstream latency SLA in ms for --pricing latency_pid (default: 250.0)",
    )
    parser.add_argument(
        "--pid-kp",
        type=float,
        default=_env_float("AMORTIA_PID_KP", 0.14),
        help="Proportional gain Kp for velocity-form log-price PI (default: 0.14)",
    )
    parser.add_argument(
        "--pid-ki",
        type=float,
        default=_env_float("AMORTIA_PID_KI", 0.0),
        help="Optional outer integral gain Ki for latency_pid (default: 0.0; avoids double-integrator lag)",
    )
    parser.add_argument(
        "--pid-kd",
        type=float,
        default=_env_float("AMORTIA_PID_KD", 0.28),
        help="Derivative damping gain Kd for velocity-form log-price PI (default: 0.28)",
    )
    parser.add_argument(
        "--pid-epoch-seconds",
        type=float,
        default=_env_float("AMORTIA_PID_EPOCH_SECONDS", 1.0),
        help="Fixed-cadence control epoch in seconds for latency_pid; 0 = per-call (default: 1.0)",
    )
    parser.add_argument(
        "--pid-idle-decay",
        type=float,
        default=_env_float("AMORTIA_PID_IDLE_DECAY", 0.15),
        help="Per-epoch fractional price decay during zero-traffic epochs (default: 0.15)",
    )
    parser.add_argument(
        "--pid-headroom",
        type=float,
        default=_env_float("AMORTIA_PID_HEADROOM", 0.75),
        help="Internal SLA control headroom ratio L_ctrl / L* for latency_pid (default: 0.75)",
    )
    parser.add_argument(
        "--tiers",
        default=get_env("AMORTIA_TIERS"),
        help=(
            "Tiered pricing brackets for --pricing tiered, e.g. '100:0,1000:500,*:200' "
            "or JSON list (env AMORTIA_TIERS)"
        ),
    )
    parser.add_argument(
        "--tier-scope",
        choices=["per_client", "global"],
        default=get_env("AMORTIA_TIER_SCOPE", "per_client"),
        help="Tier volume counter scope: per_client (default) | global (env AMORTIA_TIER_SCOPE)",
    )
    parser.add_argument(
        "--metering",
        choices=["legacy_output", "per_call", "per_tool", "token_asymmetric", "cost_plus", "outcome"],
        default=get_env("AMORTIA_METERING", "legacy_output"),
        help=(
            "Metering schedule: legacy_output | per_call | per_tool | token_asymmetric | cost_plus | outcome "
            "(env AMORTIA_METERING; default: legacy_output)"
        ),
    )
    parser.add_argument(
        "--outcome-deadline-ms",
        type=float,
        default=(
            float(raw_dl)
            if (raw_dl := get_env("AMORTIA_OUTCOME_DEADLINE_MS")) not in (None, "")
            else None
        ),
        help="SLA deadline in ms for --metering outcome (breach bills failure floor; env AMORTIA_OUTCOME_DEADLINE_MS)",
    )
    parser.add_argument(
        "--outcome-failure-floor-wei",
        type=int,
        default=_env_int("AMORTIA_OUTCOME_FAILURE_FLOOR_WEI", 0),
        help="Fee charged on failed/breached call in outcome mode (default: 0; env AMORTIA_OUTCOME_FAILURE_FLOOR_WEI)",
    )
    parser.add_argument(
        "--outcome-required-keys",
        default=get_env("AMORTIA_OUTCOME_REQUIRED_KEYS"),
        help="Comma-separated required JSON keys in result for outcome mode (env AMORTIA_OUTCOME_REQUIRED_KEYS)",
    )
    parser.add_argument(
        "--cost-plus-margin",
        type=float,
        default=_env_float("AMORTIA_COST_PLUS_MARGIN", 0.20),
        help="Markup fraction for --metering cost_plus (default: 0.20 = +20%% margin)",
    )
    parser.add_argument(
        "--usd-to-wei-rate",
        type=float,
        default=_env_float("AMORTIA_USD_TO_WEI_RATE", 1_000_000.0),
        help="Conversion rate from 1 USD to settlement base units for cost_plus (default: 1e6 = USDC micro-units)",
    )
    parser.add_argument(
        "--cost-plus-floor-wei",
        type=int,
        default=_env_int("AMORTIA_COST_PLUS_FLOOR_WEI", 0),
        help="Minimum charge floor in base units for cost_plus metering (default: 0)",
    )
    parser.add_argument(
        "--tool-multipliers",
        default=get_env("AMORTIA_TOOL_MULTIPLIERS"),
        help="Per-tool unit multipliers, e.g. 'search=0.5,deep_audit=10' or JSON (env AMORTIA_TOOL_MULTIPLIERS)",
    )
    parser.add_argument(
        "--tool-prices",
        default=get_env("AMORTIA_TOOL_PRICES"),
        help="Explicit per-tool fixed unit prices, e.g. 'search=500,deep_audit=15000' (env AMORTIA_TOOL_PRICES)",
    )
    parser.add_argument(
        "--input-token-weight",
        type=float,
        default=_env_float("AMORTIA_INPUT_TOKEN_WEIGHT", 1.0),
        help="Input token weight for token_asymmetric metering (default: 1.0)",
    )
    parser.add_argument(
        "--output-token-weight",
        type=float,
        default=_env_float("AMORTIA_OUTPUT_TOKEN_WEIGHT", 4.0),
        help="Output token weight for token_asymmetric metering (default: 4.0)",
    )
    parser.add_argument(
        "--cached-token-weight",
        type=float,
        default=_env_float("AMORTIA_CACHED_TOKEN_WEIGHT", 0.25),
        help="Cached input token weight for token_asymmetric metering (default: 0.25)",
    )
    parser.add_argument(
        "--tokens-per-unit",
        type=int,
        default=_env_int("AMORTIA_TOKENS_PER_UNIT", 1000),
        help="Weighted tokens per billable unit for token_asymmetric metering (default: 1000)",
    )
    parser.add_argument(
        "--base-fee-wei",
        type=int,
        default=_env_int("AMORTIA_BASE_FEE_WEI", 10**14),
        help="Initial unit price in base units (wei or USDC micro-units; env AMORTIA_BASE_FEE_WEI)",
    )
    parser.add_argument(
        "--max-capacity",
        type=float,
        default=_env_float("AMORTIA_MAX_CAPACITY", 4.0),
        help="Provider capacity per epoch (or env AMORTIA_MAX_CAPACITY)",
    )
    parser.add_argument(
        "--epoch-calls",
        type=int,
        default=_env_int("AMORTIA_EPOCH_CALLS", 4),
        help="Calls per EIP-1559 epoch window (or env AMORTIA_EPOCH_CALLS)",
    )
    parser.add_argument(
        "--chain-id",
        type=int,
        default=_env_int("AMORTIA_CHAIN_ID", None),
        help="Override EVM chain ID (or env AMORTIA_CHAIN_ID)",
    )
    parser.add_argument(
        "--settlement-contract",
        default=get_env("AMORTIA_SETTLEMENT_CONTRACT"),
        help="Override deployed EscrowBatchSettlement address (or env AMORTIA_SETTLEMENT_CONTRACT)",
    )
    parser.add_argument(
        "--settlement-token",
        default=get_env("AMORTIA_SETTLEMENT_TOKEN"),
        help="Optional ERC-20 settlement token (e.g. Base USDC) or 'native' (env AMORTIA_SETTLEMENT_TOKEN)",
    )
    parser.add_argument(
        "--storage-url",
        default=get_env("AMORTIA_STORAGE_URL"),
        help=(
            "Durable voucher store URL: memory:// (default), sqlite:///./data/vouchers.db, "
            "postgresql://user:pass@host/db, or redis://host:6379/0 (valkey://...) "
            "(env AMORTIA_STORAGE_URL)"
        ),
    )
    parser.add_argument(
        "--audit-sink",
        default=get_env("AMORTIA_AUDIT_SINK"),
        help=(
            "Optional tamper-evident audit sink URI: local .jsonl/.parquet, "
            "s3://bucket/prefix?format=parquet&worm=compliance&retention_days=2555, "
            "or gs://bucket/prefix?format=parquet&worm=locked&retention_days=2555 "
            "(env AMORTIA_AUDIT_SINK)"
        ),
    )
    parser.add_argument(
        "--audit-hash-only",
        action="store_true",
        default=(get_env("AMORTIA_AUDIT_HASH_ONLY", "").lower() in ("1", "true", "yes")),
        help=(
            "GDPR/FADP privacy mode: emit cryptographic SHA-256 request/output hashes + signed receipts "
            "and FinOps metadata without storing raw prompt/response payloads (env AMORTIA_AUDIT_HASH_ONLY)"
        ),
    )
    parser.add_argument(
        "--admin-token",
        default=get_env("AMORTIA_ADMIN_TOKEN"),
        help=(
            "Optional bearer token protecting GET /admin/policy, POST /admin/policy/reload, and "
            "POST /admin/settle (env AMORTIA_ADMIN_TOKEN)"
        ),
    )
    parser.add_argument(
        "--policy-file",
        default=get_env("AMORTIA_POLICY_FILE"),
        help="Optional path to declarative amortia.yaml / amortia.json spend policy file (env AMORTIA_POLICY_FILE)",
    )
    parser.add_argument(
        "--openai-allow-policy-only",
        action="store_true",
        default=(get_env("AMORTIA_OPENAI_ALLOW_POLICY_ONLY", "").lower() in ("1", "true", "yes")),
        help=(
            "Allow /v1/chat/completions and /v1/responses without X-PAYMENT header under local "
            "amortia.yaml policy firewall (defaults to True automatically when --policy-file is set)"
        ),
    )
    parser.add_argument(
        "--sla-contract",
        default=get_env("AMORTIA_SLA_CONTRACT"),
        help="Override optional StakeSlashingAdapter address (or env AMORTIA_SLA_CONTRACT)",
    )
    parser.add_argument(
        "--rpc-url",
        default=get_env("AMORTIA_RPC_URL"),
        help="Override EVM JSON-RPC URL for /admin/settle (or env AMORTIA_RPC_URL)",
    )
    parser.add_argument(
        "--provider-key",
        default=get_env("AMORTIA_PROVIDER_KEY", DEFAULT_DEV_PK),
        help="Provider EVM private key (prefer env AMORTIA_PROVIDER_KEY in production containers)",
    )
    parser.add_argument(
        "--agent-id",
        type=int,
        default=_env_int("AMORTIA_AGENT_ID", 1),
        help="ERC-8004 agent ID (or env AMORTIA_AGENT_ID)",
    )
    parser.add_argument(
        "--erc8004-registry",
        default=get_env("AMORTIA_ERC8004_REGISTRY"),
        help="Override ERC-8004 Identity Registry address (or env AMORTIA_ERC8004_REGISTRY)",
    )
    parser.add_argument(
        "--mlflow-tracking-uri",
        default=get_env("AMORTIA_MLFLOW_TRACKING_URI") or os.environ.get("MLFLOW_TRACKING_URI"),
        help="MLflow 3.6+ tracking server URI for native OTLP tracing (or env AMORTIA_MLFLOW_TRACKING_URI)",
    )
    parser.add_argument(
        "--mlflow-experiment",
        default=get_env("AMORTIA_MLFLOW_EXPERIMENT", "amortia-proxy"),
        help="MLflow experiment name for trace grouping (or env AMORTIA_MLFLOW_EXPERIMENT)",
    )
    parser.add_argument(
        "--otlp-endpoint",
        default=get_env("AMORTIA_OTLP_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"),
        help="Optional OTLP/HTTP traces endpoint override (or env AMORTIA_OTLP_ENDPOINT)",
    )
    parser.add_argument(
        "--log-format",
        choices=["text", "json"],
        default=get_env("AMORTIA_LOG_FORMAT", "text"),
        help="Structured audit log format: text | json (or env AMORTIA_LOG_FORMAT)",
    )
    parser.add_argument(
        "--cloud-url",
        default=get_env("AMORTIA_CLOUD_URL"),
        help="Optional Amortia Cloud control-plane URL (env AMORTIA_CLOUD_URL)",
    )
    parser.add_argument(
        "--cloud-api-key",
        default=get_env("AMORTIA_CLOUD_API_KEY"),
        help="Scoped Amortia Cloud API key amk_live_... (env AMORTIA_CLOUD_API_KEY)",
    )
    parser.add_argument(
        "--cloud-agent-id",
        default=get_env("AMORTIA_CLOUD_AGENT_ID"),
        help="Agent policy ID registered in Amortia Cloud (env AMORTIA_CLOUD_AGENT_ID)",
    )
    parser.add_argument(
        "--cloud-fail-mode",
        choices=["closed", "open"],
        default=get_env("AMORTIA_CLOUD_FAIL_MODE", "closed"),
        help="Control-plane unreachable behavior: closed (block, default) | open (env AMORTIA_CLOUD_FAIL_MODE)",
    )
    parser.add_argument(
        "--cloud-usd-per-unit",
        type=float,
        default=_env_float("AMORTIA_CLOUD_USD_PER_UNIT", 0.05),
        help="USD per metered unit for Amortia Cloud spend reporting (env AMORTIA_CLOUD_USD_PER_UNIT)",
    )
    return parser


def build_init_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="amortia-proxy init",
        description="Scaffold a production-ready Amortia sidecar bundle (.env.amortia, Docker Compose, smoke test).",
    )
    parser.add_argument(
        "--target",
        default="http://host.docker.internal:8000",
        help="Upstream unmodified MCP/A2A server URL (default: http://host.docker.internal:8000)",
    )
    parser.add_argument(
        "--network",
        choices=sorted(NETWORK_PRESETS.keys()),
        default="base-sepolia",
        help="Target L2 network preset (default: base-sepolia)",
    )
    parser.add_argument(
        "--pricing",
        choices=["fixed", "tiered", "eip1559", "amm", "latency_pid", "priority_lanes"],
        default="eip1559",
        help="Pricing engine: fixed | tiered | eip1559 | amm | latency_pid | priority_lanes (default: eip1559)",
    )
    parser.add_argument(
        "--asset",
        choices=["eth", "usdc"],
        default="eth",
        help="Settlement asset denomination: eth (native) or usdc (ERC-20 Base USDC)",
    )
    parser.add_argument(
        "--storage",
        choices=["sqlite", "postgres", "redis", "valkey", "memory"],
        default="sqlite",
        help="Voucher persistence backend: sqlite | postgres | redis | valkey | memory (default: sqlite WAL)",
    )
    parser.add_argument(
        "--audit-sink",
        default=None,
        help=(
            "Optional audit sink URI to wire into .env.amortia "
            "(e.g. /data/audit.parquet, s3://bucket/audit?format=parquet&worm=compliance&retention_days=2555, "
            "or gs://bucket/audit?format=parquet&worm=locked&retention_days=2555)"
        ),
    )
    parser.add_argument(
        "--policy",
        action="store_true",
        help="Scaffold a starter ./data/amortia.yaml declarative spend firewall & kill-switch policy",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8080,
        help="Exposed host port for amortia-proxy (default: 8080)",
    )
    parser.add_argument(
        "--agent-id",
        type=int,
        default=1,
        help="Registered ERC-8004 agent ID (default: 1)",
    )
    parser.add_argument(
        "--out-dir",
        default="amortia-sidecar",
        help="Output directory for scaffolded files (default: ./amortia-sidecar)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing scaffolded files in --out-dir",
    )
    return parser


def run_init(argv: Sequence[str]) -> list[Path]:
    """Generate a ready-to-run sidecar bundle on disk and return created file paths."""
    args = build_init_parser().parse_args(argv)
    out_dir = Path(args.out_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "data").mkdir(exist_ok=True)

    preset = NETWORK_PRESETS[args.network]
    if args.asset == "usdc":
        token_val = str(preset.get("usdc_token") or BASE_SEPOLIA_USDC)
        default_fee = 1_000  # 0.001 USDC (6 decimals)
    else:
        token_val = "native"
        default_fee = 10**14  # 0.0001 ETH

    if args.storage == "sqlite":
        storage_dsn = "sqlite:////data/vouchers.db"
    elif args.storage == "postgres":
        storage_dsn = "postgresql://amortia:change_me@postgres:5432/amortia"
    elif args.storage == "redis":
        storage_dsn = "redis://redis:6379/0"
    elif args.storage == "valkey":
        storage_dsn = "valkey://valkey:6379/0"
    else:
        storage_dsn = "memory://"

    env_path = out_dir / ".env.amortia"
    compose_path = out_dir / "docker-compose.amortia.yml"
    verify_path = out_dir / "verify_sidecar.sh"
    readme_path = out_dir / "README_SIDECAR.md"
    targets = [env_path, compose_path, verify_path, readme_path]

    if not args.force:
        existing = [p.name for p in targets if p.exists()]
        if existing:
            raise FileExistsError(
                f"Refusing to overwrite existing files in {out_dir}: {', '.join(existing)}. "
                "Pass --force to overwrite."
            )

    audit_line = f"AMORTIA_AUDIT_SINK={args.audit_sink}\n" if args.audit_sink else ""
    policy_line = "AMORTIA_POLICY_FILE=/data/amortia.yaml\n" if getattr(args, "policy", False) else ""
    env_content = (
        "# Amortia Sidecar Configuration\n"
        "# NEVER commit real private keys to version control.\n"
        f"AMORTIA_TARGET={args.target}\n"
        f"AMORTIA_NETWORK={args.network}\n"
        f"AMORTIA_PRICING={args.pricing}\n"
        f"AMORTIA_BASE_FEE_WEI={default_fee}\n"
        f"AMORTIA_AGENT_ID={args.agent_id}\n"
        f"AMORTIA_SETTLEMENT_TOKEN={token_val}\n"
        f"AMORTIA_STORAGE_URL={storage_dsn}\n"
        f"{audit_line}"
        f"{policy_line}"
        f"AMORTIA_HOST=0.0.0.0\n"
        f"AMORTIA_PORT={args.port}\n"
        "AMORTIA_LOG_FORMAT=json\n"
        "# Replace with your dedicated testnet/operator key before production use:\n"
        f"AMORTIA_PROVIDER_KEY={DEFAULT_DEV_PK}\n"
    )

    pg_service = ""
    pg_depends = ""
    if args.storage == "postgres":
        pg_depends = "    depends_on:\n      - postgres\n"
        pg_service = (
            "\n  postgres:\n"
            "    image: postgres:16-alpine\n"
            "    environment:\n"
            "      POSTGRES_USER: amortia\n"
            "      POSTGRES_PASSWORD: change_me\n"
            "      POSTGRES_DB: amortia\n"
            "    volumes:\n"
            "      - ./data/pgdata:/var/lib/postgresql/data\n"
        )
    elif args.storage == "redis":
        pg_depends = "    depends_on:\n      - redis\n"
        pg_service = (
            "\n  redis:\n"
            "    image: redis:7-alpine\n"
            '    command: ["redis-server", "--appendonly", "yes"]\n'
            "    volumes:\n"
            "      - ./data/redis:/data\n"
        )
    elif args.storage == "valkey":
        pg_depends = "    depends_on:\n      - valkey\n"
        pg_service = (
            "\n  valkey:\n"
            "    image: valkey/valkey:8-alpine\n"
            '    command: ["valkey-server", "--appendonly", "yes"]\n'
            "    volumes:\n"
            "      - ./data/valkey:/data\n"
        )

    compose_content = (
        "services:\n"
        "  amortia-proxy:\n"
        "    image: ghcr.io/amortia/amortia/amortia-proxy:latest\n"
        "    env_file:\n"
        "      - .env.amortia\n"
        "    ports:\n"
        f'      - "{args.port}:{args.port}"\n'
        "    extra_hosts:\n"
        '      - "host.docker.internal:host-gateway"\n'
        "    volumes:\n"
        "      - ./data:/data\n"
        f"{pg_depends}"
        "    healthcheck:\n"
        f'      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen(\'http://127.0.0.1:{args.port}/healthz\')"]\n'
        "      interval: 10s\n"
        "      timeout: 3s\n"
        "      retries: 5\n"
        f"{pg_service}"
    )

    verify_content = (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f'BASE_URL="${{1:-http://127.0.0.1:{args.port}}}"\n'
        'echo "=== 1. /healthz ==="\n'
        'curl -fsS "$BASE_URL/healthz" | python3 -m json.tool\n'
        'echo "=== 2. /.well-known/did.json (W3C did:erc8004) ==="\n'
        'curl -fsS "$BASE_URL/.well-known/did.json" | python3 -m json.tool\n'
        'echo "=== 3. /econ/status (live quote + durable store) ==="\n'
        'curl -fsS "$BASE_URL/econ/status" | python3 -m json.tool\n'
    )

    readme_content = (
        "# Amortia Sidecar Bundle\n\n"
        f"- **Target Upstream:** `{args.target}`\n"
        f"- **Network Preset:** `{args.network}` (`chainId={preset['chain_id']}`)\n"
        f"- **Pricing Engine:** `{args.pricing}`\n"
        f"- **Settlement Asset:** `{args.asset}` (`{token_val}`)\n"
        f"- **Voucher Persistence:** `{args.storage}` (`{storage_dsn}`)\n\n"
        "## Launch\n\n"
        "```bash\n"
        "# 1. Edit .env.amortia with your provider private key\n"
        "docker compose -f docker-compose.amortia.yml up -d\n\n"
        "# 2. Verify W3C DID, health, and live pricing quote\n"
        "./verify_sidecar.sh\n"
        "```\n"
    )

    env_path.write_text(env_content, encoding="utf-8")
    compose_path.write_text(compose_content, encoding="utf-8")
    verify_path.write_text(verify_content, encoding="utf-8")
    verify_path.chmod(verify_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    readme_path.write_text(readme_content, encoding="utf-8")
    if getattr(args, "policy", False):
        policy_path = out_dir / "data" / "amortia.yaml"
        policy_path.write_text(
            "# Amortia Declarative Spend Firewall, Virtual Keys & Multi-Provider Routing\n"
            "# Hot-reloaded automatically on file edit (zero restart required)\n"
            "mode: enforce           # switch to 'shadow' for dry-run rollout observation\n"
            "default_action: allow\n"
            "global_kill_switch: false\n"
            "require_api_key: false  # set true to require Virtual API Keys (amk_...)\n"
            "audit_hash_only: true   # GDPR/FADP mode: SHA-256 hashes + signed receipts only\n"
            "# admin_token_env: AMORTIA_ADMIN_TOKEN\n"
            "\n"
            "# Optional Virtual API Keys (supports plaintext, ${ENV_VAR}, or sha256:<hex>)\n"
            "# api_keys:\n"
            "#   amk_live_eng_01:\n"
            "#     agent_id: claude-code-eng\n"
            "#     team: platform\n"
            "#     cost_center: cc-420\n"
            "\n"
            "# Optional multi-provider model-prefix routing (1 gateway for Claude, Gemini, OpenAI, DeepSeek, Kimi)\n"
            "# upstreams:\n"
            "#   anthropic:\n"
            "#     provider: anthropic\n"
            "#     base_url: https://api.anthropic.com\n"
            "#     api_key_env: ANTHROPIC_API_KEY\n"
            "#     models: ['claude-*']\n"
            "#   gemini:\n"
            "#     provider: gemini\n"
            "#     base_url: https://generativelanguage.googleapis.com\n"
            "#     api_key_env: GEMINI_API_KEY\n"
            "#     models: ['gemini-*']\n"
            "#   deepseek:\n"
            "#     provider: openai\n"
            "#     base_url: https://api.deepseek.com/v1\n"
            "#     api_key_env: DEEPSEEK_API_KEY\n"
            "#     models: ['deepseek-*']\n"
            "#   moonshot:\n"
            "#     provider: openai\n"
            "#     base_url: https://api.moonshot.ai/v1\n"
            "#     api_key_env: MOONSHOT_API_KEY\n"
            "#     models: ['kimi-*', 'moonshot-*']\n"
            "#   openai:\n"
            "#     provider: openai\n"
            "#     base_url: https://api.openai.com/v1\n"
            "#     api_key_env: OPENAI_API_KEY\n"
            "#     models: ['gpt-*', 'o1*', 'o3*', 'o4*']\n"
            "#     default: true\n"
            "\n"
            "agents:\n"
            "  default:\n"
            "    max_spend_usd_per_hour: 10.0\n"
            "    max_spend_usd_per_day: 50.0\n"
            "    max_tokens_per_hour: 500000\n"
            "    max_calls_per_minute: 120\n"
            "    denied_tools:\n"
            "      - delete_database\n",
            encoding="utf-8",
        )
        targets.append(policy_path)

    print(
        f"[amortia-proxy init] Scaffolded Amortia sidecar bundle in {out_dir}\n"
        f"  - .env.amortia              (network={args.network}, asset={args.asset}, storage={args.storage})\n"
        f"  - docker-compose.amortia.yml (port={args.port}, volume=./data:/data)\n"
        f"  - verify_sidecar.sh         (executable 3-step smoke test)\n"
        f"  - README_SIDECAR.md\n"
        f"Next:\n"
        f"  cd {out_dir} && docker compose -f docker-compose.amortia.yml up -d && ./verify_sidecar.sh"
    )
    return targets


def build_app_from_args(argv: Sequence[str] | None = None) -> tuple[argparse.Namespace, FastAPI]:
    args = build_parser().parse_args(argv)
    preset = NETWORK_PRESETS[args.network]
    args.chain_id = int(args.chain_id if args.chain_id is not None else preset["chain_id"])
    args.settlement_contract = str(
        args.settlement_contract if args.settlement_contract is not None else preset["settlement_contract"]
    )
    args.sla_contract = args.sla_contract if args.sla_contract is not None else preset["sla_contract"]
    args.erc8004_registry = (
        args.erc8004_registry if args.erc8004_registry is not None else preset["erc8004_registry"]
    )
    args.rpc_url = args.rpc_url if args.rpc_url is not None else preset["rpc_url"]

    cloud_client = CloudControlPlaneClient.from_env(
        cloud_url=args.cloud_url,
        api_key=args.cloud_api_key,
        agent_id=args.cloud_agent_id,
        fail_mode=args.cloud_fail_mode,
        usd_per_unit=args.cloud_usd_per_unit,
    )
    mode: PricingMode = args.pricing
    metering_mode: MeteringMode = args.metering
    tier_scope: Literal["per_client", "global"] = args.tier_scope
    state = EconProxyState(
        upstream_url=args.target,
        provider_private_key=args.provider_key,
        settlement_contract=args.settlement_contract,
        chain_id=args.chain_id,
        pricing_mode=mode,
        initial_unit_price_wei=args.base_fee_wei,
        max_capacity=args.max_capacity,
        epoch_calls_window=args.epoch_calls,
        rpc_url=args.rpc_url,
        erc8004_agent_id=args.agent_id,
        erc8004_registry=str(args.erc8004_registry),
        sla_contract=args.sla_contract,
        storage_url=args.storage_url,
        audit_sink_url=args.audit_sink,
        audit_hash_only=args.audit_hash_only,
        admin_token=args.admin_token,
        policy_file=args.policy_file,
        openai_allow_policy_only=(True if args.openai_allow_policy_only else None),
        settlement_token=args.settlement_token,
        cloud_client=cloud_client,
        tiers=args.tiers,
        tier_scope=tier_scope,
        metering_mode=metering_mode,
        tool_multipliers=parse_tool_map(args.tool_multipliers, as_int=False),
        tool_fixed_prices=parse_tool_map(args.tool_prices, as_int=True),
        input_token_weight=args.input_token_weight,
        output_token_weight=args.output_token_weight,
        cached_token_weight=args.cached_token_weight,
        tokens_per_unit=args.tokens_per_unit,
        target_latency_ms=args.target_latency_ms,
        pid_kp=args.pid_kp,
        pid_ki=args.pid_ki,
        pid_kd=args.pid_kd,
        pid_epoch_seconds=args.pid_epoch_seconds,
        pid_idle_decay=args.pid_idle_decay,
        pid_headroom=args.pid_headroom,
        cost_plus_margin=args.cost_plus_margin,
        usd_to_wei_rate=args.usd_to_wei_rate,
        cost_plus_floor_wei=args.cost_plus_floor_wei,
        priority_lanes=args.priority_lanes,
        default_priority_lane=args.default_priority_lane,
        max_concurrent=args.max_concurrent,
        outcome_deadline_ms=args.outcome_deadline_ms,
        outcome_failure_floor_wei=args.outcome_failure_floor_wei,
        outcome_required_keys=(
            [k.strip() for k in str(args.outcome_required_keys).split(",") if k.strip()]
            if args.outcome_required_keys
            else None
        ),
    )
    telemetry = ProxyTelemetry(
        TelemetryConfig(
            mlflow_tracking_uri=args.mlflow_tracking_uri or None,
            mlflow_experiment=args.mlflow_experiment,
            otlp_endpoint=args.otlp_endpoint or None,
            log_format=args.log_format,
        )
    )
    return args, create_proxy_app(state, telemetry=telemetry)


def main(argv: Sequence[str] | None = None) -> None:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "init":
        run_init(raw_argv[1:])
        return

    args, app = build_app_from_args(raw_argv)
    provider_addr = Account.from_key(args.provider_key).address
    obs = getattr(app.state, "telemetry", None)
    otel_note = (
        f" | otlp={obs.otlp_endpoint} (exp_id={obs.experiment_id})"
        if obs and obs.enabled and obs.otlp_endpoint
        else ""
    )
    storage_note = args.storage_url or "memory://"
    token_note = args.settlement_token or "native"
    print(
        f"[amortia-proxy] Wrapping {args.target} on http://{args.host}:{args.port} "
        f"| network={args.network} (chainId={args.chain_id}) | mode={args.pricing} "
        f"| asset={token_note} | storage={storage_note} "
        f"| provider={provider_addr} | base_fee_wei={args.base_fee_wei}"
        f" | log_format={args.log_format}{otel_note}",
        flush=True,
    )
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()

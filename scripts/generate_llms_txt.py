#!/usr/bin/env python3
"""Generate AI-native `/llms.txt` and `/llms-full.txt` from `mkdocs.yml` and `docs/`.

Follows the https://llmstxt.org/ specification so developers using Cursor, Claude Code,
Windsurf, or ChatGPT can paste `https://amortia.cloud/llms.txt` (curated index) or
`https://amortia.cloud/llms-full.txt` (complete concatenated Markdown docs) directly into
their AI coding assistant for accurate 1-prompt integration.

Usage:
    python scripts/generate_llms_txt.py --out-dir _site
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Any

import yaml

BASE_URL = "https://amortia.cloud"
DOCS_BASE_URL = f"{BASE_URL}/docs"

TECHNICAL_NOTES: list[tuple[str, str, str]] = [
    ("TN-01", "1,130x Layer-2 Gas Amortization & O(1) Pull-Over-Push Solvency", f"{BASE_URL}/research/l2-gas-amortization.html"),
    ("TN-02", "Strictly Causal Guarded-DP Optimal Stopping Under L2 Fee Surges", f"{BASE_URL}/research/guarded-dp-stopping.html"),
    ("TN-03", "LLM Retry-Storm Containment & End-to-End Middleware Overhead", f"{BASE_URL}/research/llm-retry-containment.html"),
    ("TN-04", "USDC Depeg Solvency Stress Test (276,937 Events)", f"{BASE_URL}/research/usdc-depeg-solvency.html"),
    ("TN-05", "Tail-Latency PID vs. Call-Count EIP-1559 Under Heavy-Tailed Reasoning Waves", f"{BASE_URL}/research/latency-pid-vs-eip1559.html"),
    ("TN-06", "Priority SLA Lanes & AsyncPriorityGate Tail-Latency Isolation", f"{BASE_URL}/research/priority-lanes-isolation.html"),
    ("TN-07", "Outcome-Conditional Billing & Optimistic Schema Slashing Overhead", f"{BASE_URL}/research/outcome-slashing.html"),
    ("TN-08", "Base Mainnet USDC & ERC-1271 Smart-Wallet Gas Bounds", f"{BASE_URL}/research/usdc-smart-wallets.html"),
    ("TN-09", "Composable 6x6 Pricing & Metering Welfare Matrix", f"{BASE_URL}/research/pricing-metering-matrix.html"),
    ("TN-10", "Live Multi-Process TCP/HTTP Sidecar Stress (0.98 ms / 1,275 req/s)", f"{BASE_URL}/research/live-http-sidecar.html"),
    ("TN-11", "Live NVIDIA L4 CUDA vLLM Continuous-Batching Validation", f"{BASE_URL}/research/live-vllm-gpu.html"),
    ("TN-12", "Live 3-Replica Valkey 8, PostgreSQL 16 & S3 WORM SIGKILL Chaos Benchmark", f"{BASE_URL}/research/multireplica-chaos.html"),
]


def _doc_url(rel_md: str) -> str:
    clean = rel_md.strip().lstrip("/")
    if clean == "index.md":
        return f"{DOCS_BASE_URL}/"
    if clean.endswith("/index.md"):
        return f"{DOCS_BASE_URL}/{clean[:-len('index.md')]}"
    if clean.endswith(".md"):
        return f"{DOCS_BASE_URL}/{clean[:-3]}/"
    return f"{DOCS_BASE_URL}/{clean}"


def _extract_first_summary(md_text: str) -> str:
    """Extract the first non-heading prose paragraph as a concise 1-line description."""
    lines = md_text.splitlines()
    buf: list[str] = []
    in_code = False
    for raw in lines:
        s = raw.strip()
        if s.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        if not s:
            if buf:
                break
            continue
        if s.startswith(("#", "!", "---", "|", "<", ":::", "===")):
            if buf:
                break
            continue
        buf.append(s)
    text = " ".join(buf)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > 180:
        text = text[:177].rstrip() + "..."
    return text


def _flatten_nav(nav_items: list[Any]) -> list[tuple[str, list[tuple[str, str]]]]:
    sections: list[tuple[str, list[tuple[str, str]]]] = []
    for entry in nav_items:
        if not isinstance(entry, dict):
            continue
        for sec_name, children in entry.items():
            pages: list[tuple[str, str]] = []
            if isinstance(children, str):
                pages.append((str(sec_name), children))
            elif isinstance(children, list):
                for child in children:
                    if isinstance(child, dict):
                        for title, rel in child.items():
                            if isinstance(rel, str):
                                pages.append((str(title), rel))
                    elif isinstance(child, str):
                        pages.append((Path(child).stem, child))
            sections.append((str(sec_name), pages))
    return sections


def generate_llms_files(repo_root: Path, out_dir: Path) -> tuple[Path, Path]:
    mkdocs_path = repo_root / "mkdocs.yml"
    docs_dir = repo_root / "docs"
    pyproject_text = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    ver_match = re.search(r'^version\s*=\s*"([^"]+)"', pyproject_text, flags=re.MULTILINE)
    version = ver_match.group(1) if ver_match else "latest"

    # Parse mkdocs.yml ignoring custom python tags like !!python/name:...
    class _SafeLoader(yaml.SafeLoader):
        pass

    _SafeLoader.add_multi_constructor("tag:yaml.org,2002:python/", lambda loader, suffix, node: None)
    cfg = yaml.load(mkdocs_path.read_text(encoding="utf-8"), Loader=_SafeLoader)
    sections = _flatten_nav(cfg.get("nav") or [])

    llms_lines: list[str] = [
        f"# Amortia (v{version})",
        "",
        "> Open-source (Apache-2.0) spend-firewall, multi-provider LLM gateway (Anthropic Claude / Claude Code, Google Gemini, OpenAI, DeepSeek, Kimi/Moonshot, vLLM), W3C DID identity (`did:erc8004`), cryptographic SHA-256 / Parquet / S3 & GCS WORM receipt auditing, and Base L2 USDC/ETH batch settlement middleware for unmodified MCP servers and A2A agents.",
        "",
        f"- Website: {BASE_URL}/",
        f"- Docs: {DOCS_BASE_URL}/",
        f"- OpenAPI 3.1 HTTP Spec: {BASE_URL}/openapi.json",
        f"- Complete Single-File Markdown Docs (for LLM context): {BASE_URL}/llms-full.txt",
        "- GitHub: https://github.com/amortia/amortia",
        "- PyPI: https://pypi.org/project/amortia/ (`pip install amortia` or `pip install 'amortia[enterprise]'`)",
        "- Docker (GHCR multi-arch): `ghcr.io/amortia/amortia/amortia-proxy:latest`",
        "- Helm Chart (OCI): `oci://ghcr.io/amortia/amortia/charts/amortia-proxy`",
        "",
    ]

    full_chunks: list[str] = [
        f"# Amortia Complete Documentation (v{version})",
        "",
        f"Source: {DOCS_BASE_URL}/ | Index: {BASE_URL}/llms.txt | Repo: https://github.com/amortia/amortia",
        "",
    ]

    for sec_name, pages in sections:
        llms_lines.append(f"## {sec_name}")
        llms_lines.append("")
        for title, rel_path in pages:
            url = _doc_url(rel_path)
            md_file = docs_dir / rel_path
            summary = ""
            if md_file.exists() and md_file.suffix == ".md":
                raw_md = md_file.read_text(encoding="utf-8").strip()
                summary = _extract_first_summary(raw_md)
                # Skip mkdocstrings-only directive stubs from llms-full body bloat; keep all prose/YAML/recipes
                if "::: amortia." not in raw_md:
                    full_chunks.append(f"\n---\n<!-- Page: {title} ({url}) -->\n")
                    full_chunks.append(raw_md)
            if summary:
                llms_lines.append(f"- [{title}]({url}): {summary}")
            else:
                llms_lines.append(f"- [{title}]({url})")
        llms_lines.append("")

    llms_lines.append("## Comparisons & Solution Guides")
    llms_lines.append("")
    llms_lines.append(f"- [Amortia vs. LiteLLM]({BASE_URL}/compare/litellm.html): Hard pre-call USD spend caps for LLM & MCP tool calls, offline-verifiable SHA-256 WORM receipts, and combining both via /authz.")
    llms_lines.append(f"- [Amortia vs. Portkey]({BASE_URL}/compare/portkey.html): Self-hosted Apache-2.0 spend firewall and zero-PII offline receipts vs. managed SaaS AI gateway.")
    llms_lines.append(f"- [Cap Claude Code Spend ($20/Day)]({BASE_URL}/solutions/claude-code-spend-cap.html): 60-second local spend firewall setup for Claude Code without storing source code.")
    llms_lines.append(f"- [EU AI Act & Swiss FINMA 2023/1 Controls]({BASE_URL}/solutions/eu-ai-act-finma-audit.html): Technical control mapping for Art. 12/14/15, GDPR/FADP hash-only logging, and Swiss Cloud IAM.")
    llms_lines.append(f"- [RSS Releases & Research Feed]({BASE_URL}/feed.xml)")
    llms_lines.append("")

    llms_lines.append("## Empirical Research (12 Published Technical Notes)")
    llms_lines.append("")
    for code, title, url in TECHNICAL_NOTES:
        llms_lines.append(f"- [{code}: {title}]({url})")
    llms_lines.append("")

    out_dir.mkdir(parents=True, exist_ok=True)
    llms_txt = out_dir / "llms.txt"
    llms_full = out_dir / "llms-full.txt"
    llms_txt.write_text("\n".join(llms_lines).strip() + "\n", encoding="utf-8")
    llms_full.write_text("\n".join(full_chunks).strip() + "\n", encoding="utf-8")
    return llms_txt, llms_full


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate Amortia llms.txt and llms-full.txt")
    parser.add_argument("--repo-root", default=".", help="Path to amortia repo root")
    parser.add_argument("--out-dir", default="site", help="Output directory for llms.txt & llms-full.txt")
    args = parser.parse_args()
    llms_txt, llms_full = generate_llms_files(Path(args.repo_root).resolve(), Path(args.out_dir).resolve())
    print(
        f"[generate_llms_txt] Wrote {llms_txt} ({llms_txt.stat().st_size:,} B) "
        f"& {llms_full} ({llms_full.stat().st_size:,} B)"
    )


if __name__ == "__main__":
    main()

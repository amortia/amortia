"""Automated regression tests for the Amortia public website and docs build."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_website_build_and_qa_gate(tmp_path: Path) -> None:
    out_dir = tmp_path / "_site"
    source_sitemap = REPO_ROOT / "site/sitemap.xml"
    sitemap_before = source_sitemap.read_bytes() if source_sitemap.exists() else None

    build = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts/build_site.py"),
            "--repo-root",
            str(REPO_ROOT),
            "--out-dir",
            str(out_dir),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert build.returncode == 0, f"build_site.py failed:\n{build.stdout}\n{build.stderr}"

    # A23: Building into tmp_path must never mutate tracked site/sitemap.xml
    sitemap_after = source_sitemap.read_bytes() if source_sitemap.exists() else None
    assert sitemap_after == sitemap_before, "build_site.py mutated tracked site/sitemap.xml without --sync-source-sitemap"

    # A04 & A10: Verify fingerprinted katex-init.js and RFC 9116 security.txt are emitted
    assert list((out_dir / "js").glob("katex-init.*.js")), "Expected fingerprinted js/katex-init.<sha8>.js"
    assert (out_dir / ".well-known/security.txt").exists(), "Expected .well-known/security.txt in built site"

    llms = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts/generate_llms_txt.py"),
            "--repo-root",
            str(REPO_ROOT),
            "--out-dir",
            str(out_dir),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert llms.returncode == 0, f"generate_llms_txt.py failed:\n{llms.stdout}\n{llms.stderr}"

    qa = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts/qa_audit.py"),
            "--repo-root",
            str(REPO_ROOT),
            "--site-dir",
            str(out_dir),
            "--verify-docs-from-source",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert qa.returncode == 0, f"qa_audit.py failed:\n{qa.stdout}\n{qa.stderr}"

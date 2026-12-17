"""Automated regression tests for the Amortia public website and docs build."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_website_build_and_qa_gate(tmp_path: Path) -> None:
    out_dir = tmp_path / "_site"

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

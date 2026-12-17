#!/usr/bin/env python3
"""Assemble the static Amortia website with asset fingerprinting, legacy redirects,
unified sitemap, and manifest verification.

Usage:
    python3 scripts/build_site.py --repo-root . --out-dir _site
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import shutil
import subprocess
from datetime import UTC, datetime
from email.utils import format_datetime
from pathlib import Path

import yaml

BASE_URL = "https://amortia.cloud"

LEGACY_REDIRECT_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Moved Permanently — L2 Batch Settlement | Amortia Docs</title>
  <meta name="robots" content="noindex, follow" />
  <link rel="canonical" href="https://amortia.cloud/docs/capabilities/l2-settlement/" />
  <meta http-equiv="refresh" content="0; url=/docs/capabilities/l2-settlement/" />
  <style>
    body { font-family: -apple-system, BlinkMacSystemFont, sans-serif; background: #070B16; color: #F8FAFC; padding: 48px 24px; line-height: 1.6; }
    a { color: #38BDF8; text-decoration: underline; text-underline-offset: 3px; }
  </style>
</head>
<body>
  <h1>This page has moved</h1>
  <p>Layer-2 Batch Settlement documentation is located at <a href="/docs/capabilities/l2-settlement/">/docs/capabilities/l2-settlement/</a>.</p>
</body>
</html>
"""


def _sha8(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:8]


def _extract_docs_entries(mkdocs_path: Path) -> list[tuple[str, Path]]:
    class _SafeLoader(yaml.SafeLoader):
        pass

    _SafeLoader.add_multi_constructor("tag:yaml.org,2002:python/", lambda loader, suffix, node: None)
    cfg = yaml.load(mkdocs_path.read_text(encoding="utf-8"), Loader=_SafeLoader)
    entries: list[tuple[str, Path]] = []
    repo_root = mkdocs_path.parent

    def _walk(node: object) -> None:
        if isinstance(node, dict):
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)
        elif isinstance(node, str) and node.endswith(".md"):
            clean = node.strip().lstrip("/")
            src_path = repo_root / "docs" / clean
            if clean == "index.md":
                entries.append((f"{BASE_URL}/docs/", src_path))
            elif clean.endswith("/index.md"):
                entries.append((f"{BASE_URL}/docs/{clean[:-len('index.md')]}", src_path))
            else:
                entries.append((f"{BASE_URL}/docs/{clean[:-3]}/", src_path))

    _walk(cfg.get("nav") or [])
    deduped: list[tuple[str, Path]] = []
    seen_urls: set[str] = set()
    for url, src in entries:
        if url not in seen_urls:
            seen_urls.add(url)
            deduped.append((url, src))
    return deduped


def _git_lastmod(repo_root: Path, src_path: Path) -> str:
    try:
        rel = src_path.relative_to(repo_root)
        res = subprocess.run(
            ["git", "log", "-1", "--format=%cs", "--", str(rel)],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        date_str = res.stdout.strip()
        if res.returncode == 0 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
            return date_str
    except (ValueError, OSError):
        pass
    if src_path.exists():
        return datetime.fromtimestamp(src_path.stat().st_mtime, tz=UTC).strftime("%Y-%m-%d")
    return datetime.now(tz=UTC).strftime("%Y-%m-%d")


def generate_sitemap(repo_root: Path, out_path: Path) -> int:
    manifest = json.loads((repo_root / "site/data/manifest.json").read_text(encoding="utf-8"))
    urls: list[tuple[str, Path]] = [
        (f"{BASE_URL}/", repo_root / "site/index.html"),
        (f"{BASE_URL}/research.html", repo_root / "site/research.html"),
        (f"{BASE_URL}/about.html", repo_root / "site/about.html"),
        (f"{BASE_URL}/brand/brand-kit.html", repo_root / "brand/brand-kit.html"),
        (f"{BASE_URL}/legal.html", repo_root / "site/legal.html"),
        (f"{BASE_URL}/compare/litellm.html", repo_root / "site/compare/litellm.html"),
        (f"{BASE_URL}/compare/portkey.html", repo_root / "site/compare/portkey.html"),
        (f"{BASE_URL}/solutions/claude-code-spend-cap.html", repo_root / "site/solutions/claude-code-spend-cap.html"),
        (f"{BASE_URL}/solutions/eu-ai-act-finma-audit.html", repo_root / "site/solutions/eu-ai-act-finma-audit.html"),
        (f"{BASE_URL}/docs/demos/wire-walkthrough.html", repo_root / "docs/demos/wire-walkthrough.html"),
    ]
    for item in manifest["research"]:
        rel_url = item["url"].lstrip("/")
        urls.append((f"{BASE_URL}/{rel_url}", repo_root / "site" / rel_url))

    urls.extend(_extract_docs_entries(repo_root / "mkdocs.yml"))

    seen: set[str] = set()
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for loc, src_path in urls:
        if loc in seen:
            continue
        seen.add(loc)
        lastmod = _git_lastmod(repo_root, src_path)
        lines.extend([
            "  <url>",
            f"    <loc>{loc}</loc>",
            f"    <lastmod>{lastmod}</lastmod>",
            "  </url>",
        ])
    lines.append("</urlset>")
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(seen)


def generate_rss_feed(repo_root: Path, out_path: Path) -> int:
    """Generate RSS 2.0 feed (/feed.xml) for Core releases & published Technical Notes (A24)."""
    manifest = json.loads((repo_root / "site/data/manifest.json").read_text(encoding="utf-8"))
    now_rfc = format_datetime(datetime.now(tz=UTC))
    items: list[str] = [
        (
            "    <item>\n"
            f"      <title>{html.escape('Amortia Core v1.0.0 GA — Spend Firewall, /authz Hook & WORM Audit Vault')}</title>\n"
            f"      <link>{BASE_URL}/docs/getting-started/changelog/</link>\n"
            f'      <guid isPermaLink="true">{BASE_URL}/docs/getting-started/changelog/#v100</guid>\n'
            f"      <description>{html.escape('Open-source Apache-2.0 Core v1.0.0 general availability: pre-call USD spend caps, hot-reloaded kill-switch, Traefik/NGINX/Envoy/Kong/LiteLLM /authz hook, and zero-PII SHA-256 WORM receipts.')}</description>\n"
            "    </item>"
        )
    ]

    for note in reversed(manifest["research"]):
        note_id = str(note.get("id", "")).strip()
        title = str(note.get("title", "")).strip()
        summary = str(note.get("headline", "") or note.get("summary", "") or title).strip()
        rel_url = str(note.get("url", "")).lstrip("/")
        link = f"{BASE_URL}/{rel_url}"
        items.append(
            "    <item>\n"
            f"      <title>{html.escape(f'{note_id}: {title}')}</title>\n"
            f"      <link>{link}</link>\n"
            f"      <guid isPermaLink=\"true\">{link}</guid>\n"
            f"      <description>{html.escape(summary)}</description>\n"
            "    </item>"
        )

    rss_xml = "\n".join([
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">',
        "  <channel>",
        "    <title>Amortia Releases &amp; Research Benchmarks</title>",
        f"    <link>{BASE_URL}/</link>",
        f'    <atom:link href="{BASE_URL}/feed.xml" rel="self" type="application/rss+xml" />',
        "    <description>Open-source AI agent spend firewall releases and empirical benchmark technical notes from Amortia.</description>",
        "    <language>en-us</language>",
        f"    <lastBuildDate>{now_rfc}</lastBuildDate>",
        *items,
        "  </channel>",
        "</rss>",
    ])
    out_path.write_text(rss_xml + "\n", encoding="utf-8")
    return len(items)


def render_partials(repo_root: Path, out_dir: Path) -> int:
    """Expand <!-- @include:header ... --> and <!-- @include:footer ... --> across built HTML pages (A06, A11)."""
    partials_dir = repo_root / "site/_partials"
    header_tpl = (partials_dir / "header.html").read_text(encoding="utf-8")
    footer_tpl = (partials_dir / "footer.html").read_text(encoding="utf-8")

    include_re = re.compile(r"<!--\s*@include:(header|footer)([^>]*?)-->")
    attr_re = re.compile(r'(\w+)="([^"]*)"')
    pages_rendered = 0

    for html_file in out_dir.rglob("*.html"):
        rel_html = str(html_file.relative_to(out_dir)).replace("\\", "/")
        if rel_html.startswith("docs/"):
            continue
        txt = html_file.read_text(encoding="utf-8")
        if "@include:" not in txt:
            continue

        def _replace(match: re.Match[str]) -> str:
            kind = match.group(1)
            attrs = dict(attr_re.findall(match.group(2)))
            root = attrs.get("root", "")
            active = attrs.get("active", "")
            home_url = "/" if root in {"", "/", "../"} else root
            home_anchor = "" if active == "home" else "/"
            tpl = header_tpl if kind == "header" else footer_tpl
            replacements = {
                "{{ROOT}}": root,
                "{{HOME_URL}}": home_url,
                "{{HOME_ANCHOR}}": home_anchor,
                "{{ACTIVE_RESEARCH_CLASS}}": " active" if active == "research" else "",
                "{{ACTIVE_RESEARCH_CLASS_ATTR}}": ' class="active"' if active == "research" else "",
                "{{ACTIVE_RESEARCH_ARIA}}": ' aria-current="page"' if active == "research" else "",
                "{{ACTIVE_COMPANY_CLASS}}": " active" if active in {"about", "legal"} else "",
                "{{ACTIVE_ABOUT_CLASS_ATTR}}": ' class="active"' if active == "about" else "",
                "{{ACTIVE_ABOUT_ARIA}}": ' aria-current="page"' if active == "about" else "",
                "{{ACTIVE_LEGAL_CLASS_ATTR}}": ' class="active"' if active == "legal" else "",
                "{{ACTIVE_LEGAL_ARIA}}": ' aria-current="page"' if active == "legal" else "",
            }
            out = tpl
            for key, val in replacements.items():
                out = out.replace(key, val)
            return out

        rendered = include_re.sub(_replace, txt)
        if rendered != txt:
            html_file.write_text(rendered, encoding="utf-8")
            pages_rendered += 1

    return pages_rendered


def fingerprint_assets(out_dir: Path) -> dict[str, str]:
    """Create content-hashed copies of shared CSS/JS assets and rewrite HTML references.
    Keeps original unhashed files on disk so cached HTML during rollout never 404s (F21).
    """
    targets = [
        "css/design-system.css",
        "css/research-article.css",
        "js/main.js",
        "js/analytics.js",
        "js/katex-init.js",
        "js/brand-kit.js",
    ]
    mapping: dict[str, str] = {}
    for rel in targets:
        src = out_dir / rel
        if not src.exists():
            continue
        h = _sha8(src)
        hashed_name = f"{src.stem}.{h}{src.suffix}"
        dst = src.with_name(hashed_name)
        shutil.copy2(src, dst)
        mapping[rel] = str(dst.relative_to(out_dir)).replace("\\", "/")

    if not mapping:
        return mapping

    for html_file in out_dir.rglob("*.html"):
        # Skip MkDocs generated docs folder (handled by MkDocs) except wire-walkthrough
        rel_html = str(html_file.relative_to(out_dir)).replace("\\", "/")
        if rel_html.startswith("docs/") and not rel_html.endswith("wire-walkthrough.html"):
            continue
        txt = html_file.read_text(encoding="utf-8")
        orig = txt
        for old_rel, new_rel in mapping.items():
            # Match both relative ("css/...", "../css/...", "/css/...")
            txt = re.sub(
                rf'(href|src)="((?:\.\./|/)?){re.escape(old_rel)}"',
                rf'\1="\2{new_rel}"',
                txt,
            )
        if txt != orig:
            html_file.write_text(txt, encoding="utf-8")

    return mapping


def build_site(
    repo_root: Path,
    out_dir: Path,
    copy_prebuilt_docs: bool = False,
    preserve_docs: bool = False,
    sync_source_sitemap: bool = False,
) -> None:
    if out_dir.exists() and not preserve_docs:
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Copy static site files (skip .DS_Store and build-time _partials)
    shutil.copytree(
        repo_root / "site",
        out_dir,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns(".DS_Store", "_partials"),
    )

    # 2. Copy brand assets & root favicon
    shutil.copytree(
        repo_root / "brand",
        out_dir / "brand",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns(".DS_Store"),
    )
    favicon = repo_root / "brand/png/favicon.ico"
    if favicon.exists():
        shutil.copy2(favicon, out_dir / "favicon.ico")

    # 3. Copy prebuilt docs if requested (for local testing when mkdocs CLI is not installed)
    if copy_prebuilt_docs and (repo_root / "build/docs").exists():
        shutil.copytree(
            repo_root / "build/docs",
            out_dir / "docs",
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns(".DS_Store"),
        )
        # Ensure latest wire-walkthrough.html and docs assets are synced
        if (repo_root / "docs/demos/wire-walkthrough.html").exists():
            (out_dir / "docs/demos").mkdir(parents=True, exist_ok=True)
            shutil.copy2(
                repo_root / "docs/demos/wire-walkthrough.html",
                out_dir / "docs/demos/wire-walkthrough.html",
            )
        if (repo_root / "docs/stylesheets/extra.css").exists():
            (out_dir / "docs/stylesheets").mkdir(parents=True, exist_ok=True)
            shutil.copy2(
                repo_root / "docs/stylesheets/extra.css",
                out_dir / "docs/stylesheets/extra.css",
            )
        if (repo_root / "docs/assets/fonts").exists():
            shutil.copytree(
                repo_root / "docs/assets/fonts",
                out_dir / "docs/assets/fonts",
                dirs_exist_ok=True,
            )

    # 4. Write legacy redirect page for /docs/capabilities/batch-settlement/ -> /docs/capabilities/l2-settlement/ (F04)
    legacy_dir = out_dir / "docs/capabilities/batch-settlement"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / "index.html").write_text(LEGACY_REDIRECT_HTML, encoding="utf-8")

    # 5. Render shared header/footer partials across all static HTML pages (A06, A11)
    partial_pages = render_partials(repo_root, out_dir)

    # 6. Generate unified sitemap.xml & RSS feed.xml in out_dir (only sync back to site/sitemap.xml if explicitly requested — A23)
    url_count = generate_sitemap(repo_root, out_dir / "sitemap.xml")
    feed_count = generate_rss_feed(repo_root, out_dir / "feed.xml")
    if sync_source_sitemap:
        shutil.copy2(out_dir / "sitemap.xml", repo_root / "site/sitemap.xml")

    # 7. Fingerprint CSS/JS assets (F21)
    fingerprints = fingerprint_assets(out_dir)

    # 8. GitHub Pages .nojekyll
    (out_dir / ".nojekyll").touch()

    print(
        f"[build_site] Assembled {out_dir} | partials={partial_pages} | "
        f"sitemap URLs={url_count} | rss items={feed_count} | fingerprinted={fingerprints}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Build Amortia static site with fingerprinting & redirects")
    parser.add_argument("--repo-root", default=".", help="Path to repository root")
    parser.add_argument("--out-dir", default="_site", help="Output build directory")
    parser.add_argument(
        "--copy-prebuilt-docs",
        action="store_true",
        help="Copy existing build/docs into _site/docs for local verification without mkdocs CLI",
    )
    parser.add_argument(
        "--preserve-docs",
        action="store_true",
        help="Keep pre-populated _site/docs (e.g. from mkdocs build) while syncing site assets and legacy redirects",
    )
    parser.add_argument(
        "--sync-source-sitemap",
        action="store_true",
        help="Also copy the generated sitemap.xml back into site/sitemap.xml (off by default to keep working tree clean)",
    )
    args = parser.parse_args()
    build_site(
        Path(args.repo_root).resolve(),
        Path(args.out_dir).resolve(),
        copy_prebuilt_docs=args.copy_prebuilt_docs,
        preserve_docs=args.preserve_docs,
        sync_source_sitemap=args.sync_source_sitemap,
    )


if __name__ == "__main__":
    main()

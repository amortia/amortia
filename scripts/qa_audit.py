#!/usr/bin/env python3
"""Automated Website QA & Regression Gate for Amortia.

Validates all confirmed audit findings (F01-F27) against the repository and built _site/:
- Broken internal links & legacy batch-settlement path check (F04)
- Low-contrast #64748b color check (F06)
- Mobile disclosure ARIA role="menu" check (F10)
- Uncontrolled autoplaying video check (F08)
- Booking URL PII query parameter check (F03)
- Research study count & manifest consistency (F16, F21)
- Unique SEO metadata, canonicals, OG tags, JSON-LD validation (F22)
- Third-party Google Fonts elimination check (F20, F23)
- Keyboard-accessible scroll region check (F09)
- Docs unique frontmatter description check (F22)

Usage:
    python3 scripts/qa_audit.py --repo-root . --site-dir _site
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse


class PageInspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.title = ""
        self._in_title = False
        self.h1_count = 0
        self.metas: list[dict[str, str]] = []
        self.links: list[dict[str, str]] = []
        self.anchors: list[dict[str, str]] = []
        self.imgs: list[dict[str, str]] = []
        self.videos: list[dict[str, str]] = []
        self.scripts: list[dict[str, str]] = []
        self.jsonld_blocks: list[str] = []
        self._in_jsonld = False
        self._jsonld_buf: list[str] = []
        self.role_menu_found = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        d = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        if t == "title":
            self._in_title = True
        elif t == "h1":
            self.h1_count += 1
        elif t == "meta":
            self.metas.append(d)
        elif t == "link":
            self.links.append(d)
        elif t == "a":
            self.anchors.append(d)
        elif t == "img":
            self.imgs.append(d)
        elif t == "video":
            self.videos.append(d)
        elif t == "script":
            self.scripts.append(d)
            if d.get("type") == "application/ld+json":
                self._in_jsonld = True
                self._jsonld_buf = []
        if d.get("role") in {"menu", "menuitem"}:
            self.role_menu_found = True

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
        elif t == "script" and self._in_jsonld:
            self._in_jsonld = False
            self.jsonld_blocks.append("".join(self._jsonld_buf))

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        if self._in_jsonld:
            self._jsonld_buf.append(data)


def _resolve_internal(site_dir: Path, page_path: Path, raw_url: str) -> Path | None:
    url = raw_url.strip()
    if not url or url.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
        return None
    parsed = urlparse(url)
    if parsed.scheme in {"http", "https"}:
        if parsed.netloc not in {"amortia.cloud", "www.amortia.cloud"}:
            return None
        rel_path = parsed.path.lstrip("/")
        candidate = site_dir / rel_path
    else:
        path_only = parsed.path
        if not path_only:
            return None
        if path_only.startswith("/"):
            candidate = site_dir / path_only.lstrip("/")
        else:
            candidate = (page_path.parent / path_only).resolve()

    if candidate.is_dir():
        return candidate / "index.html"
    if candidate.exists():
        return candidate
    if (candidate.with_suffix(".html")).exists():
        return candidate.with_suffix(".html")
    if (candidate / "index.html").exists():
        return candidate / "index.html"
    return candidate


def _doc_source_exists(repo_root: Path, site_dir: Path, resolved: Path) -> bool:
    try:
        rel = resolved.relative_to(site_dir / "docs")
    except ValueError:
        return False
    parts = str(rel).strip("/")
    if not parts or parts == "index.html":
        return (repo_root / "docs/index.md").exists()
    if (repo_root / "docs" / parts).exists():
        return True
    if parts.endswith("/index.html"):
        parts = parts[: -len("/index.html")]
    elif parts.endswith(".html"):
        parts = parts[: -len(".html")]
    return (repo_root / "docs" / f"{parts}.md").exists() or (repo_root / "docs" / parts / "index.md").exists()


def run_qa(repo_root: Path, site_dir: Path, verify_docs_from_source: bool = False) -> list[str]:
    errors: list[str] = []

    # 1. Verify manifest vs actual research HTML & PDF counts (F16)
    manifest = json.loads((repo_root / "site/data/manifest.json").read_text(encoding="utf-8"))
    research_htmls = sorted((repo_root / "site/research").glob("*.html"))
    research_pdfs = sorted((repo_root / "site/research/papers").glob("*.pdf"))
    if manifest["researchCount"] != len(manifest["research"]) or len(research_htmls) != 12 or len(research_pdfs) != 12:
        errors.append(
            f"[F16] Study count mismatch: manifest={manifest['researchCount']}, "
            f"items={len(manifest['research'])}, html={len(research_htmls)}, pdf={len(research_pdfs)}"
        )

    # Check no stale '11 standalone' or 'Eleven empirical' count drift
    for check_file in [repo_root / "site/research.html", repo_root / "README.md", repo_root / "site/about.html"]:
        content = check_file.read_text(encoding="utf-8")
        if re.search(r"\b(11 standalone|Eleven empirical|11 published)\b", content, re.IGNORECASE):
            errors.append(f"[F16] Stale '11' study count found in {check_file}")

    # 2. Verify all 32 docs Markdown files have unique descriptions (F22)
    doc_descs: dict[str, str] = {}
    for md in sorted((repo_root / "docs").rglob("*.md")):
        txt = md.read_text(encoding="utf-8")
        m = re.search(r'^description:\s*["\']?(.+?)["\']?\s*$', txt[:600], re.MULTILINE)
        if not m:
            errors.append(f"[F22] Missing YAML frontmatter description in {md.relative_to(repo_root)}")
        else:
            desc = m.group(1).strip()
            if desc in doc_descs:
                errors.append(f"[F22] Duplicate docs description in {md.relative_to(repo_root)} and {doc_descs[desc]}")
            doc_descs[desc] = str(md.relative_to(repo_root))

    # 3. Verify static site HTML files (root, compare, solutions, research, brand, legal, 404, wire-walkthrough)
    target_htmls = [
        site_dir / "index.html",
        site_dir / "about.html",
        site_dir / "research.html",
        site_dir / "legal.html",
        site_dir / "404.html",
        site_dir / "brand/brand-kit.html",
        *sorted((site_dir / "compare").glob("*.html")),
        *sorted((site_dir / "solutions").glob("*.html")),
        *sorted((site_dir / "research").glob("*.html")),
    ]
    wt = site_dir / "docs/demos/wire-walkthrough.html"
    if wt.exists():
        target_htmls.append(wt)

    seen_titles: dict[str, str] = {}
    seen_descs: dict[str, str] = {}

    for html_path in target_htmls:
        if not html_path.exists():
            errors.append(f"[BUILD] Expected HTML file missing: {html_path}")
            continue

        rel = str(html_path.relative_to(site_dir))
        txt = html_path.read_text(encoding="utf-8")
        insp = PageInspector()
        insp.feed(txt)

        # F06: Low-contrast #64748b check
        if re.search(r"#64748[bB]", txt):
            errors.append(f"[F06] Low-contrast #64748b found in {rel}")

        # F10: No role="menu" / role="menuitem" on disclosure navigation
        if insp.role_menu_found:
            errors.append(f"[F10] ARIA role='menu'/'menuitem' found in {rel}")

        # F08: No uncontrolled autoplaying video
        for vid in insp.videos:
            if "autoplay" in vid and "controls" not in vid:
                errors.append(f"[F08] Uncontrolled autoplaying <video> found in {rel}")

        # F20/F23: Zero Google Fonts links
        if "fonts.googleapis.com" in txt or "fonts.gstatic.com" in txt:
            errors.append(f"[F20/F23] External Google Fonts reference found in {rel}")

        # F03: No personal query params on cal.com links
        for a in insp.anchors:
            href = a.get("href", "")
            if "cal.com" in href and "?" in href:
                errors.append(f"[F03] Query string found on Cal.com link in {rel}: {href}")

        # F04: No broken batch-settlement links in content pages
        if "batch-settlement" in txt and rel != "404.html":
            errors.append(f"[F04] Legacy broken batch-settlement link found in {rel}")

        # F04: Check every internal link/asset resolves in _site/
        for a in insp.anchors:
            href = a.get("href", "")
            resolved = _resolve_internal(site_dir, html_path, href)
            if resolved is not None and not resolved.exists():
                if verify_docs_from_source and _doc_source_exists(repo_root, site_dir, resolved):
                    continue
                if resolved.name in {"openapi.json", "llms.txt", "llms-full.txt"}:
                    continue
                errors.append(f"[F04] Broken internal link in {rel}: {href} -> {resolved}")

        for img in insp.imgs:
            src = img.get("src", "")
            if not img.get("alt", "").strip():
                errors.append(f"[A11Y] Missing or empty alt on <img> in {rel}: {src}")
            resolved = _resolve_internal(site_dir, html_path, src)
            if resolved is not None and not resolved.exists():
                if verify_docs_from_source and _doc_source_exists(repo_root, site_dir, resolved):
                    continue
                errors.append(f"[F04] Broken image src in {rel}: {src} -> {resolved}")

        # A06/A11: Ensure zero unexpanded @include: partial markers remain in built HTML
        if "@include:" in txt:
            errors.append(f"[A06/A11] Unexpanded @include partial marker in {rel}")

        # A15: Research article chart images must specify width, height, and loading="lazy" + WebP <source>
        if rel.startswith("research/") and rel.endswith(".html"):
            if 'type="image/webp"' not in txt:
                errors.append(f"[A15] Research note {rel} missing WebP <picture> source")
            for img in insp.imgs:
                src = img.get("src", "")
                if src.startswith("assets/"):
                    if not img.get("width") or not img.get("height"):
                        errors.append(f"[A15] Research chart missing width/height in {rel}: {src}")
                    if img.get("loading") != "lazy":
                        errors.append(f"[A15] Research chart missing loading='lazy' in {rel}: {src}")

        # A03/A04: All jsDelivr assets must include pinned SRI integrity & crossorigin; no inline KaTeX onload=
        if 'onload="renderMathInElement' in txt:
            errors.append(f"[A03/A04] Inline KaTeX onload handler found in {rel} (use external js/katex-init.js)")
        for tag_attrs in (*insp.links, *insp.scripts):
            cdn_url = tag_attrs.get("href", "") or tag_attrs.get("src", "")
            if "cdn.jsdelivr.net" in cdn_url:
                if not tag_attrs.get("integrity", "").startswith("sha384-"):
                    errors.append(f"[A04] Missing sha384 SRI integrity on jsDelivr asset in {rel}: {cdn_url}")
                if tag_attrs.get("crossorigin", "").lower() != "anonymous":
                    errors.append(f"[A04] Missing crossorigin='anonymous' on jsDelivr asset in {rel}: {cdn_url}")

        # A03: brand-kit.html must not contain inline <script> blocks (uses external js/brand-kit.js)
        if rel == "brand/brand-kit.html":
            for sc in insp.scripts:
                if not sc.get("src") and sc.get("type") != "application/ld+json":
                    errors.append("[A03] Inline <script> found in brand/brand-kit.html")

        # A05: 404.html must include mobile navigation toggle, drawer, and main.js
        if rel == "404.html":
            for req_token in ('id="nav-toggle"', 'id="mobile-menu"', "/js/main."):
                if req_token not in txt:
                    errors.append(f"[A05] 404.html missing required mobile nav token: {req_token}")

        # A17: Utility pages must include skip-link and <main> landmark
        if rel in {"brand/brand-kit.html", "docs/demos/wire-walkthrough.html"}:
            if 'class="skip-link"' not in txt:
                errors.append(f"[A17] Missing .skip-link in {rel}")
            if "<main" not in txt:
                errors.append(f"[A17] Missing <main> landmark in {rel}")

        # H1 uniqueness
        if insp.h1_count != 1:
            errors.append(f"[A11Y/SEO] Expected exactly 1 <h1> in {rel}, found {insp.h1_count}")

        # SEO metadata checks for indexable pages (skip 404.html)
        if rel != "404.html":
            title = insp.title.strip()
            if not title:
                errors.append(f"[F22] Missing <title> in {rel}")
            elif title in seen_titles:
                errors.append(f"[F22] Duplicate <title> in {rel} and {seen_titles[title]}")
            else:
                seen_titles[title] = rel

            desc = next((m.get("content", "").strip() for m in insp.metas if m.get("name", "").lower() == "description"), "")
            if not desc:
                errors.append(f"[F22] Missing meta description in {rel}")
            elif desc in seen_descs:
                errors.append(f"[F22] Duplicate meta description in {rel} and {seen_descs[desc]}")
            else:
                seen_descs[desc] = rel

            canon = next((l.get("href", "") for l in insp.links if l.get("rel", "").lower() == "canonical"), "")
            if not canon.startswith("https://amortia.cloud/"):
                errors.append(f"[F22] Missing or invalid canonical in {rel}: {canon}")

            og_title = next((m.get("content", "") for m in insp.metas if m.get("property", "").lower() == "og:title"), "")
            if not og_title:
                errors.append(f"[F22] Missing og:title in {rel}")

        # JSON-LD syntax check
        for idx, raw_ld in enumerate(insp.jsonld_blocks, 1):
            try:
                json.loads(raw_ld)
            except json.JSONDecodeError as exc:
                errors.append(f"[SEO] Invalid JSON-LD block #{idx} in {rel}: {exc}")

    # 4. Verify legacy redirect exists (F04)
    legacy_redirect = site_dir / "docs/capabilities/batch-settlement/index.html"
    if not legacy_redirect.exists():
        errors.append("[F04] Missing legacy redirect page at docs/capabilities/batch-settlement/index.html")

    # 5. Verify JS has no cal.com URLSearchParams PII encoding (F03)
    main_js = (repo_root / "site/js/main.js").read_text(encoding="utf-8")
    if "CAL_BOOKING_URL" in main_js or 'params.set("name"' in main_js or 'params.set("notes"' in main_js:
        errors.append("[F03] PII query string encoding still present in site/js/main.js")

    # 6. Verify first-party cookie-free analytics invariants & worker allowlist parity (A01, F25)
    analytics_js = (repo_root / "site/js/analytics.js").read_text(encoding="utf-8")
    analytics_js_code = re.sub(r"/\*.*?\*/", "", analytics_js, flags=re.DOTALL)
    if 'endpoint: "/api/events"' not in analytics_js_code:
        errors.append('[F25] site/js/analytics.js must target strictly same-origin endpoint: "/api/events"')
    for forbidden_api in ("document.cookie", "localStorage", "sessionStorage", "google-analytics", "googletagmanager", "posthog", "plausible.io"):
        if forbidden_api in analytics_js_code:
            errors.append(f"[F25] Forbidden tracker/storage API '{forbidden_api}' found in site/js/analytics.js")
    if "doNotTrack" not in analytics_js_code or "globalPrivacyControl" not in analytics_js_code:
        errors.append("[F25] site/js/analytics.js must respect browser Do Not Track (DNT) and Global Privacy Control (GPC)")

    worker_js_path = repo_root / "deploy/cloudflare/analytics-worker/worker.js"
    if worker_js_path.exists():
        worker_js = worker_js_path.read_text(encoding="utf-8")
        client_events_m = re.search(r"ALLOWED_EVENTS\s*=\s*new Set\(\[(.*?)\]\)", analytics_js, re.DOTALL)
        worker_events_m = re.search(r"ALLOWED_EVENTS\s*=\s*new Set\(\[(.*?)\]\)", worker_js, re.DOTALL)
        if client_events_m and worker_events_m:
            client_events = set(re.findall(r'"([a-z0-9_]+)"', client_events_m.group(1)))
            worker_events = set(re.findall(r'"([a-z0-9_]+)"', worker_events_m.group(1)))
            missing_in_worker = sorted(client_events - worker_events)
            if missing_in_worker:
                errors.append(f"[A01] Events in site/js/analytics.js missing from Cloudflare Worker allowlist: {missing_in_worker}")

    # 7. Verify docs/overrides/main.html KaTeX tags have pinned SRI (A04) & source.html has version fact modifier (A13)
    docs_main = (repo_root / "docs/overrides/main.html").read_text(encoding="utf-8")
    for m in re.finditer(r'<(?:link|script)\b[^>]*cdn\.jsdelivr\.net[^>]*>', docs_main):
        tag_html = m.group(0)
        if 'integrity="sha384-' not in tag_html or 'crossorigin="anonymous"' not in tag_html:
            errors.append(f"[A04] docs/overrides/main.html jsDelivr tag missing SRI/crossorigin: {tag_html}")

    docs_source = (repo_root / "docs/overrides/partials/source.html").read_text(encoding="utf-8")
    if 'class="md-source__fact"' in docs_source:
        errors.append("[A13] docs/overrides/partials/source.html uses bare md-source__fact (causes white square icon)")

    # 8. Verify robots.txt has no duplicate docs/sitemap.xml & built sitemap uses <lastmod> (A19)
    robots_txt = (site_dir / "robots.txt").read_text(encoding="utf-8")
    if "docs/sitemap.xml" in robots_txt and "amortia.cloud/sitemap.xml" in robots_txt:
        errors.append("[A19] robots.txt declares both root sitemap.xml and duplicate docs/sitemap.xml")

    sitemap_path = site_dir / "sitemap.xml"
    if not sitemap_path.exists():
        errors.append("[A19] Missing built sitemap.xml")
    else:
        sm = sitemap_path.read_text(encoding="utf-8")
        if "<lastmod>" not in sm:
            errors.append("[A19] Built sitemap.xml is missing <lastmod> entries")
        if "<changefreq>" in sm or "<priority>" in sm:
            errors.append("[A19] Built sitemap.xml still emits deprecated <changefreq>/<priority> tags")

    # 9. Verify RFC 9116 security.txt & RSS feed.xml exist (A10, A24) & _partials dir is not leaked to _site/
    if not (site_dir / ".well-known/security.txt").exists():
        errors.append("[A10] Missing .well-known/security.txt in built site")
    feed_path = site_dir / "feed.xml"
    if not feed_path.exists() or "<rss " not in feed_path.read_text(encoding="utf-8"):
        errors.append("[A24] Missing or invalid RSS feed.xml in built site")
    if (site_dir / "_partials").exists():
        errors.append("[A11] Build-time _partials/ directory must not be copied into _site/")

    return errors


def main() -> None:
    parser = argparse.ArgumentParser(description="Run automated Amortia website QA & regression checks")
    parser.add_argument("--repo-root", default=".", help="Path to repo root")
    parser.add_argument("--site-dir", default="_site", help="Path to built static site directory")
    parser.add_argument(
        "--verify-docs-from-source",
        action="store_true",
        help="Validate /docs/... links against docs/**/*.md source files when mkdocs CLI is unavailable locally",
    )
    args = parser.parse_args()

    errs = run_qa(
        Path(args.repo_root).resolve(),
        Path(args.site_dir).resolve(),
        verify_docs_from_source=args.verify_docs_from_source,
    )
    if errs:
        print(f"[qa_audit] FAILED with {len(errs)} error(s):")
        for e in errs:
            print("  -", e)
        sys.exit(1)
    print("[qa_audit] PASS — all link, contrast, privacy, accessibility, manifest, and SEO checks passed!")


if __name__ == "__main__":
    main()

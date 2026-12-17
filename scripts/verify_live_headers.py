#!/usr/bin/env python3
"""Non-invasive live HTTP security header & endpoint smoke verifier for amortia.cloud.

Usage:
    python3 scripts/verify_live_headers.py --base-url https://amortia.cloud
"""

from __future__ import annotations

import argparse
import sys
import urllib.error
import urllib.request

REQUIRED_HEADERS = {
    "strict-transport-security": "max-age=",
    "x-frame-options": "deny",
    "x-content-type-options": "nosniff",
    "referrer-policy": "strict-origin-when-cross-origin",
    "permissions-policy": "camera=()",
}

REQUIRED_ENDPOINTS = [
    "/",
    "/robots.txt",
    "/sitemap.xml",
    "/feed.xml",
    "/.well-known/security.txt",
    "/llms.txt",
    "/openapi.json",
    "/compare/litellm.html",
    "/compare/portkey.html",
    "/solutions/claude-code-spend-cap.html",
    "/solutions/eu-ai-act-finma-audit.html",
]


def _fetch(url: str, method: str = "HEAD") -> tuple[int, dict[str, str]]:
    req = urllib.request.Request(url, method=method, headers={"User-Agent": "Amortia-Header-Check/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify live HTTP security headers and core endpoints")
    parser.add_argument("--base-url", default="https://amortia.cloud", help="Target origin")
    parser.add_argument("--require-enforced-csp", action="store_true", help="Fail if CSP is still Report-Only")
    args = parser.parse_args()

    base = args.base_url.rstrip("/")
    errors: list[str] = []

    status, headers = _fetch(f"{base}/", method="GET")
    if status != 200:
        errors.append(f"Root {base}/ returned HTTP {status}")

    for name, expected_sub in REQUIRED_HEADERS.items():
        val = headers.get(name, "")
        if expected_sub not in val.lower():
            errors.append(f"Header {name!r} missing or invalid: got {val!r}")

    csp_enforced = headers.get("content-security-policy", "")
    csp_ro = headers.get("content-security-policy-report-only", "")
    if args.require_enforced_csp and not csp_enforced:
        errors.append("Expected enforced Content-Security-Policy header, found none")
    if not csp_enforced and not csp_ro:
        errors.append("Missing both Content-Security-Policy and Content-Security-Policy-Report-Only")
    if csp_ro and "upgrade-insecure-requests" in csp_ro.lower():
        errors.append("Content-Security-Policy-Report-Only must not include upgrade-insecure-requests")

    for path in REQUIRED_ENDPOINTS:
        st, _ = _fetch(f"{base}{path}", method="HEAD")
        if st != 200:
            errors.append(f"Endpoint {base}{path} returned HTTP {st} (expected 200)")

    st404, _ = _fetch(f"{base}/this-route-does-not-exist-check", method="HEAD")
    if st404 != 404:
        errors.append(f"Expected HTTP 404 for unknown route, got HTTP {st404}")

    if errors:
        print(f"[verify_live_headers] FAILED ({len(errors)} issue(s)):")
        for err in errors:
            print("  -", err)
        sys.exit(1)

    mode = "ENFORCED" if csp_enforced else "REPORT-ONLY"
    print(f"[verify_live_headers] PASS — {base} headers, CSP ({mode}), 404, and {len(REQUIRED_ENDPOINTS)} endpoints OK.")


if __name__ == "__main__":
    main()

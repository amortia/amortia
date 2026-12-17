# Cloudflare Edge Security Headers, CSP Rollout & Legacy Redirects

> **Note:** GitHub Pages does not allow custom HTTP response headers directly from the repository. Apply these rules in the **Cloudflare Dashboard** for `amortia.cloud` after staging verification. Do not enforce CSP before reviewing report-only logs for at least 7 days.

---

## 1. Legacy 301 Redirect Rule (Fixes F04 at the Edge)

In **Cloudflare → Rules → Redirect Rules**, add:

- **Rule name:** `Amortia Legacy Batch Settlement Redirect`
- **When incoming requests match:**
  - URI Path equals `/docs/capabilities/batch-settlement/` **OR** `/docs/capabilities/batch-settlement`
- **Then:** Dynamic / Static Redirect `301` → `https://amortia.cloud/docs/capabilities/l2-settlement/`

*(A static HTML meta-refresh + canonical fallback is also generated automatically by `scripts/build_site.py` at `_site/docs/capabilities/batch-settlement/index.html`.)*

---

## 2. Content-Security-Policy Rollout (Fixes F24)

### Phase A — Start in Report-Only Mode (Minimum 7 Days)

Add a **Cloudflare Response Header Transform Rule** for `amortia.cloud`:

```http
Content-Security-Policy-Report-Only: default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://static.cloudflareinsights.com; style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; img-src 'self' data: https:; font-src 'self' https://cdn.jsdelivr.net; connect-src 'self'; media-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'
```

*(Note: Do **not** include `upgrade-insecure-requests` inside `Content-Security-Policy-Report-Only`; browsers ignore it in report-only mode and emit console warnings. Add `upgrade-insecure-requests` only when promoting to the enforced `Content-Security-Policy` header in Phase C.)*

### Phase B — Verify Zero False-Positive Blocks

Test all four sensitive surfaces while monitoring Cloudflare CSP reports (with query/referrer redaction):
1. **Homepage (`/`):** Interactive spend simulator, Quickstart tabs, local video playback, Cal.com outbound navigation.
2. **Research pages (`/research/*.html`):** KaTeX math rendering (`cdn.jsdelivr.net`) and PDF links.
3. **Documentation (`/docs/*`):** MkDocs Material search Web Worker (`'self'`), instant navigation, conditional KaTeX pages.
4. **Cloudflare edge challenges:** Turnstile / Managed Challenge if WAF triggers.

### Phase C — Enforce Strict CSP

Once zero legitimate violations appear, promote the header to enforced `Content-Security-Policy` (adding `upgrade-insecure-requests` here). Because all 12 research pages now use external `js/katex-init.js` with pinned SHA-384 SRI hashes on jsDelivr KaTeX assets, migrate remaining inline `<script>` / `<style>` blocks (in `brand-kit.html` and `wire-walkthrough.html`) to external files so `'unsafe-inline'` can be removed from `script-src`.

### Caching Policy Note for Fingerprinted Assets

`scripts/build_site.py` now also fingerprints `js/katex-init.<sha8>.js`.

---

## 3. Caching Policy for Fingerprinted Assets (Fixes F21)

`scripts/build_site.py` emits content-hashed static files (`design-system.<sha8>.css`, `main.<sha8>.js`, `analytics.<sha8>.js`) alongside unhashed compatibility copies.

Recommended Cloudflare **Cache Rules**:
- **HTML (`*.html`, `/`, `/docs/*/`):** `Cache-Control: public, max-age=600, stale-while-revalidate=60`
- **Fingerprinted CSS/JS & Self-Hosted WOFF2 Fonts (`*.[0-9a-f]{8}.(css|js)`, `/fonts/*.woff2`, `/docs/assets/fonts/*.woff2`):** `Cache-Control: public, max-age=31536000, immutable`

---

## 4. Existing Security Headers to Preserve

Preserve the existing root headers confirmed during the audit:
- `Strict-Transport-Security: max-age=31536000; includeSubDomains`
- `X-Frame-Options: DENY`
- `X-Content-Type-Options: nosniff`
- `Referrer-Policy: strict-origin-when-cross-origin`
- `Permissions-Policy: camera=(), microphone=(), geolocation=()`

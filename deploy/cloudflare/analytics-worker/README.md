# Amortia Privacy-First Analytics Worker (`amortia.cloud/api/events`)

Cookie-free, zero-PII first-party aggregate event receiver designed to pair with `site/js/analytics.js` (`A01`).

## Privacy Guarantees
- **Zero cookies / zero localStorage / zero IP storage**
- Strict server-side allowlist matching `site/js/analytics.js` (unknown event names and keys are dropped)
- Same-origin (`https://amortia.cloud`) enforcement

## Deployment Steps (When Ready to Activate)
1. Deploy the worker from this directory:
   ```bash
   npx wrangler deploy
   ```
2. Complete privacy-policy disclosure update in `site/legal.html`.
3. Flip `enabled: true` and `endpoint: "/api/events"` in `site/js/analytics.js` (and update the `F25` check in `scripts/qa_audit.py`).

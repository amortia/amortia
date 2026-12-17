# Amortia Privacy-First Analytics Worker (`amortia.cloud/api/events`)

Cookie-free, zero-PII first-party aggregate event receiver paired with `site/js/analytics.js` (`A01`).

## Privacy Guarantees
- **Zero cookies / zero `localStorage` / zero `sessionStorage` / zero IP persistence**
- Strict server-side allowlist matching `site/js/analytics.js` (enforced by `scripts/qa_audit.py`; unknown event names and keys are dropped)
- Same-origin (`https://amortia.cloud`) enforcement and automatic DNT/GPC opt-out in the client

## Deployment
```bash
npx wrangler login
npx wrangler deploy
```

## Example Analytics Engine SQL Queries
Run in Cloudflare Dashboard (**Storage & databases → Analytics Engine → SQL API**) or via the Analytics Engine SQL endpoint:

```sql
-- 1. Top pages over the last 7 days
SELECT blob2 AS page, COUNT() AS views
FROM amortia_site_events
WHERE blob1 = 'landing_view' AND timestamp > NOW() - INTERVAL '7' DAY
GROUP BY page
ORDER BY views DESC
LIMIT 20;

-- 2. Conversion funnel & interactive engagement
SELECT blob1 AS event, blob3 AS section, blob4 AS detail, COUNT() AS hits
FROM amortia_site_events
WHERE blob1 != 'web_vital' AND timestamp > NOW() - INTERVAL '7' DAY
GROUP BY event, section, detail
ORDER BY hits DESC;

-- 3. Core Web Vitals (FCP / LCP in ms, CLS in milli-units)
SELECT blob4 AS metric, blob5 AS rating, COUNT() AS samples, ROUND(AVG(double1), 1) AS avg_val
FROM amortia_site_events
WHERE blob1 = 'web_vital' AND timestamp > NOW() - INTERVAL '7' DAY
GROUP BY metric, rating
ORDER BY metric, rating;
```

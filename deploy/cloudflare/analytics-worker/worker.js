/**
 * Cookie-free, zero-PII first-party analytics receiver for https://amortia.cloud/api/events
 * Matches the strict allowlist in site/js/analytics.js (A01, F25).
 *
 * Stores aggregate counts only via Cloudflare Workers Analytics Engine.
 * Never sets cookies, never persists raw IP addresses, and drops unknown fields.
 */

const ALLOWED_EVENTS = new Set([
  "landing_view",
  "cta_clicked",
  "demo_interacted",
  "preset_shared",
  "receipt_inspected",
  "quickstart_tab_selected",
  "quickstart_copied",
  "documentation_opened",
  "pricing_viewed",
  "pilot_requested",
  "calendar_opened",
  "github_clicked",
  "web_vital",
]);

const ALLOWED_PROPS = ["section", "tab", "action", "preset", "tier", "target", "page", "metric", "rating"];

function cleanStr(value, maxLen = 48) {
  if (typeof value !== "string") return "";
  return value.trim().slice(0, maxLen).replace(/[^a-zA-Z0-9._:/ -]/g, "");
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname !== "/api/events") {
      return new Response("Not Found", { status: 404 });
    }
    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204 });
    }
    if (request.method !== "POST") {
      return new Response("Method Not Allowed", { status: 405 });
    }

    const origin = request.headers.get("Origin") || "";
    if (origin && origin !== "https://amortia.cloud") {
      return new Response("Forbidden", { status: 403 });
    }

    let payload;
    try {
      payload = await request.json();
    } catch {
      return new Response("Bad Request", { status: 400 });
    }

    const eventName = cleanStr(payload?.event, 40);
    if (!ALLOWED_EVENTS.has(eventName)) {
      return new Response("Ignored", { status: 204 });
    }

    const rawProps = payload?.props && typeof payload.props === "object" ? payload.props : {};
    const blobs = [
      eventName,
      cleanStr(rawProps.page || "/", 64),
      cleanStr(rawProps.section || "", 40),
      cleanStr(rawProps.tab || rawProps.action || rawProps.preset || rawProps.metric || "", 40),
      cleanStr(rawProps.tier || rawProps.target || rawProps.rating || "", 40),
    ];

    const numericValue =
      typeof rawProps.value === "number" && Number.isFinite(rawProps.value) && rawProps.value >= 0
        ? Math.min(rawProps.value, 60000)
        : 1;

    if (env.AMORTIA_EVENTS && typeof env.AMORTIA_EVENTS.writeDataPoint === "function") {
      env.AMORTIA_EVENTS.writeDataPoint({
        indexes: [eventName],
        blobs,
        doubles: [numericValue],
      });
    }

    return new Response(null, {
      status: 204,
      headers: {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
      },
    });
  },
};

/* ==========================================================================
   Amortia Privacy-Conscious Analytics Architecture (Disabled by Default)
   Zero cookies · Zero third-party trackers · Zero PII / prompts / keys / IPs
   Enable only after privacy review & first-party aggregate endpoint setup.
   ========================================================================== */
(function (global) {
  "use strict";

  const ALLOWED_EVENTS = new Set([
    "landing_view",
    "demo_started",
    "demo_completed",
    "budget_exceeded",
    "receipt_inspected",
    "quickstart_opened",
    "code_copied",
    "documentation_opened",
    "pricing_viewed",
    "github_clicked",
    "pilot_requested",
    "calendar_opened",
  ]);

  const ALLOWED_KEYS = new Set([
    "preset",
    "tab",
    "section",
    "tier",
    "route",
    "device_class",
    "version",
  ]);

  const config = {
    enabled: false, // Must remain false until legal review & endpoint provisioning
    endpoint: null, // e.g., "/api/v1/metrics/event" (first-party aggregate only)
    version: "1.0.0",
  };

  function getDeviceClass() {
    const w = global.innerWidth || 1280;
    if (w < 640) return "mobile";
    if (w < 1024) return "tablet";
    return "desktop";
  }

  function sanitizeProps(raw) {
    const clean = {};
    if (!raw || typeof raw !== "object") return clean;
    for (const [k, v] of Object.entries(raw)) {
      if (!ALLOWED_KEYS.has(k)) continue;
      if (typeof v === "string" && v.length <= 64) {
        clean[k] = v;
      }
    }
    return clean;
  }

  function track(eventName, props) {
    if (!ALLOWED_EVENTS.has(eventName)) return false;
    if (!config.enabled || !config.endpoint) return false;

    const payload = {
      event: eventName,
      route: global.location ? global.location.pathname : "/",
      device_class: getDeviceClass(),
      version: config.version,
      props: sanitizeProps(props),
    };

    try {
      if (global.navigator && typeof global.navigator.sendBeacon === "function") {
        const blob = new Blob([JSON.stringify(payload)], { type: "application/json" });
        global.navigator.sendBeacon(config.endpoint, blob);
        return true;
      }
    } catch (_) {
      /* fail silently */
    }
    return false;
  }

  global.AmortiaAnalytics = Object.freeze({
    isEnabled: () => Boolean(config.enabled && config.endpoint),
    allowedEvents: Array.from(ALLOWED_EVENTS),
    track,
  });
})(window);

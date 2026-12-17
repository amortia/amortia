/* ==========================================================================
   Amortia Privacy-First Analytics Architecture (First-Party Cookie-Free)
   Zero cookies · Zero browser storage · Zero third-party trackers · Zero PII/IPs
   Sends strictly allowlisted aggregate counts to same-origin /api/events.
   Respects browser Do Not Track (DNT) and Global Privacy Control (GPC).
   ========================================================================== */
(function (global) {
  "use strict";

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

  const ALLOWED_KEYS = new Set([
    "page",
    "section",
    "tab",
    "action",
    "preset",
    "tier",
    "target",
    "metric",
    "rating",
    "value",
  ]);

  const config = {
    enabled: true,
    endpoint: "/api/events",
    allowedHost: "amortia.cloud",
    version: "1.1.0",
  };

  function getDeviceClass() {
    const w = global.innerWidth || 1280;
    if (w < 640) return "mobile";
    if (w < 1024) return "tablet";
    return "desktop";
  }

  function isOptedOut() {
    const nav = global.navigator;
    if (!nav) return false;
    return (
      nav.doNotTrack === "1" ||
      global.doNotTrack === "1" ||
      nav.globalPrivacyControl === true
    );
  }

  function isLiveHost() {
    return Boolean(
      global.location &&
        global.location.protocol === "https:" &&
        global.location.hostname === config.allowedHost
    );
  }

  function sanitizeProps(raw) {
    const clean = {
      page: (global.location && global.location.pathname ? global.location.pathname : "/").slice(0, 64),
    };
    if (raw && typeof raw === "object") {
      for (const [k, v] of Object.entries(raw)) {
        if (!ALLOWED_KEYS.has(k)) continue;
        if (k === "value") {
          if (typeof v === "number" && Number.isFinite(v) && v >= 0) {
            clean.value = Math.min(Math.round(v), 60000);
          }
        } else if (typeof v === "string" && v.length <= 64) {
          clean[k] = v;
        }
      }
    }
    if (!clean.tier && !clean.target && !clean.rating) {
      clean.target = getDeviceClass();
    }
    return clean;
  }

  function track(eventName, props) {
    if (!ALLOWED_EVENTS.has(eventName)) return false;
    if (!config.enabled || !config.endpoint || !isLiveHost() || isOptedOut()) return false;

    const body = JSON.stringify({
      event: eventName,
      props: sanitizeProps(props),
    });

    try {
      if (global.navigator && typeof global.navigator.sendBeacon === "function") {
        const blob = new Blob([body], { type: "application/json" });
        global.navigator.sendBeacon(config.endpoint, blob);
        return true;
      }
      if (typeof global.fetch === "function") {
        global.fetch(config.endpoint, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body,
          keepalive: true,
          credentials: "omit",
        }).catch(() => {});
        return true;
      }
    } catch (_) {
      /* fail silently */
    }
    return false;
  }

  /* ------------------------------------------------------------------------
     Lightweight Cookie-Free Core Web Vitals RUM (FCP, LCP, CLS)
     Zero external libraries; flushes once on pagehide/visibilitychange.
     ------------------------------------------------------------------------ */
  function rateMetric(name, value) {
    if (name === "LCP") return value <= 2500 ? "good" : value <= 4000 ? "needs-improvement" : "poor";
    if (name === "FCP") return value <= 1800 ? "good" : value <= 3000 ? "needs-improvement" : "poor";
    if (name === "CLS") return value <= 100 ? "good" : value <= 250 ? "needs-improvement" : "poor";
    return "good";
  }

  function initWebVitals() {
    if (!config.enabled || !isLiveHost() || isOptedOut()) return;
    if (typeof global.PerformanceObserver !== "function") return;

    let lcpValue = null;
    let fcpValue = null;
    let clsScore = 0;
    let flushed = false;

    try {
      const fcpObs = new global.PerformanceObserver((list) => {
        for (const entry of list.getEntries()) {
          if (entry.name === "first-contentful-paint") {
            fcpValue = Math.round(entry.startTime);
          }
        }
      });
      fcpObs.observe({ type: "paint", buffered: true });
    } catch (_) {}

    try {
      const lcpObs = new global.PerformanceObserver((list) => {
        const entries = list.getEntries();
        if (entries.length > 0) {
          lcpValue = Math.round(entries[entries.length - 1].startTime);
        }
      });
      lcpObs.observe({ type: "largest-contentful-paint", buffered: true });
    } catch (_) {}

    try {
      const clsObs = new global.PerformanceObserver((list) => {
        for (const entry of list.getEntries()) {
          if (!entry.hadRecentInput) {
            clsScore += entry.value || 0;
          }
        }
      });
      clsObs.observe({ type: "layout-shift", buffered: true });
    } catch (_) {}

    const flush = () => {
      if (flushed) return;
      flushed = true;
      if (fcpValue !== null) {
        track("web_vital", { metric: "FCP", rating: rateMetric("FCP", fcpValue), value: fcpValue });
      }
      if (lcpValue !== null) {
        track("web_vital", { metric: "LCP", rating: rateMetric("LCP", lcpValue), value: lcpValue });
      }
      const clsMilli = Math.round(clsScore * 1000);
      track("web_vital", { metric: "CLS", rating: rateMetric("CLS", clsMilli), value: clsMilli });
    };

    global.addEventListener("pagehide", flush, { once: true });
    if (global.document) {
      global.document.addEventListener("visibilitychange", () => {
        if (global.document.visibilityState === "hidden") flush();
      });
    }
  }

  initWebVitals();

  global.AmortiaAnalytics = Object.freeze({
    isEnabled: () => Boolean(config.enabled && config.endpoint && isLiveHost() && !isOptedOut()),
    allowedEvents: Array.from(ALLOWED_EVENTS),
    track,
  });
})(window);

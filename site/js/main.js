/* Amortia site interactive behavior (external deferred module — zero inline handlers, strict CSP compatible) */
(function () {
  "use strict";

  const CAL_BOOKING_URL = "https://cal.com/amortia-julius-landes/amortia-demo";

  const SNIPPETS = {
    cli: {
      raw: [
        "pip install amortia",
        "amortia-proxy init \\",
        "  --target http://localhost:8000 \\",
        "  --network base-sepolia \\",
        "  --asset usdc \\",
        "  --storage sqlite",
        "amortia-audit verify audit.jsonl",
      ].join("\n"),
      html:
        '<span class="c-dim"># Install CLI &amp; SDK from PyPI</span>\n' +
        '<span class="c-kw">pip install</span> amortia\n\n' +
        '<span class="c-dim"># Scaffold a sidecar (sqlite | postgres | redis | valkey) + Base USDC</span>\n' +
        'amortia-proxy <span class="c-str">init</span> \\\n' +
        "  --target http://localhost:8000 \\\n" +
        "  --network base-sepolia \\\n" +
        "  --asset usdc \\\n" +
        "  --storage sqlite\n\n" +
        '<span class="c-dim"># Verify signed receipts offline (JSONL, Parquet, s3://, or gs:// WORM)</span>\n' +
        'amortia-audit <span class="c-str">verify</span> audit.jsonl',
    },
    middleware: {
      raw: [
        "from amortia import wrap_asgi_app",
        "",
        "app = wrap_asgi_app(",
        '    mcp_app,',
        '    pricing_mode="latency_pid",       # fixed | tiered | eip1559 | amm | latency_pid | priority_lanes',
        "    target_latency_ms=250.0,",
        '    metering_mode="token_asymmetric", # per_call | per_tool | token_asymmetric | cost_plus | outcome | legacy_output',
        '    tool_multipliers={"deep_audit": 3.0},',
        '    storage_url="sqlite:///./amortia_vouchers.db",',
        ")",
      ].join("\n"),
      html:
        '<span class="c-kw">from</span> amortia <span class="c-kw">import</span> wrap_asgi_app\n\n' +
        '<span class="c-dim"># Wrap any unmodified FastMCP / FastAPI / Starlette app in-process:</span>\n' +
        "app = wrap_asgi_app(\n" +
        "    mcp_app,\n" +
        '    pricing_mode=<span class="c-str">"latency_pid"</span>,       <span class="c-dim"># 6 pricing engines</span>\n' +
        "    target_latency_ms=250.0,\n" +
        '    metering_mode=<span class="c-str">"token_asymmetric"</span>, <span class="c-dim"># 6 metering modes</span>\n' +
        '    tool_multipliers={<span class="c-str">"deep_audit"</span>: 3.0},\n' +
        '    storage_url=<span class="c-str">"sqlite:///./amortia_vouchers.db"</span>,\n' +
        ")",
    },
    bridge: {
      raw: [
        "{",
        '  "mcpServers": {',
        '    "paid-risk-mcp": {',
        '      "command": "uvx",',
        '      "args": [',
        '        "--from", "amortia", "amortia-bridge",',
        '        "--url", "https://mcp.example.com",',
        '        "--budget-wei", "5000000000000000"',
        "      ]",
        "    }",
        "  }",
        "}",
      ].join("\n"),
      html:
        '<span class="c-dim">// Add to claude_desktop_config.json or .cursor/mcp.json</span>\n' +
        "{\n" +
        '  <span class="c-str">"mcpServers"</span>: {\n' +
        '    <span class="c-str">"paid-risk-mcp"</span>: {\n' +
        '      <span class="c-str">"command"</span>: <span class="c-str">"uvx"</span>,\n' +
        '      <span class="c-str">"args"</span>: [\n' +
        '        <span class="c-str">"--from"</span>, <span class="c-str">"amortia"</span>, <span class="c-str">"amortia-bridge"</span>,\n' +
        '        <span class="c-str">"--url"</span>, <span class="c-str">"https://mcp.example.com"</span>,\n' +
        '        <span class="c-str">"--budget-wei"</span>, <span class="c-str">"5000000000000000"</span>\n' +
        "      ]\n" +
        "    }\n" +
        "  }\n" +
        "}",
    },
  };

  /* 1. Accessible Mobile Navigation Drawer */
  const navWrap = document.getElementById("site-nav-wrap");
  const navToggle = document.getElementById("nav-toggle");
  const mobileMenu = document.getElementById("mobile-menu");
  const iconOpen = document.getElementById("nav-icon-open");
  const iconClose = document.getElementById("nav-icon-close");
  const mobileBreakpoint = Number(navWrap?.dataset.mobileBreakpoint || "820");

  if (navWrap && navToggle && mobileMenu) {
    const setMobileMenu = (open) => {
      mobileMenu.hidden = !open;
      navToggle.setAttribute("aria-expanded", open ? "true" : "false");
      if (iconOpen) iconOpen.style.display = open ? "none" : "block";
      if (iconClose) iconClose.style.display = open ? "block" : "none";
    };

    navToggle.addEventListener("click", () => setMobileMenu(mobileMenu.hidden));
    mobileMenu.querySelectorAll("a").forEach((link) => {
      link.addEventListener("click", () => setMobileMenu(false));
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !mobileMenu.hidden) {
        setMobileMenu(false);
        navToggle.focus();
      }
    });
    document.addEventListener("click", (e) => {
      if (!mobileMenu.hidden && !navWrap.contains(e.target)) {
        setMobileMenu(false);
      }
    });
    window.addEventListener("resize", () => {
      if (window.innerWidth > mobileBreakpoint && !mobileMenu.hidden) {
        setMobileMenu(false);
      }
    });
  }

  /* 2. Toast Notifications (role="status" aria-live="polite") */
  let toastTimer = null;
  function showToast(msg) {
    const el = document.getElementById("toast");
    if (!el) return;
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("show"), 1800);
  }

  function flashButtonCopied(btn, originalLabel) {
    if (!btn) return;
    btn.textContent = "Copied ✓";
    btn.classList.add("copied");
    clearTimeout(btn._copyTimer);
    btn._copyTimer = setTimeout(() => {
      btn.textContent = originalLabel;
      btn.classList.remove("copied");
    }, 1800);
  }

  function copyText(text, msg, btn) {
    const prev = btn ? btn.dataset.defaultLabel || btn.textContent : "Copy";
    if (btn && !btn.dataset.defaultLabel) btn.dataset.defaultLabel = prev;
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).catch(() => {});
    }
    showToast(msg || "Copied to clipboard!");
    flashButtonCopied(btn, prev);
  }

  /* 3. Hero Quickstart ARIA Tabs */
  let currentTab = "cli";
  const tabButtons = Array.from(document.querySelectorAll('.tabs [role="tab"]'));
  const codePanel = document.getElementById("code-display");

  function selectTab(key, btn) {
    if (!SNIPPETS[key] || !codePanel) return;
    currentTab = key;
    const activeBtn = btn || document.querySelector('.tabs [data-tab="' + key + '"]');
    tabButtons.forEach((t) => {
      const isSelected = t === activeBtn;
      t.classList.toggle("active", isSelected);
      t.setAttribute("aria-selected", isSelected ? "true" : "false");
      t.setAttribute("tabindex", isSelected ? "0" : "-1");
    });
    codePanel.innerHTML = SNIPPETS[key].html;
    if (activeBtn && activeBtn.id) {
      codePanel.setAttribute("aria-labelledby", activeBtn.id);
    }
  }

  if (tabButtons.length > 0 && codePanel) {
    tabButtons.forEach((btn, idx) => {
      btn.addEventListener("click", () => selectTab(btn.dataset.tab, btn));
      btn.addEventListener("keydown", (e) => {
        let nextIdx = -1;
        if (e.key === "ArrowRight") nextIdx = (idx + 1) % tabButtons.length;
        else if (e.key === "ArrowLeft") nextIdx = (idx - 1 + tabButtons.length) % tabButtons.length;
        else if (e.key === "Home") nextIdx = 0;
        else if (e.key === "End") nextIdx = tabButtons.length - 1;
        if (nextIdx === -1) return;
        e.preventDefault();
        const nextBtn = tabButtons[nextIdx];
        selectTab(nextBtn.dataset.tab, nextBtn);
        nextBtn.focus();
      });
    });
    selectTab("cli");
  }

  /* 4. Copy Buttons (Code Snippets + Contact Email) */
  document.querySelectorAll("[data-copy-code]").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (SNIPPETS[currentTab]) {
        copyText(SNIPPETS[currentTab].raw, "Copied snippet!", btn);
      }
    });
  });

  document.querySelectorAll("[data-copy-text]").forEach((btn) => {
    btn.addEventListener("click", () => {
      copyText(btn.dataset.copyText || "", btn.dataset.copyMsg || "Copied!", btn);
    });
  });

  /* 5. Pricing Track Presets & Demo Booking Form */
  const demoTrackSelect = document.getElementById("demo-track");
  document.querySelectorAll("[data-preset-track]").forEach((link) => {
    link.addEventListener("click", () => {
      if (!demoTrackSelect) return;
      const targetVal = link.dataset.presetTrack;
      for (const opt of demoTrackSelect.options) {
        if (opt.value === targetVal) {
          demoTrackSelect.value = targetVal;
          break;
        }
      }
    });
  });

  const demoForm = document.getElementById("demo-form");
  if (demoForm) {
    demoForm.addEventListener("submit", (e) => {
      e.preventDefault();
      const track = demoTrackSelect ? demoTrackSelect.value : "";
      const nameInput = document.getElementById("demo-name");
      const notesInput = document.getElementById("demo-notes");
      const name = nameInput ? nameInput.value.trim() : "";
      const notes = notesInput ? notesInput.value.trim() : "";
      const combinedNotes = "[Track: " + track + "]" + (notes ? " " + notes : "");
      if (CAL_BOOKING_URL) {
        const params = new URLSearchParams();
        if (name) params.set("name", name);
        if (combinedNotes) params.set("notes", combinedNotes);
        window.open(CAL_BOOKING_URL + "?" + params.toString(), "_blank", "noopener");
        showToast("Opening Cal.com with your details pre-filled...");
        return;
      }
      const subject = encodeURIComponent("[Amortia Demo] " + track + " — " + name);
      const body = encodeURIComponent(
        "Hi Julius,\n\nI'd like to schedule a 15-minute Amortia demo.\n\n" +
          "Name / Org: " + name + "\nTrack: " + track + "\n" +
          (notes ? "Notes / Stack: " + notes + "\n" : "") +
          "\nBest,\n" + name
      );
      window.location.href = "mailto:julius.landes@amortia.cloud?subject=" + subject + "&body=" + body;
      showToast("Opening email draft to julius.landes@amortia.cloud...");
    });
  }

  /* 6. Respect prefers-reduced-motion on autoplaying demo videos */
  const reducedMotionQuery = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)");
  const autoVideos = Array.from(document.querySelectorAll("video[data-autoplay-video]"));
  function syncReducedMotionVideos() {
    const reduce = Boolean(reducedMotionQuery && reducedMotionQuery.matches);
    autoVideos.forEach((vid) => {
      if (reduce) {
        vid.pause();
        vid.removeAttribute("autoplay");
        vid.controls = true;
      } else {
        vid.controls = false;
        const p = vid.play();
        if (p && typeof p.catch === "function") p.catch(() => {});
      }
    });
  }
  if (autoVideos.length > 0) {
    syncReducedMotionVideos();
    if (reducedMotionQuery && typeof reducedMotionQuery.addEventListener === "function") {
      reducedMotionQuery.addEventListener("change", syncReducedMotionVideos);
    }
  }
})();

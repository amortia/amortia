/* ==========================================================================
   Amortia Main Interactive Runtime (External Deferred Module · Strict CSP Safe)
   - Accessible desktop disclosure dropdowns & mobile disclosure nav (F10)
   - Interactive Spend Firewall & Receipt Verifier Simulator (F13, F27)
   - Single-source Quickstart tabs (clipboard reads rendered DOM directly — F21)
   - Keyboard-accessible scrollable regions (F09)
   - Zero-PII booking handoff (F03) & privacy-first event hooks (F25)
   ========================================================================== */
(function () {
  "use strict";

  const track = (name, props) => {
    if (window.AmortiaAnalytics && typeof window.AmortiaAnalytics.track === "function") {
      window.AmortiaAnalytics.track(name, props);
    }
  };

  /* ------------------------------------------------------------------------
     1. Toast Notification (role="status" aria-live="polite")
     ------------------------------------------------------------------------ */
  let toastTimer = null;
  function showToast(msg) {
    const el = document.getElementById("toast");
    if (!el) return;
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("show"), 2200);
  }

  function flashButtonCopied(btn, originalLabel) {
    if (!btn) return;
    btn.textContent = "Copied";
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
    } else {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand("copy"); } catch (_) {}
      document.body.removeChild(ta);
    }
    showToast(msg || "Copied to clipboard.");
    flashButtonCopied(btn, prev);
  }

  /* ------------------------------------------------------------------------
     2. Accessible Desktop Dropdown Disclosures & Mobile Navigation (F10)
     ------------------------------------------------------------------------ */
  const navWrap = document.getElementById("site-nav-wrap");
  const navToggle = document.getElementById("nav-toggle");
  const mobileNav = document.getElementById("mobile-menu");
  const iconOpen = document.getElementById("nav-icon-open");
  const iconClose = document.getElementById("nav-icon-close");
  const mobileBreakpoint = Number((navWrap && navWrap.dataset.mobileBreakpoint) || "860");

  const dropdownTriggers = Array.from(document.querySelectorAll(".nav-trigger[aria-controls]"));

  function closeAllDropdowns(exceptTrigger) {
    dropdownTriggers.forEach((btn) => {
      if (btn === exceptTrigger) return;
      const panelId = btn.getAttribute("aria-controls");
      const panel = panelId ? document.getElementById(panelId) : null;
      btn.setAttribute("aria-expanded", "false");
      if (panel) panel.hidden = true;
    });
  }

  dropdownTriggers.forEach((btn) => {
    const panelId = btn.getAttribute("aria-controls");
    const panel = panelId ? document.getElementById(panelId) : null;
    if (!panel) return;

    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const willOpen = btn.getAttribute("aria-expanded") !== "true";
      closeAllDropdowns(willOpen ? btn : null);
      btn.setAttribute("aria-expanded", willOpen ? "true" : "false");
      panel.hidden = !willOpen;
    });

    btn.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        btn.setAttribute("aria-expanded", "false");
        panel.hidden = true;
        btn.focus();
      } else if (e.key === "ArrowDown" && !panel.hidden) {
        const firstLink = panel.querySelector("a");
        if (firstLink) {
          e.preventDefault();
          firstLink.focus();
        }
      }
    });

    panel.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        btn.setAttribute("aria-expanded", "false");
        panel.hidden = true;
        btn.focus();
      }
    });

    panel.querySelectorAll("a").forEach((link) => {
      link.addEventListener("click", () => closeAllDropdowns(null));
    });
  });

  if (navWrap && navToggle && mobileNav) {
    const setMobileNav = (open) => {
      mobileNav.hidden = !open;
      navToggle.setAttribute("aria-expanded", open ? "true" : "false");
      if (iconOpen) iconOpen.style.display = open ? "none" : "block";
      if (iconClose) iconClose.style.display = open ? "block" : "none";
    };

    navToggle.addEventListener("click", () => {
      closeAllDropdowns(null);
      setMobileNav(mobileNav.hidden);
    });

    mobileNav.querySelectorAll("a").forEach((link) => {
      link.addEventListener("click", () => setMobileNav(false));
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        closeAllDropdowns(null);
        if (!mobileNav.hidden) {
          setMobileNav(false);
          navToggle.focus();
        }
      }
    });

    document.addEventListener("click", (e) => {
      if (!navWrap.contains(e.target)) {
        closeAllDropdowns(null);
        if (!mobileNav.hidden) setMobileNav(false);
      }
    });

    window.addEventListener("resize", () => {
      if (window.innerWidth > mobileBreakpoint && !mobileNav.hidden) {
        setMobileNav(false);
      }
    });
  } else {
    document.addEventListener("click", () => closeAllDropdowns(null));
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") closeAllDropdowns(null);
    });
  }

  /* ------------------------------------------------------------------------
     3. Accessible Tab Groups (Quickstart, Architecture View, Simulator Tabs)
     ------------------------------------------------------------------------ */
  document.querySelectorAll('[data-tab-group]').forEach((group) => {
    const tabs = Array.from(group.querySelectorAll('[role="tab"]'));
    const panels = tabs
      .map((t) => document.getElementById(t.getAttribute("aria-controls")))
      .filter(Boolean);

    function activateTab(targetTab, focusIt) {
      tabs.forEach((tab) => {
        const selected = tab === targetTab;
        tab.setAttribute("aria-selected", selected ? "true" : "false");
        tab.setAttribute("tabindex", selected ? "0" : "-1");
        tab.classList.toggle("active", selected);
        const panel = document.getElementById(tab.getAttribute("aria-controls"));
        if (panel) panel.hidden = !selected;
      });
      if (focusIt) targetTab.focus();
      if (group.dataset.tabGroup === "quickstart") {
        track("quickstart_tab_selected", { tab: targetTab.dataset.tab || "unknown" });
      }
    }

    tabs.forEach((tab, idx) => {
      tab.addEventListener("click", () => activateTab(tab, false));
      tab.addEventListener("keydown", (e) => {
        let nextIdx = -1;
        if (e.key === "ArrowRight") nextIdx = (idx + 1) % tabs.length;
        else if (e.key === "ArrowLeft") nextIdx = (idx - 1 + tabs.length) % tabs.length;
        else if (e.key === "Home") nextIdx = 0;
        else if (e.key === "End") nextIdx = tabs.length - 1;
        if (nextIdx === -1) return;
        e.preventDefault();
        activateTab(tabs[nextIdx], true);
      });
    });

    // Respect optional URL preset for quickstart (?quickstart=claude-code)
    if (group.dataset.tabGroup === "quickstart" && panels.length > 0) {
      const params = new URLSearchParams(window.location.search);
      const qs = params.get("quickstart");
      if (qs) {
        const match = tabs.find((t) => t.dataset.tab === qs);
        if (match) activateTab(match, false);
      }
    }
  });

  /* ------------------------------------------------------------------------
     4. Copy Buttons (Reads directly from rendered code block — zero drift F21)
     ------------------------------------------------------------------------ */
  document.querySelectorAll("[data-copy-target]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const targetId = btn.getAttribute("data-copy-target");
      const targetEl = targetId ? document.getElementById(targetId) : null;
      if (!targetEl) return;
      const text = (targetEl.innerText || targetEl.textContent || "").trim();
      copyText(text, btn.dataset.copyMsg || "Copied command to clipboard.", btn);
      track("quickstart_copied", { tab: btn.dataset.copyTab || targetId });
    });
  });

  document.querySelectorAll("[data-copy-text]").forEach((btn) => {
    btn.addEventListener("click", () => {
      copyText(btn.dataset.copyText || "", btn.dataset.copyMsg || "Copied.", btn);
    });
  });

  /* ------------------------------------------------------------------------
     5. Interactive Spend Firewall Simulator (Section 5 + Hero Sync — F13, F27)
     ------------------------------------------------------------------------ */
  const simRoot = document.getElementById("spend-simulator");
  if (simRoot) {
    const budgetInput = document.getElementById("sim-budget");
    const budgetOut = document.getElementById("sim-budget-val");
    const costInput = document.getElementById("sim-cost");
    const costOut = document.getElementById("sim-cost-val");
    const btnRunOne = document.getElementById("sim-run-one");
    const btnRunStorm = document.getElementById("sim-run-storm");
    const btnKill = document.getElementById("sim-kill-switch");
    const btnReset = document.getElementById("sim-reset");
    const btnShare = document.getElementById("sim-share-url");
    const btnDownloadYaml = document.getElementById("sim-download-yaml");
    const logBody = document.getElementById("sim-log-body");
    const liveStatus = document.getElementById("sim-live-status");
    const receiptPre = document.getElementById("sim-receipt-json");
    const receiptVerifyPre = document.getElementById("sim-receipt-verify");
    const meterFill = document.getElementById("sim-meter-fill");

    const statBudget = document.getElementById("sim-stat-budget");
    const statSpent = document.getElementById("sim-stat-spent");
    const statRemaining = document.getElementById("sim-stat-remaining");
    const statBlocked = document.getElementById("sim-stat-blocked");
    const statSaved = document.getElementById("sim-stat-saved");
    const heroCapBadge = document.getElementById("hero-sim-cap");

    const TOOLS = [
      { name: "claude-sonnet-4 / v1/messages", kind: "LLM turn" },
      { name: "mcp:code_search", kind: "MCP tool" },
      { name: "mcp:run_pytest", kind: "MCP tool" },
      { name: "claude-sonnet-4 / retry_refactor", kind: "LLM retry" },
      { name: "mcp:sql_query_readonly", kind: "MCP tool" },
    ];

    const state = {
      budgetUsd: 20.0,
      costUsd: 0.9,
      spentUsd: 19.4,
      blockedCount: 1,
      savedUsd: 0.9,
      killSwitch: false,
      callCount: 8,
      stormTimer: null,
      hasInteracted: false,
      records: [],
    };

    function fmtUsd(n) {
      return "$" + Math.max(0, n).toFixed(2);
    }

    function pseudoHash(seed) {
      let h1 = 0x811c9dc5;
      let h2 = 0x01000193;
      for (let i = 0; i < seed.length; i++) {
        const ch = seed.charCodeAt(i);
        h1 = Math.imul(h1 ^ ch, 16777619) >>> 0;
        h2 = Math.imul(h2 ^ (ch + i), 2246822519) >>> 0;
      }
      const hex = (h1.toString(16).padStart(8, "0") + h2.toString(16).padStart(8, "0")).repeat(4);
      return "0x" + hex.slice(0, 64);
    }

    function buildRecord(seq, tool, cost, decision, code, prevHash) {
      const ts = new Date(Date.UTC(2026, 11, 17, 10, 0, seq * 3)).toISOString();
      const outputHash = pseudoHash("out:" + seq + ":" + tool + ":" + cost + ":" + decision);
      const recordHash = pseudoHash(prevHash + ":" + outputHash + ":" + decision);
      return {
        seq,
        timestamp: ts,
        agent_id: "claude-code-dev",
        tool,
        estimated_cost_usd: Number(cost.toFixed(2)),
        actual_cost_usd: decision === "ALLOW" ? Number(cost.toFixed(2)) : 0,
        http_status: code,
        decision,
        audit_hash_only: true,
        prompt_stored: false,
        output_hash: outputHash,
        prev_record_hash: prevHash,
        record_hash: recordHash,
        provider_signature_eip191: pseudoHash("sig:" + recordHash) + "1b",
        simulated: true,
      };
    }

    function seedCutoffState() {
      clearInterval(state.stormTimer);
      state.stormTimer = null;
      state.killSwitch = false;
      state.records = [];
      const targetSpent = Math.max(0, Number((state.budgetUsd - Math.min(state.costUsd * 0.67, 0.6)).toFixed(2)));
      const allowedSteps = 7;
      const baseStep = Number((targetSpent / allowedSteps).toFixed(2));
      let prev = "0x" + "0".repeat(64);
      let running = 0;

      for (let i = 1; i <= allowedSteps; i++) {
        const stepCost = i === allowedSteps ? Number((targetSpent - running).toFixed(2)) : baseStep;
        const cleanCost = Math.max(0.05, stepCost);
        running = Number((running + cleanCost).toFixed(2));
        const t = TOOLS[(i - 1) % TOOLS.length].name;
        const rec = buildRecord(i, t, cleanCost, "ALLOW", 200, prev);
        prev = rec.record_hash;
        state.records.push(rec);
      }

      // Attempt N+1 halted right at the cap — surfaces the cutoff moment immediately (F13)
      const blockedRec = buildRecord(
        allowedSteps + 1,
        "claude-sonnet-4 / retry_refactor",
        state.costUsd,
        "BLOCK_DAILY_BUDGET",
        402,
        prev
      );
      state.records.push(blockedRec);

      state.spentUsd = running;
      state.callCount = allowedSteps + 1;
      state.blockedCount = 1;
      state.savedUsd = state.costUsd;
      renderAll("Loaded cutoff preset: " + allowedSteps + " calls allowed (" + fmtUsd(running) + "), attempt #" + (allowedSteps + 1) + " blocked (" + fmtUsd(state.costUsd) + " exceeds " + fmtUsd(state.budgetUsd - running) + " remaining).");
    }

    function resetFresh() {
      clearInterval(state.stormTimer);
      state.stormTimer = null;
      state.spentUsd = 0;
      state.blockedCount = 0;
      state.savedUsd = 0;
      state.killSwitch = false;
      state.callCount = 0;
      state.records = [];
      renderAll("Simulation reset to $0.00 spent. Execute a request or launch a retry storm.");
    }

    function executeSingleCall(customTool) {
      if (!state.hasInteracted) {
        state.hasInteracted = true;
        track("demo_interacted", { action: "started", preset: "interactive" });
      }
      state.callCount += 1;
      const tool = customTool || TOOLS[(state.callCount - 1) % TOOLS.length].name;
      const prevHash = state.records.length > 0
        ? state.records[state.records.length - 1].record_hash
        : "0x" + "0".repeat(64);
      const remaining = Number((state.budgetUsd - state.spentUsd).toFixed(2));

      let decision = "ALLOW";
      let httpCode = 200;
      if (state.killSwitch) {
        decision = "BLOCK_KILL_SWITCH";
        httpCode = 403;
        state.blockedCount += 1;
        state.savedUsd = Number((state.savedUsd + state.costUsd).toFixed(2));
      } else if (state.spentUsd + state.costUsd > state.budgetUsd + 0.0001) {
        decision = "BLOCK_DAILY_BUDGET";
        httpCode = 402;
        state.blockedCount += 1;
        state.savedUsd = Number((state.savedUsd + state.costUsd).toFixed(2));
        track("demo_interacted", { action: "budget_exceeded", preset: "interactive" });
      } else {
        state.spentUsd = Number((state.spentUsd + state.costUsd).toFixed(2));
      }

      const rec = buildRecord(state.callCount, tool, state.costUsd, decision, httpCode, prevHash);
      state.records.push(rec);

      const statusMsg = decision === "ALLOW"
        ? "Request #" + rec.seq + " ALLOWED (" + fmtUsd(state.costUsd) + "). Remaining: " + fmtUsd(state.budgetUsd - state.spentUsd) + "."
        : "Request #" + rec.seq + " BLOCKED (" + httpCode + " " + decision + "). Saved " + fmtUsd(state.costUsd) + " before reaching upstream. Remaining: " + fmtUsd(remaining) + ".";

      renderAll(statusMsg);
      return decision;
    }

    function renderReceipt(rec) {
      if (!receiptPre || !receiptVerifyPre) return;
      if (!rec) {
        receiptPre.textContent = "// Execute a simulated request to inspect a hash-chained SHA-256 receipt.";
        receiptVerifyPre.textContent = "$ amortia-audit verify ./audit.parquet\n[amortia-audit] Waiting for first simulated request...";
        return;
      }
      receiptPre.textContent = JSON.stringify(rec, null, 2);
      const allowedCount = state.records.filter((r) => r.decision === "ALLOW").length;
      receiptVerifyPre.textContent =
        "$ amortia-audit verify ./claude_code_audit.parquet\n" +
        "[amortia-audit] PASS (SIMULATED) | records=" + state.records.length +
        " | allowed=" + allowedCount +
        " | blocked=" + state.blockedCount +
        " | hash_chain=INTACT | prompt_pii=NONE | total_spent=" + fmtUsd(state.spentUsd);
    }

    function renderAll(announceMsg) {
      const remaining = Math.max(0, state.budgetUsd - state.spentUsd);
      const pct = state.budgetUsd > 0 ? Math.min(100, (state.spentUsd / state.budgetUsd) * 100) : 100;

      if (budgetOut) budgetOut.textContent = fmtUsd(state.budgetUsd);
      if (costOut) costOut.textContent = fmtUsd(state.costUsd);
      if (statBudget) statBudget.textContent = fmtUsd(state.budgetUsd);
      if (statSpent) statSpent.textContent = fmtUsd(state.spentUsd);
      if (statRemaining) statRemaining.textContent = fmtUsd(remaining);
      if (statBlocked) statBlocked.textContent = String(state.blockedCount);
      if (statSaved) statSaved.textContent = fmtUsd(state.savedUsd);
      if (heroCapBadge) heroCapBadge.textContent = fmtUsd(state.budgetUsd) + " daily cap";

      if (meterFill) {
        meterFill.style.width = pct.toFixed(1) + "%";
        meterFill.classList.toggle("danger", pct >= 90 || state.killSwitch);
      }

      if (btnKill) {
        btnKill.setAttribute("aria-pressed", state.killSwitch ? "true" : "false");
        btnKill.textContent = state.killSwitch ? "Kill-Switch: ACTIVE (Resume)" : "Trigger Kill-Switch";
        btnKill.classList.toggle("active-kill", state.killSwitch);
      }

      if (logBody) {
        logBody.innerHTML = "";
        if (state.records.length === 0) {
          const tr = document.createElement("tr");
          const td = document.createElement("td");
          td.colSpan = 5;
          td.textContent = "No simulated requests yet. Click 'Send Agent Request' or 'Simulate Retry Storm'.";
          tr.appendChild(td);
          logBody.appendChild(tr);
        } else {
          const recent = state.records.slice(-8).reverse();
          recent.forEach((rec) => {
            const tr = document.createElement("tr");

            const tdCall = document.createElement("td");
            tdCall.dataset.label = "Call";
            tdCall.textContent = "#" + rec.seq;

            const tdTool = document.createElement("td");
            tdTool.dataset.label = "Endpoint / Tool";
            const codeEl = document.createElement("code");
            codeEl.textContent = rec.tool;
            tdTool.appendChild(codeEl);

            const tdCost = document.createElement("td");
            tdCost.dataset.label = "Est. Cost";
            tdCost.textContent = fmtUsd(rec.estimated_cost_usd);

            const tdDecision = document.createElement("td");
            tdDecision.dataset.label = "Decision";
            const tagEl = document.createElement("span");
            tagEl.className = "tag " + (rec.decision === "ALLOW" ? "tag-emerald" : "tag-rose");
            tagEl.textContent = rec.http_status + " " + rec.decision;
            tdDecision.appendChild(tagEl);

            const tdReceipt = document.createElement("td");
            tdReceipt.dataset.label = "Receipt";
            const inspectBtn = document.createElement("button");
            inspectBtn.type = "button";
            inspectBtn.className = "copy-btn sim-inspect-btn";
            inspectBtn.dataset.seq = String(rec.seq);
            inspectBtn.textContent = "Inspect";
            inspectBtn.addEventListener("click", () => {
              renderReceipt(rec);
              showToast("Inspecting signed receipt for request #" + rec.seq + ".");
              track("receipt_inspected", { preset: "interactive" });
            });
            tdReceipt.appendChild(inspectBtn);

            tr.append(tdCall, tdTool, tdCost, tdDecision, tdReceipt);
            logBody.appendChild(tr);
          });
        }
      }

      renderReceipt(state.records[state.records.length - 1] || null);
      if (liveStatus && announceMsg) {
        liveStatus.textContent = announceMsg;
      }
    }

    if (budgetInput) {
      budgetInput.addEventListener("input", () => {
        state.budgetUsd = Number(budgetInput.value);
        renderAll("Budget limit updated to " + fmtUsd(state.budgetUsd) + ".");
      });
    }
    if (costInput) {
      costInput.addEventListener("input", () => {
        state.costUsd = Number(costInput.value);
        renderAll("Simulated request cost updated to " + fmtUsd(state.costUsd) + ".");
      });
    }
    if (btnRunOne) {
      btnRunOne.addEventListener("click", () => executeSingleCall());
    }
    if (btnRunStorm) {
      btnRunStorm.addEventListener("click", () => {
        clearInterval(state.stormTimer);
        const reduceMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
        let burst = 0;
        const maxBurst = 10;
        const step = () => {
          burst += 1;
          executeSingleCall("claude-sonnet-4 / retry_loop_attempt_" + burst);
          if (burst >= maxBurst) {
            clearInterval(state.stormTimer);
            state.stormTimer = null;
            track("demo_interacted", { action: "storm_completed", preset: "retry-storm" });
          }
        };
        if (reduceMotion) {
          while (burst < maxBurst) step();
        } else {
          step();
          state.stormTimer = setInterval(step, 220);
        }
      });
    }
    if (btnKill) {
      btnKill.addEventListener("click", () => {
        state.killSwitch = !state.killSwitch;
        track("demo_interacted", { action: state.killSwitch ? "kill_switch_on" : "kill_switch_off" });
        renderAll(
          state.killSwitch
            ? "Emergency Kill-Switch ACTIVATED. All subsequent agent calls will be blocked with HTTP 403 BLOCK_KILL_SWITCH."
            : "Emergency Kill-Switch deactivated. Agent requests resume under budget limits."
        );
      });
    }
    if (btnReset) {
      btnReset.addEventListener("click", resetFresh);
    }
    if (btnShare) {
      btnShare.addEventListener("click", () => {
        const url = new URL(window.location.href);
        url.search = "";
        url.searchParams.set("cap", state.budgetUsd.toFixed(2));
        url.searchParams.set("cost", state.costUsd.toFixed(2));
        url.searchParams.set("preset", "cutoff");
        url.hash = "interactive-demo";
        copyText(url.toString(), "Copied shareable preset URL (no personal data).", btnShare);
        track("preset_shared", { preset: "cutoff" });
      });
    }
    if (btnDownloadYaml) {
      btnDownloadYaml.addEventListener("click", () => {
        const hourly = Math.max(1, Number((state.budgetUsd * 0.25).toFixed(2)));
        const yaml = [
          "apiVersion: amortia/v1",
          "mode: enforce # Start with 'shadow' for 48h dry-run, then switch to 'enforce'",
          "default_action: deny",
          "require_api_key: true",
          "audit_hash_only: true # Stores SHA-256 hashes only — zero prompt or source-code PII",
          "",
          "agents:",
          "  claude-code-dev:",
          "    max_spend_usd_per_hour: " + hourly,
          "    max_spend_usd_per_day: " + state.budgetUsd.toFixed(2),
          "    max_calls_per_minute: 30",
          "    kill_switch: " + (state.killSwitch ? "true" : "false"),
          '    allowed_models: ["claude-sonnet-4*", "claude-haiku-4*"]',
          "",
        ].join("\n");
        const blob = new Blob([yaml], { type: "text/yaml;charset=utf-8" });
        const href = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = href;
        a.download = "amortia.yaml";
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(href);
        showToast("Downloaded amortia.yaml with $" + state.budgetUsd.toFixed(2) + "/day cap.");
        track("demo_interacted", { action: "yaml_downloaded" });
      });
    }

    // Apply URL preset IDs only (cap & cost bounded numeric clamps — F27)
    const params = new URLSearchParams(window.location.search);
    const paramCap = Number(params.get("cap"));
    const paramCost = Number(params.get("cost"));
    if (Number.isFinite(paramCap) && paramCap >= 2 && paramCap <= 100) {
      state.budgetUsd = paramCap;
      if (budgetInput) budgetInput.value = String(paramCap);
    }
    if (Number.isFinite(paramCost) && paramCost >= 0.1 && paramCost <= 5) {
      state.costUsd = paramCost;
      if (costInput) costInput.value = String(paramCost);
    }

    seedCutoffState();
  }

  /* ------------------------------------------------------------------------
     6. Keyboard-Accessible Scrollable Regions (F09)
     ------------------------------------------------------------------------ */
  function enhanceScrollRegions() {
    document.querySelectorAll(".scroll-region, pre.code-body, .katex-display, .table-wrap").forEach((el, idx) => {
      if (el.scrollWidth > el.clientWidth + 2) {
        if (!el.hasAttribute("tabindex")) el.setAttribute("tabindex", "0");
        if (!el.hasAttribute("role")) el.setAttribute("role", "region");
        if (!el.hasAttribute("aria-label")) {
          el.setAttribute("aria-label", el.tagName === "PRE" ? "Scrollable code block " + (idx + 1) : "Scrollable content " + (idx + 1));
        }
      }
    });
  }
  window.addEventListener("load", enhanceScrollRegions);
  window.addEventListener("resize", enhanceScrollRegions);

  /* ------------------------------------------------------------------------
     7. Async Pilot Scope Brief Builder (Zero Third-Party Form Trackers — A02)
     ------------------------------------------------------------------------ */
  const pilotDeploy = document.getElementById("pilot-deploy");
  const pilotStack = document.getElementById("pilot-stack");
  const pilotGoal = document.getElementById("pilot-goal");
  const pilotMailto = document.getElementById("pilot-mailto-btn");
  const pilotCopy = document.getElementById("pilot-copy-btn");

  if (pilotDeploy && pilotStack && pilotGoal && pilotMailto) {
    function buildPilotBrief() {
      return [
        "Hi Julius,",
        "",
        "We would like to scope an Amortia pilot:",
        "- Target Deployment: " + pilotDeploy.value,
        "- Primary Agent Stack: " + pilotStack.value,
        "- Primary Governance Goal: " + pilotGoal.value,
        "- Estimated monthly agent / LLM volume: [optional]",
        "- Target timeline: [optional]",
        "",
        "Best regards,",
      ].join("\n");
    }

    function syncPilotLinks() {
      const subject = "Amortia Pilot Scope — " + pilotDeploy.value;
      const body = buildPilotBrief();
      pilotMailto.href =
        "mailto:julius.landes@amortia.cloud?subject=" +
        encodeURIComponent(subject) +
        "&body=" +
        encodeURIComponent(body);
    }

    [pilotDeploy, pilotStack, pilotGoal].forEach((sel) => sel.addEventListener("change", syncPilotLinks));
    syncPilotLinks();

    if (pilotCopy) {
      pilotCopy.addEventListener("click", () => {
        copyText(buildPilotBrief(), "Copied structured pilot brief to clipboard.", pilotCopy);
        track("pilot_requested", { section: "async-copy" });
      });
    }
  }

  /* ------------------------------------------------------------------------
     8. Privacy-Conscious Intent Hooks (Zero PII — F03, F25)
     ------------------------------------------------------------------------ */
  document.querySelectorAll("[data-track-event]").forEach((el) => {
    el.addEventListener("click", () => {
      track(el.dataset.trackEvent, { section: el.dataset.trackSection || "page" });
    });
  });

  track("landing_view", { section: "init" });
})();

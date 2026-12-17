/* External interactive swatch palette for brand/brand-kit.html (removes inline <script> & innerHTML — A03). */
(function () {
  "use strict";

  const COLORS = [
    { name: "Base Electric", hex: "#0052FF", role: "Primary brand, CTAs, Base L2 anchor" },
    { name: "Ledger Cyan", hex: "#06B6D4", role: "Gradient partner, streaming & metering" },
    { name: "Signal Sky", hex: "#38BDF8", role: "Dark-mode wordmark accent & metrics" },
    { name: "Verified Emerald", hex: "#10B981", role: "Verification diamond, amortia-audit PASS" },
    { name: "Obsidian Navy", hex: "#0B1120", role: "Primary dark canvas & light wordmark" },
    { name: "Slate Surface", hex: "#0F172A", role: "Cards, panels & code blocks" },
    { name: "Cloud White", hex: "#F8FAFC", role: "Light avatar & documentation canvas" },
    { name: "Amber Guard", hex: "#F59E0B", role: "Spend cap warning (>85%)" },
    { name: "Crimson Block", hex: "#EF4444", role: "Circuit breaker & kill-switch active" }
  ];

  const grid = document.getElementById("swatches");
  const toast = document.getElementById("toast");
  if (!grid || !toast) return;

  let timer;
  COLORS.forEach((c) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "swatch";
    btn.setAttribute("aria-label", "Copy " + c.name + " color " + c.hex);

    const bar = document.createElement("div");
    bar.className = "swatch-bar";
    bar.style.background = c.hex;
    if (c.hex === "#F8FAFC") {
      bar.style.borderBottom = "1px solid #1E293B";
    }

    const body = document.createElement("div");
    body.className = "swatch-body";

    const nameEl = document.createElement("div");
    nameEl.className = "swatch-name";
    nameEl.textContent = c.name;

    const hexEl = document.createElement("div");
    hexEl.className = "swatch-hex";
    hexEl.textContent = c.hex;

    const roleEl = document.createElement("div");
    roleEl.className = "swatch-role";
    roleEl.textContent = c.role;

    body.append(nameEl, hexEl, roleEl);
    btn.append(bar, body);

    btn.addEventListener("click", () => {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(c.hex).catch(() => {});
      }
      toast.textContent = "Copied " + c.hex + " (" + c.name + ")";
      toast.classList.add("show");
      clearTimeout(timer);
      timer = setTimeout(() => toast.classList.remove("show"), 1600);
    });

    grid.appendChild(btn);
  });
})();

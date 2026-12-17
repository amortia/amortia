/* Amortia Docs runtime: conditional KaTeX rendering + keyboard-accessible scroll regions (F09, F20) */
function renderAmortiaMath(root) {
  if (typeof renderMathInElement !== "function") return;
  renderMathInElement(root || document.body, {
    delimiters: [
      { left: "$$", right: "$$", display: true },
      { left: "$", right: "$", display: false },
      { left: "\\(", right: "\\)", display: false },
      { left: "\\[", right: "\\]", display: true },
    ],
    throwOnError: false,
  });
}

function makeScrollRegionsAccessible(root) {
  const scope = root || document;
  const targets = scope.querySelectorAll(
    ".md-typeset__scrollwrap, .md-typeset pre > code, .md-typeset .arithmatex, .md-typeset .katex-display"
  );
  targets.forEach((el, idx) => {
    if (el.scrollWidth > el.clientWidth + 2) {
      if (!el.hasAttribute("tabindex")) el.setAttribute("tabindex", "0");
      if (!el.hasAttribute("role")) el.setAttribute("role", "region");
      if (!el.hasAttribute("aria-label")) {
        const label = el.tagName === "CODE"
          ? "Scrollable code block " + (idx + 1)
          : el.classList.contains("arithmatex") || el.classList.contains("katex-display")
            ? "Scrollable mathematical equation " + (idx + 1)
            : "Scrollable data table " + (idx + 1);
        el.setAttribute("aria-label", label);
      }
    }
  });
}

function initDocsEnhancements(root) {
  renderAmortiaMath(root);
  makeScrollRegionsAccessible(root);
}

if (typeof document$ !== "undefined") {
  document$.subscribe(({ body }) => {
    initDocsEnhancements(body);
  });
} else {
  document.addEventListener("DOMContentLoaded", () => initDocsEnhancements(document.body));
}

window.addEventListener("resize", () => makeScrollRegionsAccessible(document));

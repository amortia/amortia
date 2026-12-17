/* External KaTeX auto-render initializer for Amortia Technical Notes.
 * Replaces inline onload="..." handlers to support strict CSP without 'unsafe-inline' (A03, A04).
 */
(function () {
  "use strict";

  function initMath() {
    if (typeof window.renderMathInElement !== "function") {
      return;
    }
    window.renderMathInElement(document.body, {
      delimiters: [
        { left: "$$", right: "$$", display: true },
        { left: "\\[", right: "\\]", display: true },
        { left: "\\(", right: "\\)", display: false }
      ],
      throwOnError: false
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initMath);
  } else {
    initMath();
  }
})();

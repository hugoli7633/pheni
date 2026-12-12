// フェニ酱: small progressive enhancements. No tracking, no storage, no network
// besides htmx form posts to this origin.
(function () {
  "use strict";

  function focusMain(root) {
    var main = document.getElementById("main");
    if (!main) return;
    var target = main.querySelector("[data-autofocus]") || main.querySelector("h1") || main;
    if (target.tagName === "H1" && !target.hasAttribute("tabindex")) target.setAttribute("tabindex", "-1");
    target.focus();
  }

  function wireCopy(root) {
    (root || document).querySelectorAll("button[data-copy-target]").forEach(function (btn) {
      if (!navigator.clipboard) return;
      btn.hidden = false;
      btn.addEventListener("click", function () {
        var el = document.getElementById(btn.getAttribute("data-copy-target"));
        if (!el) return;
        navigator.clipboard.writeText(el.textContent.trim()).then(function () {
          btn.textContent = btn.getAttribute("data-copied-text") || btn.textContent;
        });
      });
    });
  }

  document.addEventListener("DOMContentLoaded", function () { wireCopy(document); });
  document.addEventListener("htmx:afterSettle", function (evt) {
    wireCopy(document.getElementById("main"));
    focusMain();
  });
})();

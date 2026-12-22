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

  // Without JS the page behind the notice is rendered inert (data-guide-inert).
  function releaseInert() {
    var els = document.querySelectorAll("[data-guide-inert]");
    for (var i = 0; i < els.length; i++) {
      els[i].removeAttribute("inert");
      els[i].removeAttribute("data-guide-inert");
    }
  }

  // The usage / data notice (_guide.html) is a server-rendered <dialog open>
  // whose close button is a plain GET /. With JavaScript it becomes a modal
  // (focus stays inside, Esc closes) and closes in place.
  function wireGuide(root) {
    var dialog = (root || document).querySelector("dialog[data-guide]");
    if (!dialog || dialog.hasAttribute("data-wired")) return;
    dialog.setAttribute("data-wired", "");
    if (typeof dialog.showModal === "function") {
      dialog.close();
      dialog.showModal();
      // The modal now blocks the page itself; drop the no-JS inert fallback.
      releaseInert();
    }
    var heading = dialog.querySelector("[data-autofocus]");
    if (heading) heading.focus();
    var close = dialog.querySelector("[data-guide-close]");
    if (close && typeof dialog.close === "function") {
      close.addEventListener("click", function (evt) {
        evt.preventDefault();
        dialog.close();
      });
    }
    dialog.addEventListener("close", function () {
      // close() above queues a "close" event before showModal() reopens it.
      if (dialog.open) return;
      dialog.remove();
      releaseInert();
      var h1 = document.querySelector("#main h1");
      if (h1) {
        if (!h1.hasAttribute("tabindex")) h1.setAttribute("tabindex", "-1");
        h1.focus();
      }
    });
  }

  // The post did not reach the app (offline, app restarting): the page and the
  // member's text stay as they are, with a message below the form.
  function clearFailure() {
    var old = document.getElementById("send-failed");
    if (old) old.remove();
  }
  function showFailure(evt) {
    var main = document.getElementById("main");
    if (!main) return;
    clearFailure();
    var p = document.createElement("p");
    p.id = "send-failed";
    p.className = "error";
    p.setAttribute("role", "alert");
    p.textContent = main.getAttribute("data-send-failed") || "";
    var elt = evt.detail && evt.detail.elt;
    (elt && main.contains(elt) ? elt : main).appendChild(p);
    p.scrollIntoView({ block: "nearest" });
  }
  document.addEventListener("htmx:beforeRequest", clearFailure);
  document.addEventListener("htmx:sendError", showFailure);
  document.addEventListener("htmx:timeout", showFailure);
  document.addEventListener("htmx:beforeSwap", function (evt) {
    var xhr = evt.detail.xhr;
    // The app marks its own pages (busy and maintenance are 503 as well).
    if (xhr.status >= 500 && !xhr.getResponseHeader("X-Pheni-Page")) {
      evt.detail.shouldSwap = false;
      showFailure(evt);
    }
  });

  document.addEventListener("DOMContentLoaded", function () {
    wireCopy(document);
    wireGuide(document);
  });
  document.addEventListener("htmx:afterSettle", function (evt) {
    var main = document.getElementById("main");
    wireCopy(main);
    focusMain();
    wireGuide(main);
  });
})();

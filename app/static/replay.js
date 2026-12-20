// Blind Replay and live round input helpers: keep the slider, the number box, the quick picks and the "Your pick"
// readout in sync, and report a failed lock next to the button.
// Event delegation on document, so it keeps working after htmx swaps in the next question.
// Without this script the number box still works on its own (the slider has no name and is never submitted).
(function () {
  "use strict";

  var NO_PICK = "\u2014";  // em dash: nothing picked yet

  // The pick shown beside the slider: what the number box holds, so it is what Lock it in will send.
  function setReadout(form, text) {
    var readout = form.querySelector("[data-chance-readout]");
    var slider = form.querySelector("[data-chance-slider]");
    if (readout) { readout.textContent = text; }
    if (slider) {
      if (text === NO_PICK) { slider.removeAttribute("aria-valuetext"); }
      else { slider.setAttribute("aria-valuetext", text.replace("%", " percent")); }
    }
  }

  function setChance(form, value, source) {
    var v = Math.round(Number(value));
    if (!form || !isFinite(v)) return;
    v = Math.max(0, Math.min(100, v));
    var slider = form.querySelector("[data-chance-slider]");
    var box = form.querySelector("[data-chance-input]");
    if (slider && source !== slider) { slider.value = v; }
    if (slider) { slider.classList.remove("untouched"); }
    if (box && source !== box) { box.value = v; }
    setReadout(form, v + "%");
    form.querySelectorAll("[data-chance-pick]").forEach(function (b) {
      b.setAttribute("aria-pressed", String(Number(b.getAttribute("data-chance-pick")) === v));
    });
  }

  document.addEventListener("input", function (e) {
    var t = e.target;
    if (!(t instanceof HTMLInputElement)) return;
    if (t.hasAttribute("data-chance-slider")) {
      setChance(t.form, t.value, t);
    } else if (t.hasAttribute("data-chance-input")) {
      if (t.value !== "") { setChance(t.form, t.value, t); }
      else if (t.form) { setReadout(t.form, NO_PICK); }  // box cleared: no pick to send
    }
  });

  document.addEventListener("click", function (e) {
    var b = e.target instanceof Element ? e.target.closest("[data-chance-pick]") : null;
    if (!b) return;
    setChance(b.form, b.getAttribute("data-chance-pick"), b);
    var box = b.form && b.form.querySelector("[data-chance-input]");
    if (box) { box.setCustomValidity(""); }
  });

  // ---- Lock button (Platform v3): an inline error when the htmx request fails, and a way out of an embed ----
  // "Locking…" itself is CSS only (htmx adds .htmx-request to the form while the request is in flight).
  function lockFormOf(e) {
    var elt = e.detail && e.detail.elt;
    return elt instanceof Element ? elt.closest("[data-lock-form]") : null;
  }

  function reveal(root, selector, on) {
    root.querySelectorAll(selector).forEach(function (el) { el.hidden = !on; });
  }

  ["htmx:responseError", "htmx:sendError", "htmx:timeout"].forEach(function (name) {
    document.addEventListener(name, function (e) {
      var form = lockFormOf(e);
      if (!form) return;
      reveal(form, "[data-lock-error]", true);
      reveal(form, "[data-lock-fallback]", true);
    });
  });

  document.addEventListener("htmx:beforeRequest", function (e) {
    var form = lockFormOf(e);
    if (form) { reveal(form, "[data-lock-error]", false); }  // a retry starts clean
  });

  // Inside someone else's page (an embedded preview), cookies and requests can be blocked: offer the full site.
  function embedded() {
    try { return window.self !== window.top; } catch (err) { return true; }
  }

  function offerFullSite() {
    if (embedded()) { reveal(document, "[data-lock-fallback]", true); }
  }

  offerFullSite();  // this script is deferred, so the page is parsed by now
  document.addEventListener("htmx:afterSwap", offerFullSite);
})();

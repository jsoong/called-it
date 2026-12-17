// Blind Replay input helpers: keep the slider, the number box and the quick picks in sync.
// Event delegation on document, so it keeps working after htmx swaps in the next question.
// Without this script the number box still works on its own (the slider has no name and is never submitted).
(function () {
  "use strict";

  function setChance(form, value, source) {
    var v = Math.round(Number(value));
    if (!form || !isFinite(v)) return;
    v = Math.max(0, Math.min(100, v));
    var slider = form.querySelector("[data-chance-slider]");
    var box = form.querySelector("[data-chance-input]");
    if (slider && source !== slider) { slider.value = v; }
    if (slider) { slider.classList.remove("untouched"); }
    if (box && source !== box) { box.value = v; }
    form.querySelectorAll("[data-chance-pick]").forEach(function (b) {
      b.setAttribute("aria-pressed", String(Number(b.getAttribute("data-chance-pick")) === v));
    });
  }

  document.addEventListener("input", function (e) {
    var t = e.target;
    if (!(t instanceof HTMLInputElement)) return;
    if (t.hasAttribute("data-chance-slider")) {
      setChance(t.form, t.value, t);
    } else if (t.hasAttribute("data-chance-input") && t.value !== "") {
      setChance(t.form, t.value, t);
    }
  });

  document.addEventListener("click", function (e) {
    var b = e.target instanceof Element ? e.target.closest("[data-chance-pick]") : null;
    if (!b) return;
    setChance(b.form, b.getAttribute("data-chance-pick"), b);
    var box = b.form && b.form.querySelector("[data-chance-input]");
    if (box) { box.setCustomValidity(""); }
  });
})();

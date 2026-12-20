// °F | °C switch (Platform v2, peer note PN-2). Display only: the server sends every temperature in °F, and every
// question is set, stored and settled in °F. In °C mode this script rewrites the temperatures inside [data-temps]
// containers on screen, also after htmx swaps in the next card. In °F mode it leaves the page exactly as served.
// Without this script the switch stays hidden (partials/unit_toggle.html).
(function () {
  "use strict";

  var KEY = "ci-temp-unit";
  var TEMP = /(-?\d+(?:\.\d+)?)°F/g;  // a temperature as the server writes it: "65°F", "44.6°F", "35.96°F", "-3°F"
  var SKIP = { SCRIPT: true, STYLE: true, TEXTAREA: true, OPTION: true };
  var MINUS = "\u2212";
  var unit = "F";

  function load() {
    try { return window.localStorage.getItem(KEY) === "C" ? "C" : "F"; } catch (err) { return "F"; }
  }

  function save(value) {
    try { window.localStorage.setItem(KEY, value); } catch (err) { /* storage blocked: the choice lasts this page */ }
  }

  function toCelsius(f) { return (f - 32) * 5 / 9; }

  // `c` to `digits` decimals with trailing zeros dropped ("10.0" → "10"), never "-0", typographic minus.
  function format(c, digits) {
    var text = c.toFixed(digits);
    if (text.indexOf(".") !== -1) { text = text.replace(/0+$/, "").replace(/\.$/, ""); }
    if (Number(text) === 0) { return "0"; }
    return text.charAt(0) === "-" ? MINUS + text.slice(1) : text;
  }

  // The fewest decimals (1, 2 or 3) at which no two different °F values on the card read the same in °C, so rounding
  // can never make a reading below the threshold look equal to it (35.96°F vs 36°F are both 2.2 °C at one decimal).
  function decimalsFor(spans) {
    for (var digits = 1; digits < 3; digits++) {
      var seen = {}, clash = false;
      for (var i = 0; i < spans.length && !clash; i++) {
        var f = Number(spans[i].getAttribute("data-temp-f"));
        var key = format(toCelsius(f), digits);
        if (Object.prototype.hasOwnProperty.call(seen, key) && seen[key] !== f) { clash = true; }
        seen[key] = f;
      }
      if (!clash) { return digits; }
    }
    return 3;
  }

  // Put each "NN°F" inside `box` in a span that keeps its °F value (text already wrapped is left alone).
  function wrap(box) {
    var walker = document.createTreeWalker(box, NodeFilter.SHOW_TEXT, null);
    var found = [];
    while (walker.nextNode()) {
      var node = walker.currentNode, parent = node.parentNode;
      if (!parent || SKIP[parent.nodeName] || (parent.classList && parent.classList.contains("temp"))) { continue; }
      TEMP.lastIndex = 0;
      if (TEMP.test(node.nodeValue)) { found.push(node); }
    }
    found.forEach(function (node) {
      var text = node.nodeValue, parts = document.createDocumentFragment(), last = 0, match;
      TEMP.lastIndex = 0;
      while ((match = TEMP.exec(text)) !== null) {
        if (match.index > last) { parts.appendChild(document.createTextNode(text.slice(last, match.index))); }
        var span = document.createElement("span");
        span.className = "temp";
        span.setAttribute("data-temp-f", match[1]);
        span.textContent = match[0];
        parts.appendChild(span);
        last = match.index + match[0].length;
      }
      if (last < text.length) { parts.appendChild(document.createTextNode(text.slice(last))); }
      node.parentNode.replaceChild(parts, node);
    });
  }

  function show(box) {
    if (unit === "C") { wrap(box); }
    var spans = box.querySelectorAll(".temp[data-temp-f]");
    var digits = unit === "C" ? decimalsFor(spans) : 0;
    Array.prototype.forEach.call(spans, function (span) {
      var f = span.getAttribute("data-temp-f");
      if (unit === "C") {
        span.textContent = format(toCelsius(Number(f)), digits) + "°C";
        span.title = f + "°F";  // the value the game scores
      } else {
        span.textContent = f + "°F";  // exactly what the server sent
        span.removeAttribute("title");
      }
    });
  }

  function render() {
    Array.prototype.forEach.call(document.querySelectorAll("[data-temps]"), show);
    Array.prototype.forEach.call(document.querySelectorAll("[data-unit-toggle]"), function (group) {
      group.hidden = false;
      Array.prototype.forEach.call(group.querySelectorAll("[data-unit]"), function (button) {
        button.setAttribute("aria-pressed", String(button.getAttribute("data-unit") === unit));
      });
    });
    Array.prototype.forEach.call(document.querySelectorAll("[data-unit-note]"), function (note) {
      note.hidden = unit !== "C";
    });
  }

  document.addEventListener("click", function (e) {
    var button = e.target instanceof Element ? e.target.closest("[data-unit]") : null;
    if (!button) return;
    unit = button.getAttribute("data-unit") === "C" ? "C" : "F";
    save(unit);
    render();
  });

  // htmx swaps the next card into #replay or #live in °F; convert it when °C is on.
  document.addEventListener("htmx:afterSwap", function () { if (unit === "C") { render(); } });

  function start() { unit = load(); render(); }
  if (document.readyState === "loading") { document.addEventListener("DOMContentLoaded", start); } else { start(); }
})();

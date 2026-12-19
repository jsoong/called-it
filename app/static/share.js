// 1-tap copy/share for the share block (WEB-8). Event delegation on document, so it keeps working after htmx
// swaps in the end of a round. Without this script the text box is still there to select and copy by hand.
(function () {
  "use strict";

  var COPIED = "Copied. Paste it anywhere.";
  var MANUAL = "Select the text above and copy it.";

  function blockOf(el) { return el.closest("[data-share]"); }

  function textOf(block) {
    var box = block.querySelector("[data-share-text]");
    return box ? box.value : "";
  }

  function say(block, text) {
    var status = block.querySelector("[data-share-status]");
    if (status) { status.textContent = text; }
  }

  function copyBySelection(block) {
    var box = block.querySelector("[data-share-text]");
    if (!box) return false;
    box.focus();
    box.select();
    box.setSelectionRange(0, box.value.length);  // iOS needs an explicit range
    try { return document.execCommand("copy"); } catch (err) { return false; }
  }

  function copy(block) {
    var text = textOf(block);
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(
        function () { say(block, COPIED); },
        function () { say(block, copyBySelection(block) ? COPIED : MANUAL); }
      );
    } else {
      say(block, copyBySelection(block) ? COPIED : MANUAL);
    }
  }

  function showShareButtons(root) {
    if (!navigator.share || !root || !root.querySelectorAll) return;
    root.querySelectorAll("[data-share-native]").forEach(function (button) { button.hidden = false; });
  }

  document.addEventListener("click", function (e) {
    var el = e.target instanceof Element ? e.target : null;
    if (!el) return;
    var copyButton = el.closest("[data-share-copy]");
    if (copyButton) { copy(blockOf(copyButton)); return; }
    var shareButton = el.closest("[data-share-native]");
    if (shareButton && navigator.share) {
      var block = blockOf(shareButton);
      navigator.share({ text: textOf(block) }).then(function () { say(block, "Shared."); }, function () {});
    }
  });

  document.addEventListener("DOMContentLoaded", function () { showShareButtons(document); });
  document.addEventListener("htmx:afterSettle", function (e) { showShareButtons(e.target); });
})();

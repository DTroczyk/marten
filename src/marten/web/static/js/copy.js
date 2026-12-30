// "Copy" button of the output preview: copies the text of the element named by
// data-copy-target and says whether it worked in the status element next to the button.
// The Clipboard API exists only in secure contexts (HTTPS or localhost); on plain HTTP, such
// as a panel on a home network, the text is selected and copied with execCommand instead.
(function () {
  "use strict";
  var button = document.querySelector("[data-copy-target]");
  if (!button) {
    return;
  }
  var target = document.getElementById(button.dataset.copyTarget);
  var status = document.querySelector(".copy-status");
  if (!target || !status) {
    return;
  }

  function report(copied) {
    status.textContent = copied ? status.dataset.copied : status.dataset.failed;
  }

  function copyBySelection() {
    var range = document.createRange();
    range.selectNodeContents(target);
    var selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    var copied = false;
    try {
      copied = document.execCommand("copy");
    } catch (error) {
      copied = false;
    }
    if (copied) {
      selection.removeAllRanges();
    }
    return copied;
  }

  button.addEventListener("click", function () {
    var text = target.textContent;
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(
        function () { report(true); },
        function () { report(copyBySelection()); }
      );
    } else {
      report(copyBySelection());
    }
  });
  button.hidden = false;
})();

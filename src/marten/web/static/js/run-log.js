// Live run log (run detail page): appends the lines of the run's Server-Sent Events stream
// to the log element and reloads the page when the run ends, to show its final state.
// Lines are added as text, never as HTML. Like the log file, the view keeps about the last
// 5 MB of text.
(function () {
  "use strict";
  var MAX_CHARS = 6 * 1024 * 1024;
  var KEEP_CHARS = 5 * 1024 * 1024;
  var RELOAD_DELAY_MS = 2000;
  var log = document.querySelector("[data-stream-url]");
  if (!log || !window.EventSource) {
    return;
  }
  var size = 0;
  var source = new EventSource(log.dataset.streamUrl);

  function trim() {
    var text = log.textContent;
    var start = text.indexOf("\n", text.length - KEEP_CHARS) + 1;
    log.textContent = text.slice(start);
    size = log.textContent.length;
  }

  // Every connection, including an automatic reconnection, starts with the whole log.
  source.addEventListener("open", function () {
    log.textContent = "";
    size = 0;
  });
  source.addEventListener("log", function (event) {
    var atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 4;
    log.append(event.data + "\n");
    size += event.data.length + 1;
    if (size > MAX_CHARS) {
      trim();
    }
    if (atBottom) {
      log.scrollTop = log.scrollHeight;
    }
  });
  source.addEventListener("end", function () {
    source.close();
    window.location.reload();
  });
  // The browser gave up (e.g. the run was deleted or the session expired): show the page
  // as the server sees it now, after a pause so a failing stream cannot reload in a loop.
  source.addEventListener("error", function () {
    if (source.readyState === EventSource.CLOSED) {
      window.setTimeout(function () {
        window.location.reload();
      }, RELOAD_DELAY_MS);
    }
  });
})();

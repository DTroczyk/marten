// Live run log (run detail page): appends the lines of the run's Server-Sent Events stream
// to the log element and reloads the page when the run ends, to show its final state.
// Lines are added as text, never as HTML.
(function () {
  "use strict";
  var log = document.querySelector("[data-stream-url]");
  if (!log || !window.EventSource) {
    return;
  }
  var source = new EventSource(log.dataset.streamUrl);
  // Every connection, including an automatic reconnection, starts with the whole log.
  source.addEventListener("open", function () {
    log.textContent = "";
  });
  source.addEventListener("log", function (event) {
    var atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 4;
    log.append(event.data + "\n");
    if (atBottom) {
      log.scrollTop = log.scrollHeight;
    }
  });
  source.addEventListener("end", function () {
    source.close();
    window.location.reload();
  });
})();

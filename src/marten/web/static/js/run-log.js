// Live run log (run detail page): appends the lines of the run's Server-Sent Events stream
// to the log element and reloads the page when the run ends, to show its final state.
// Every "log" event carries a JSON list of [time, at, stderr, text] lines, rendered like the
// finished log: the local time and the text in columns, standard error highlighted. Text is
// added as text, never as HTML. Like the log file, the view keeps about the last 5 MB of text.
(function () {
  "use strict";
  var MAX_CHARS = 6 * 1024 * 1024;
  var KEEP_CHARS = 5 * 1024 * 1024;
  var RELOAD_DELAY_MS = 2000;
  var log = document.querySelector("[data-stream-url]");
  if (!log || !window.EventSource) {
    return;
  }
  var stderrLabel = log.dataset.stderrLabel || "";
  var size = 0;
  var source = new EventSource(log.dataset.streamUrl);

  function lineElement(line) {
    var row = document.createElement("div");
    row.className = line[2] ? "log-line log-stderr" : "log-line";
    var time = document.createElement(line[0] ? "time" : "span");
    time.className = "log-time";
    if (line[0]) {
      time.dateTime = line[1];
      time.textContent = line[0];
    }
    var text = document.createElement("span");
    text.className = "log-text";
    if (line[2]) {
      var label = document.createElement("span");
      label.className = "visually-hidden";
      label.textContent = stderrLabel + " ";
      text.append(label);
    }
    text.append(line[3]);
    row.append(time, " ", text);
    return row;
  }

  function trim() {
    while (size > KEEP_CHARS && log.firstChild) {
      size -= log.firstChild.textContent.length;
      log.removeChild(log.firstChild);
    }
  }

  // Every connection, including an automatic reconnection, starts with the whole log.
  source.addEventListener("open", function () {
    log.replaceChildren();
    size = 0;
  });
  source.addEventListener("log", function (event) {
    var atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 4;
    var rows = document.createDocumentFragment();
    JSON.parse(event.data).forEach(function (line) {
      var row = lineElement(line);
      size += row.textContent.length;
      rows.append(row);
    });
    log.append(rows);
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

// The Shot Library panel for After Effects and Premiere Pro: the same file in both, the app it runs in picks the
// route. It asks the Shot Library service on this Mac for clips to place and places each with jsx/place.jsx, the
// app's own placing function. It only connects out, to the address in config.js (127.0.0.1 and the service's port,
// written by tools/hosts.py), and opens no port. A job is data: files, in and out points, a project folder and an
// undo name for the fixed function in place.jsx; the panel runs no code it receives.
// Protocol (server/hosts.py): GET /api/hosts/<ae|pr>/next waits up to WAIT_S for a job and answers 200 with the
// job or 204; the panel answers each job with POST /api/hosts/<ae|pr>/jobs/<id>. Every request carries
// X-Shot-Library-Host and X-Shot-Library-Protocol, which a web page from another site cannot send.
// The open project: every PROJECT_MS the panel asks the app for its project's file (ShotLibraryHost.project() in
// place.jsx) and, when it differs from what the service was last told, sends it with POST /api/hosts/<ae|pr>/project.
// The service saves the files of the AE and PR buttons next to that project.
// A job is good for job.within seconds from the moment the panel got it. The app runs the panel's script only once
// it is free of a dialog or a render, so the panel turns within into a time on this Mac's clock (job.until) and
// place.jsx places nothing after it: by then Shot Library has stopped waiting for the clip.
(function () {
  "use strict";
  if (window.__shotLibraryStarted) return;
  window.__shotLibraryStarted = true;

  var APPS = {
    AEFT: { key: "ae", name: "After Effects", button: "AE", target: "the composition" },
    PPRO: { key: "pr", name: "Premiere Pro", button: "PR", target: "the sequence" }
  };
  var PROTOCOL = "1";
  var WAIT_S = 25;
  var RETRY_MS = 3000;
  var PROJECT_MS = 2000;

  var $ = function (id) { return document.getElementById(id); };
  function status(kind, text, detail) {
    $("status").className = "pill " + kind;
    $("status").textContent = text;
    $("detail").textContent = detail || "";
  }
  function last(text) {
    $("last").textContent = new Date().toTimeString().slice(0, 8) + "  " + text;
  }

  var nodeRequire = (window.cep_node && window.cep_node.require) || window.require;
  var host = null;
  try { host = APPS[JSON.parse(window.__adobe_cep__.getHostEnvironment()).appName] || null; } catch (e) { host = null; }
  if (!host || typeof nodeRequire !== "function") {
    status("bad", "Error", "Open this panel in After Effects or Premiere Pro: Window > Extensions > Shot Library.");
    return;
  }
  var HOST = host.key;
  var http = nodeRequire("http");
  var path = nodeRequire("path");
  var url = nodeRequire("url");
  var extDir = path.dirname(url.fileURLToPath(window.location.href));
  var service;
  try {
    service = parseService(nodeRequire(path.join(extDir, "config.js")).url);
  } catch (e) {
    status("bad", "Error", "The panel's config.js is damaged. Press Update in the Settings tab of Shot Library, then restart " + host.name + ".");
    return;
  }

  // Only http on 127.0.0.1: the panel never talks to another computer.
  function parseService(text) {
    var u = new URL(String(text));
    if (u.protocol !== "http:" || u.hostname !== "127.0.0.1") throw new Error("not a local address");
    var port = Number(u.port || 80);
    if (!(port >= 1 && port <= 65535)) throw new Error("bad port");
    return { port: port };
  }

  // A JSON text as an ExtendScript literal: pure ASCII, so nothing in a file or collection name can end the
  // literal or reach the script as code (JSON.stringify already escapes quotes, backslashes and control characters).
  function literal(value) {
    return JSON.stringify(value).replace(/[\u007f-\uffff]/g, function (ch) {
      return "\\u" + ("0000" + ch.charCodeAt(0).toString(16)).slice(-4);
    });
  }

  function evalScript(code) {
    return new Promise(function (resolve) {
      window.__adobe_cep__.evalScript(code, function (res) { resolve(res); });
    });
  }

  function loadJsx() {
    var file = path.join(extDir, "jsx", "place.jsx");
    return evalScript("(function(){try{$.evalFile(" + literal(file) + ");return 'ok';}" +
      "catch(e){return 'error: ' + e.toString() + ' (line ' + e.line + ')';}})()");
  }

  // One request; it ends one way or another within timeoutMs, also when the service goes away in the middle of an
  // answer, so the loop never stops waiting for good.
  function request(method, route, body, timeoutMs) {
    return new Promise(function (resolve, reject) {
      var settled = false;
      var timer = null;
      var req = null;
      function fail(err) {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        if (req) req.destroy();
        reject(err);
      }
      function done(value) {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        resolve(value);
      }
      var data = body === undefined ? null : Buffer.from(JSON.stringify(body), "utf8");
      var headers = { "X-Shot-Library-Host": HOST, "X-Shot-Library-Protocol": PROTOCOL,
        "Accept": "application/json" };
      if (data) { headers["Content-Type"] = "application/json"; headers["Content-Length"] = data.length; }
      req = http.request({ host: "127.0.0.1", port: service.port, method: method, path: route, headers: headers },
        function (res) {
          var chunks = [];
          res.on("data", function (c) { chunks.push(c); });
          res.on("aborted", function () { fail(new Error("the answer was cut off")); });
          res.on("error", fail);
          res.on("close", function () { if (!res.complete) fail(new Error("the answer was cut off")); });
          res.on("end", function () {
            var text = Buffer.concat(chunks).toString("utf8");
            var json = null;
            try { json = text ? JSON.parse(text) : null; } catch (e) { json = null; }
            done({ status: res.statusCode, json: json });
          });
        });
      timer = setTimeout(function () { fail(new Error("timeout")); }, timeoutMs);
      req.on("error", fail);
      if (data) req.write(data);
      req.end();
    });
  }

  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }

  // One job: place.jsx answers a JSON text, {"ok": true, "result": {...}} or {"ok": false, "error": {...}}.
  function run(job) {
    if (typeof job.within === "number") job.until = Date.now() + Math.max(job.within, 0) * 1000;
    return evalScript("ShotLibraryHost.place(" + literal(job) + ")").then(function (text) {
      try {
        var answer = JSON.parse(text);
        if (answer && typeof answer.ok === "boolean") return answer;
      } catch (e) { /* below */ }
      return { ok: false, error: { code: "script", message: String(text).slice(0, 300) } };
    });
  }

  function said(answer) {
    if (answer.ok) {
      var r = answer.result || {};
      return "Placed " + (r.placed || 0) + (r.placed === 1 ? " clip" : " clips") + " in " + (r.target || host.target) + ".";
    }
    if (answer.error && answer.error.code === "late") {
      return "Not placed: " + host.name + " was busy until Shot Library stopped waiting. Press " + host.button +
        " again if you still need it.";
    }
    return "Not placed: " + ((answer.error && (answer.error.message || answer.error.code)) || "unknown error") + ".";
  }

  var ready = "Press " + host.button + " in Shot Library to place a clip here.";

  // The open project's file as the app last said it (null: not known yet) and what the service was last told
  // (null: nothing yet, or the service may have restarted since). A busy app answers the question late; until then
  // the service keeps the path it has.
  var project = { now: null, told: null, asking: false, telling: false };

  function tellProject() {
    if (project.now === null || project.now === project.told || project.telling) return;
    var p = project.now;
    project.telling = true;
    request("POST", "/api/hosts/" + HOST + "/project", { path: p }, 15000).then(function (r) {
      project.telling = false;
      if (r.status === 200) project.told = p;
    }, function () { project.telling = false; });
  }

  function watchProject() {
    if (project.asking) return;
    project.asking = true;
    evalScript("ShotLibraryHost.project()").then(function (text) {
      project.asking = false;
      var p = null;
      try { p = JSON.parse(text); } catch (e) { p = null; }
      if (typeof p === "string") project.now = p;
      tellProject();
    });
  }

  async function loop() {
    var jsx = await loadJsx();
    if (jsx !== "ok") {
      status("bad", "Error", "jsx/place.jsx didn't load: " + jsx);
      return;
    }
    watchProject();
    setInterval(watchProject, PROJECT_MS);
    for (;;) {
      var r;
      try {
        r = await request("GET", "/api/hosts/" + HOST + "/next", undefined, (WAIT_S + 15) * 1000);
      } catch (e) {
        status("wait", "Waiting for Shot Library", "Shot Library isn't running. Open it, and the panel connects by itself.");
        project.told = null;      // a service started anew knows no project yet
        await sleep(RETRY_MS);
        continue;
      }
      if (r.status === 204) { status("good", "Connected", ready); continue; }
      if (r.status === 200 && r.json && typeof r.json.id === "string") {
        status("good", "Connected", "Placing…");
        var answer = await run(r.json);
        last(said(answer));
        try {
          await request("POST", "/api/hosts/" + HOST + "/jobs/" + encodeURIComponent(r.json.id), answer, 15000);
        } catch (e) { /* the press already timed out on the service's side */ }
        status("good", "Connected", ready);
        continue;
      }
      var message = r.json && r.json.message ? r.json.message : "Shot Library answered with error " + r.status + ". Quit Shot Library and open it again.";
      status("bad", "Not connected", message);
      await sleep(r.status === 409 ? 10 * RETRY_MS : RETRY_MS);
    }
  }

  status("wait", "Starting…");
  loop();
})();

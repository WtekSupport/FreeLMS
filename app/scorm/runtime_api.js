(function () {
  "use strict";

  var boot = window.__INITIAL_ATTEMPT__ || {};
  var cmi = Object.assign({}, boot.cmi || {});
  var attemptId = boot.attempt_id;
  var commitUrl = boot.commit_url;
  var csrfToken = boot.csrf_token || "";
  var studentId = String(boot.student_id || "");
  var studentName = String(boot.student_name || "");

  var initialized = false;
  var terminated = false;
  var dirty = false;
  var lastError = "0";
  var autosaveTimer = null;

  var READ_ONLY_KEYS = {
    "cmi.core.student_id": true,
    "cmi.core.student_name": true,
    "cmi.core.total_time": true,
    "cmi.core.entry": true,
    "cmi.learner_id": true,
    "cmi.learner_name": true,
    "cmi.total_time": true,
    "cmi.entry": true,
    "cmi.interactions._children": true,
    "cmi.interactions._count": true,
    "cmi.objectives._children": true,
    "cmi.objectives._count": true
  };

  var WRITE_ONLY_KEYS = {
    "cmi.core.session_time": true,
    "cmi.core.exit": true,
    "cmi.session_time": true,
    "cmi.exit": true
  };

  function seedDefaults() {
    var hasResume = Boolean(
      cmi["cmi.core.lesson_location"] ||
        cmi["cmi.location"] ||
        cmi["cmi.suspend_data"]
    );
    var entryVal = hasResume ? "resume" : "ab-initio";
    cmi["cmi.core.student_id"] = studentId;
    cmi["cmi.core.student_name"] = studentName;
    cmi["cmi.core.entry"] = entryVal;
    if (!cmi["cmi.core.lesson_status"]) {
      cmi["cmi.core.lesson_status"] = "not attempted";
    }
    if (!cmi["cmi.core.total_time"]) {
      cmi["cmi.core.total_time"] = boot.total_time_12 || "00:00:00";
    }

    cmi["cmi.learner_id"] = studentId;
    cmi["cmi.learner_name"] = studentName;
    cmi["cmi.entry"] = entryVal;
    if (!cmi["cmi.completion_status"]) {
      cmi["cmi.completion_status"] = "not attempted";
    }
    if (!cmi["cmi.success_status"]) {
      cmi["cmi.success_status"] = "unknown";
    }
    if (!cmi["cmi.total_time"]) {
      cmi["cmi.total_time"] = boot.total_time_2004 || "PT0S";
    }
  }

  function countPrefixIndices(prefix) {
    var maxIdx = -1;
    var re = new RegExp("^" + prefix.replace(/\./g, "\\.") + "(\\d+)\\.");
    for (var k in cmi) {
      if (!Object.prototype.hasOwnProperty.call(cmi, k)) continue;
      var m = k.match(re);
      if (m) {
        var idx = parseInt(m[1], 10);
        if (idx > maxIdx) maxIdx = idx;
      }
    }
    return String(maxIdx + 1);
  }

  function payloadJson() {
    return JSON.stringify({
      cmi: cmi,
      csrf_token: csrfToken
    });
  }

  function sendCommitFetch(keepalive) {
    if (!commitUrl || !attemptId) return Promise.resolve(false);
    dirty = false;
    return fetch(commitUrl, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CSRF-Token": csrfToken
      },
      body: payloadJson(),
      keepalive: Boolean(keepalive),
      credentials: "same-origin"
    })
      .then(function (resp) {
        return resp.ok;
      })
      .catch(function () {
        dirty = true;
        return false;
      });
  }

  function sendCommitBeacon() {
    if (!commitUrl || !attemptId || !dirty) return;
    if (navigator.sendBeacon) {
      var blob = new Blob([payloadJson()], { type: "application/json" });
      if (navigator.sendBeacon(commitUrl, blob)) {
        dirty = false;
        return;
      }
    }
    sendCommitFetch(true);
  }

  function startAutosave() {
    if (autosaveTimer) return;
    autosaveTimer = window.setInterval(function () {
      if (dirty && initialized && !terminated) {
        sendCommitFetch(false);
      }
    }, 30000);
  }

  function stopAutosave() {
    if (autosaveTimer) {
      window.clearInterval(autosaveTimer);
      autosaveTimer = null;
    }
  }

  function doInitialize(param, is2004) {
    if (param !== "" && param !== undefined && param !== null) {
      lastError = "201";
      return "false";
    }
    if (terminated) {
      lastError = is2004 ? "104" : "101";
      return "false";
    }
    if (initialized) {
      lastError = is2004 ? "103" : "101";
      return "false";
    }
    seedDefaults();
    initialized = true;
    lastError = "0";
    startAutosave();
    return "true";
  }

  function doTerminate(param, is2004) {
    if (param !== "" && param !== undefined && param !== null) {
      lastError = "201";
      return "false";
    }
    if (!initialized) {
      lastError = is2004 ? "112" : "301";
      return "false";
    }
    if (terminated) {
      lastError = is2004 ? "113" : "101";
      return "false";
    }
    stopAutosave();
    terminated = true;
    lastError = "0";
    sendCommitFetch(true);
    return "true";
  }

  function doGetValue(key, is2004) {
    if (!initialized || terminated) {
      lastError = is2004 ? (terminated ? "123" : "122") : "301";
      return "";
    }
    if (typeof key !== "string" || !key) {
      lastError = is2004 ? "301" : "201";
      return "";
    }
    if (WRITE_ONLY_KEYS[key]) {
      lastError = is2004 ? "405" : "404";
      return "";
    }
    lastError = "0";
    if (key === "cmi.interactions._children") {
      return "id,type,objectives,timestamp,correct_responses,weighting,learner_response,result,latency,description";
    }
    if (key === "cmi.interactions._count") {
      return countPrefixIndices("cmi.interactions.");
    }
    if (key === "cmi.objectives._children") {
      return "id,score,success_status,completion_status,description";
    }
    if (key === "cmi.objectives._count") {
      return countPrefixIndices("cmi.objectives.");
    }
    var crMatch = key.match(/^cmi\.interactions\.(\d+)\.correct_responses\._count$/);
    if (crMatch) {
      return countPrefixIndices("cmi.interactions." + crMatch[1] + ".correct_responses.");
    }
    var objCrMatch = key.match(/^cmi\.interactions\.(\d+)\.objectives\._count$/);
    if (objCrMatch) {
      return countPrefixIndices("cmi.interactions." + objCrMatch[1] + ".objectives.");
    }
    if (Object.prototype.hasOwnProperty.call(cmi, key)) {
      return String(cmi[key]);
    }
    return "";
  }

  function doSetValue(key, value, is2004) {
    if (!initialized || terminated) {
      lastError = is2004 ? (terminated ? "133" : "132") : "301";
      return "false";
    }
    if (typeof key !== "string" || !key) {
      lastError = is2004 ? "351" : "201";
      return "false";
    }
    if (READ_ONLY_KEYS[key] || /\._(count|children)$/.test(key)) {
      lastError = is2004 ? "404" : "403";
      return "false";
    }
    cmi[key] = value === undefined || value === null ? "" : String(value);
    dirty = true;
    lastError = "0";
    return "true";
  }

  function doCommit(param, is2004) {
    if (param !== "" && param !== undefined && param !== null) {
      lastError = "201";
      return "false";
    }
    if (!initialized || terminated) {
      lastError = is2004 ? (terminated ? "143" : "142") : "301";
      return "false";
    }
    lastError = "0";
    sendCommitFetch(false);
    return "true";
  }

  var ERRORS_12 = {
    "0": "No Error",
    "101": "General Exception",
    "201": "Invalid argument error",
    "301": "Not initialized",
    "401": "Not implemented error",
    "403": "Element is read only",
    "404": "Element is write only"
  };

  var ERRORS_2004 = {
    "0": "No Error",
    "101": "General Exception",
    "103": "Already Initialized",
    "104": "Content Instance Terminated",
    "112": "Termination Before Initialization",
    "113": "Termination After Termination",
    "122": "Retrieve Data Before Initialization",
    "123": "Retrieve Data After Termination",
    "132": "Store Data Before Initialization",
    "133": "Store Data After Termination",
    "142": "Commit Before Initialization",
    "143": "Commit After Termination",
    "201": "General Argument Error",
    "301": "General Get Failure",
    "351": "General Set Failure",
    "404": "Data Model Element Is Read Only",
    "405": "Data Model Element Is Write Only"
  };

  // SCORM 1.2 API
  window.API = {
    LMSInitialize: function (p) { return doInitialize(p, false); },
    LMSFinish: function (p) { return doTerminate(p, false); },
    LMSGetValue: function (k) { return doGetValue(k, false); },
    LMSSetValue: function (k, v) { return doSetValue(k, v, false); },
    LMSCommit: function (p) { return doCommit(p, false); },
    LMSGetLastError: function () { return lastError; },
    LMSGetErrorString: function (code) { return ERRORS_12[String(code)] || "Unknown Error"; },
    LMSGetDiagnostic: function (code) { return ERRORS_12[String(code)] || "No diagnostic"; }
  };

  // SCORM 2004 API
  window.API_1484_11 = {
    Initialize: function (p) { return doInitialize(p, true); },
    Terminate: function (p) { return doTerminate(p, true); },
    GetValue: function (k) { return doGetValue(k, true); },
    SetValue: function (k, v) { return doSetValue(k, v, true); },
    Commit: function (p) { return doCommit(p, true); },
    GetLastError: function () { return lastError; },
    GetErrorString: function (code) { return ERRORS_2004[String(code)] || "Unknown Error"; },
    GetDiagnostic: function (code) { return ERRORS_2004[String(code)] || "No diagnostic"; }
  };

  window.addEventListener("pagehide", sendCommitBeacon);
  window.addEventListener("beforeunload", sendCommitBeacon);

  window.freelmsExit = function (targetUrl) {
    stopAutosave();
    if (initialized && !terminated) {
      terminated = true;
    }
    sendCommitFetch(true).finally(function () {
      window.location.href = targetUrl || "/";
    });
  };
})();

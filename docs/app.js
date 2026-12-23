/* JobRadar page logic: passphrase gate (WebCrypto), then cards, search, and area chips. */
(function () {
  "use strict";

  var ENVELOPE_FORMAT = "jobradar-encrypted-v1";

  // Area chips. Words are matched against the lowercased location text.
  var AREAS = [
    { id: "insurance", label: "Insurance", tag: "insurance" },
    { id: "all", label: "All" },
    {
      id: "manhattan", label: "Manhattan",
      words: ["manhattan", "new york, ny", "new york, new york", "new york city", "nyc",
        "midtown", "harlem", "soho", "yorkville", "financial district", "lower east side",
        "upper east side", "upper west side"]
    },
    {
      id: "brooklyn", label: "Brooklyn",
      words: ["brooklyn", "williamsburg", "bushwick", "park slope", "bay ridge",
        "brooklyn heights", "coney island", "downtown brooklyn", "sunset park",
        "greenpoint", "crown heights", "flatbush"]
    },
    {
      id: "queens", label: "Queens",
      words: ["queens", "astoria", "flushing", "jamaica", "long island city",
        "forest hills", "sunnyside", "ridgewood", "bayside", "jackson heights", "elmhurst"]
    },
    { id: "bronx", label: "Bronx", words: ["bronx", "riverdale", "fordham"] },
    { id: "staten-island", label: "Staten Island", words: ["staten island"] },
    {
      id: "new-jersey", label: "New Jersey", pattern: /\bnj\b|\bnew jersey\b/,
      words: ["jersey city", "hoboken", "newark", "union city", "west new york", "weehawken",
        "north bergen", "secaucus", "kearny", "bayonne", "guttenberg", "hackensack",
        "fort lee", "cliffside park", "palisades park", "englewood", "bloomfield",
        "montclair", "belleville", "harrison", "east orange", "irvington", "elizabeth",
        "linden", "rahway", "passaic", "clifton", "fairview", "ridgefield", "teaneck",
        "paramus"]
    }
  ];

  // --- Elements -----------------------------------------------------------
  var gateEl = document.getElementById("gate");
  var appEl = document.getElementById("app");
  var gateForm = document.getElementById("gate-form");
  var passEl = document.getElementById("passphrase");
  var gateBtn = document.getElementById("gate-btn");
  var gateError = document.getElementById("gate-error");

  var jobs = [];
  var activeArea = "all";
  var searchEl = document.getElementById("search");
  var listEl = document.getElementById("jobs");
  var countEl = document.getElementById("count");
  var refreshEl = document.getElementById("refresh");
  var emptyEl = document.getElementById("empty");
  var bannerEl = document.getElementById("sample-banner");
  var chipsEl = document.getElementById("chips");

  // Fetch the encrypted file once. The bytes stay in memory for retries.
  var envelopePromise = fetch("jobs.json", { cache: "no-store" }).then(function (res) {
    if (!res.ok) throw new Error("HTTP " + res.status);
    return res.json();
  });

  // --- Small helpers ------------------------------------------------------
  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function b64ToBytes(b64) {
    var bin = atob(b64);
    var out = new Uint8Array(bin.length);
    for (var i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  }

  function formatRefresh(iso) {
    if (!iso) return "Not refreshed yet";
    var d = new Date(iso);
    if (isNaN(d.getTime())) return "Last refresh time unknown";
    var text = d.toLocaleString("en-US", {
      timeZone: "America/New_York",
      month: "short", day: "numeric", hour: "numeric", minute: "2-digit"
    });
    return "Last refreshed " + text + " ET";
  }

  function formatPosted(dateStr) {
    if (!dateStr) return "Date not listed";
    var parts = dateStr.split("-");
    if (parts.length !== 3) return "Date not listed";
    var posted = new Date(Date.UTC(+parts[0], +parts[1] - 1, +parts[2]));
    if (isNaN(posted.getTime())) return "Date not listed";
    var now = new Date();
    var today = Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate());
    if (posted.getTime() > today) return "Posted " + dateStr;
    var days = Math.round((today - posted.getTime()) / 86400000);
    if (days === 0) return "Posted today";
    if (days === 1) return "Posted yesterday";
    if (days < 7) return "Posted " + days + " days ago";
    var d = posted.toLocaleDateString("en-US", { timeZone: "UTC", month: "short", day: "numeric" });
    return "Posted " + d;
  }

  function sortJobs(list) {
    return list.slice().sort(function (a, b) {
      if (b.score !== a.score) return b.score - a.score;
      return (b.posted_date || "").localeCompare(a.posted_date || "");
    });
  }

  // --- Passphrase gate ----------------------------------------------------
  function showGateError(message) {
    gateError.textContent = message;
    gateError.hidden = false;
  }

  function clearGateError() {
    gateError.hidden = true;
    gateError.textContent = "";
  }

  async function decryptEnvelope(passphrase) {
    var envelope = await envelopePromise;
    if (!envelope || envelope.format !== ENVELOPE_FORMAT ||
        !envelope.salt || !envelope.iv || !envelope.ciphertext ||
        typeof envelope.iterations !== "number") {
      var bad = new Error("bad-file");
      bad.code = "BAD_FILE";
      throw bad;
    }
    var salt = b64ToBytes(envelope.salt);
    var iv = b64ToBytes(envelope.iv);
    var data = b64ToBytes(envelope.ciphertext);

    var baseKey = await crypto.subtle.importKey(
      "raw", new TextEncoder().encode(passphrase), "PBKDF2", false, ["deriveKey"]
    );
    var key = await crypto.subtle.deriveKey(
      { name: "PBKDF2", salt: salt, iterations: envelope.iterations, hash: "SHA-256" },
      baseKey,
      { name: "AES-GCM", length: 256 },
      false,
      ["decrypt"]
    );
    var plain;
    try {
      plain = await crypto.subtle.decrypt({ name: "AES-GCM", iv: iv }, key, data);
    } catch (e) {
      var wrong = new Error("wrong-passphrase");
      wrong.code = "WRONG_PASSPHRASE";
      throw wrong;
    }
    return JSON.parse(new TextDecoder().decode(plain));
  }

  gateForm.addEventListener("submit", async function (event) {
    event.preventDefault();
    clearGateError();

    var passphrase = passEl.value.trim();
    if (!passphrase) {
      showGateError("Enter the passphrase first.");
      passEl.focus();
      return;
    }
    if (!window.crypto || !crypto.subtle) {
      showGateError("This browser cannot open the lock. Open the page on https or localhost, or use a newer browser.");
      return;
    }

    gateBtn.disabled = true;
    gateBtn.textContent = "Opening…";
    try {
      var data = await decryptEnvelope(passphrase);
      openApp(data);
    } catch (err) {
      if (err && err.code === "WRONG_PASSPHRASE") {
        showGateError("Wrong passphrase. Check it and try again.");
      } else if (err && err.code === "BAD_FILE") {
        showGateError("The job data file is not in the expected format.");
      } else {
        showGateError("Could not load the job list. Check your connection and try again.");
      }
      passEl.select();
    } finally {
      gateBtn.disabled = false;
      gateBtn.textContent = "Open list";
    }
  });

  // --- Area chips ---------------------------------------------------------
  function buildChips() {
    AREAS.forEach(function (area) {
      var b = el("button", "chip" + (area.id === "all" ? " is-active" : ""), area.label);
      b.type = "button";
      b.dataset.area = area.id;
      b.setAttribute("aria-pressed", area.id === "all" ? "true" : "false");
      b.addEventListener("click", function () { setArea(area.id); });
      chipsEl.appendChild(b);
    });
  }

  function setArea(id) {
    activeArea = id;
    Array.prototype.forEach.call(chipsEl.children, function (b) {
      var on = b.dataset.area === id;
      b.classList.toggle("is-active", on);
      b.setAttribute("aria-pressed", on ? "true" : "false");
    });
    render();
  }

  function areaMatches(job, area) {
    if (area.id === "all") return true;
    if (area.tag) return job.tag === area.tag;
    var loc = (job.location || "").toLowerCase();
    if (area.words && area.words.some(function (w) { return loc.indexOf(w) !== -1; })) return true;
    return !!(area.pattern && area.pattern.test(loc));
  }

  // --- Cards and filtering ------------------------------------------------
  function buildCard(job) {
    var card = el("article", "card");

    var top = el("div", "card-top");
    top.appendChild(el("h2", "job-title", job.title || "Untitled role"));
    var score = el("span", "score", String(job.score));
    score.title = "Match score";
    score.setAttribute("aria-label", "Match score " + job.score);
    top.appendChild(score);
    card.appendChild(top);

    card.appendChild(el("p", "company", job.company || "Company not listed"));

    var facts = el("ul", "facts");
    if (job.pay) facts.appendChild(el("li", "pay", job.pay));
    facts.appendChild(el("li", "", job.location || "New York, NY"));
    card.appendChild(facts);

    var reasons = Array.isArray(job.match_reasons) ? job.match_reasons : [];
    var why = el("p", "why");
    why.appendChild(el("span", "", "Why it matched: "));
    why.appendChild(document.createTextNode(
      reasons.length ? reasons.slice(0, 2).join(" · ") : "Fits your profile"
    ));
    if (reasons.length > 2) why.title = reasons.join(" · ");
    card.appendChild(why);

    var bottom = el("div", "card-bottom");
    bottom.appendChild(el("span", "meta", formatPosted(job.posted_date)));
    bottom.appendChild(el("span", "tag", job.source || "Source"));
    if (job.tag === "insurance") bottom.appendChild(el("span", "tag insurance", "Insurance"));
    if (job.sample) bottom.appendChild(el("span", "tag sample", "sample"));

    var apply = el("a", "apply", "Apply ↗");
    apply.href = job.apply_url || "#";
    apply.target = "_blank";
    apply.rel = "noopener noreferrer";
    apply.setAttribute("aria-label", "Apply for " + (job.title || "job") + " at " + (job.company || "") + " (opens in a new tab)");
    bottom.appendChild(apply);

    card.appendChild(bottom);
    return card;
  }

  function currentArea() {
    for (var i = 0; i < AREAS.length; i++) {
      if (AREAS[i].id === activeArea) return AREAS[i];
    }
    return AREAS[0];
  }

  function render() {
    var q = (searchEl.value || "").trim().toLowerCase();
    var terms = q.split(/\s+/).filter(Boolean);
    var area = currentArea();
    var filtersOn = terms.length > 0 || area.id !== "all";

    var shown = jobs.filter(function (job) {
      if (!areaMatches(job, area)) return false;
      if (!terms.length) return true;
      var hay = [
        job.title, job.company, job.location, job.pay || "",
        (job.match_reasons || []).join(" "), job.source || ""
      ].join(" ").toLowerCase();
      return terms.every(function (t) { return hay.indexOf(t) !== -1; });
    });

    listEl.textContent = "";
    shown.forEach(function (job) { listEl.appendChild(buildCard(job)); });

    if (jobs.length === 0) {
      countEl.textContent = "";
      emptyEl.hidden = false;
      emptyEl.textContent = "No jobs yet. Run fetch_jobs.py, or wait for the 7:00 AM New York workflow run.";
    } else if (shown.length === 0) {
      countEl.textContent = "0 of " + jobs.length + " matches";
      emptyEl.hidden = false;
      emptyEl.textContent = "No matches for this search and area. Try All or clear the search.";
    } else {
      countEl.textContent = filtersOn
        ? shown.length + " of " + jobs.length + " matches"
        : jobs.length + (jobs.length === 1 ? " match" : " matches");
      emptyEl.hidden = true;
    }
  }

  // --- Unlock -------------------------------------------------------------
  function openApp(data) {
    jobs = sortJobs(Array.isArray(data.jobs) ? data.jobs : []);
    refreshEl.textContent = formatRefresh(data.generated_at);
    bannerEl.hidden = !data.sample;
    passEl.value = "";
    clearGateError();
    gateEl.hidden = true;
    appEl.hidden = false;
    render();
    window.scrollTo(0, 0);
  }

  buildChips();
  searchEl.addEventListener("input", render);
})();

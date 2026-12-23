/* Polibot dashboard. Plain JavaScript, no build step, no external requests.
 *
 * Security: comment text, phrases and headlines come from the public internet. They are
 * only ever inserted with textContent (via h()), never as HTML, and links are limited
 * to http(s) URLs.
 */
(function () {
  "use strict";

  var DATA = "data/";
  var LEANS = ["left", "right", "other", "unclear"];
  var LEAN_LABEL = { left: "Left-leaning", right: "Right-leaning", other: "Other", unclear: "Unclear", mixed: "Mixed" };
  var LEAN_LONG = {
    left: "Left-leaning framing",
    right: "Right-leaning framing",
    other: "Anti-system or foreign state-media framing",
    unclear: "No clear lean",
    mixed: "Used with several leans",
  };
  var PLATFORM = { bluesky: "Bluesky", bluesky_live: "Bluesky (live stream)", mastodon: "Mastodon", nostr: "Nostr", lemmy: "Lemmy", hackernews: "Hacker News", reddit: "Reddit", youtube: "YouTube", x: "X", demo: "Demo" };
  var REFRESH_MS = 5 * 60 * 1000;

  var state = { index: null, cats: {}, phrases: null, lastGenerated: null };
  var main = document.getElementById("main");
  var tooltip = document.getElementById("tooltip");

  // ---------- helpers ----------
  function h(tag, attrs) {
    var el = document.createElement(tag);
    if (attrs) {
      for (var k in attrs) {
        if (!Object.prototype.hasOwnProperty.call(attrs, k)) continue;
        var v = attrs[k];
        if (v === null || v === undefined || v === false) continue;
        if (k === "class") el.className = v;
        else if (k === "text") el.textContent = v;
        else if (k === "style") el.setAttribute("style", v);
        else if (k.slice(0, 2) === "on" && typeof v === "function") el.addEventListener(k.slice(2), v);
        else if (k === "href") { var u = safeHref(v); if (u) el.setAttribute("href", u); }
        else el.setAttribute(k, v === true ? "" : v);
      }
    }
    for (var i = 2; i < arguments.length; i++) append(el, arguments[i]);
    return el;
  }
  function append(el, child) {
    if (child === null || child === undefined || child === false) return;
    if (Array.isArray(child)) { child.forEach(function (c) { append(el, c); }); return; }
    if (typeof child === "string" || typeof child === "number") el.appendChild(document.createTextNode(String(child)));
    else el.appendChild(child);
  }
  var SVGNS = "http://www.w3.org/2000/svg";
  function s(tag, attrs) {
    var el = document.createElementNS(SVGNS, tag);
    for (var k in attrs || {}) {
      if (k === "text") el.textContent = attrs[k];
      else if (attrs[k] !== null && attrs[k] !== undefined) el.setAttribute(k, attrs[k]);
    }
    return el;
  }
  function safeHref(u) {
    if (typeof u !== "string") return "";
    if (u.charAt(0) === "#") return u;
    return /^https?:\/\//i.test(u) ? u : "";
  }
  function fmt(n) {
    if (n === null || n === undefined || isNaN(n)) return "–";
    if (Math.abs(n) >= 1e6) return (n / 1e6).toFixed(1).replace(/\.0$/, "") + "M";
    if (Math.abs(n) >= 1e4) return (n / 1e3).toFixed(1).replace(/\.0$/, "") + "K";
    return Number(n).toLocaleString("en-US");
  }
  function pct(x) { return x === null || x === undefined ? "–" : (x * 100 < 1 && x > 0 ? "<1" : Math.round(x * 100)) + "%"; }
  function ago(iso) {
    if (!iso) return "never";
    var d = (Date.now() - Date.parse(iso)) / 1000;
    if (d < 90) return "just now";
    if (d < 3600) return Math.round(d / 60) + " min ago";
    if (d < 86400) return Math.round(d / 3600) + " h ago";
    return Math.round(d / 86400) + " d ago";
  }
  function dateLabel(iso, withTime) {
    if (!iso) return "";
    var d = new Date(iso.length === 10 ? iso + "T12:00:00Z" : iso);
    var opts = withTime ? { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" } : { month: "short", day: "numeric" };
    return d.toLocaleString("en-US", opts);
  }
  function leanColor(lean) { return "var(--lean-" + (LEANS.indexOf(lean) >= 0 ? lean : "unclear") + ")"; }
  function leanChip(lean, ai, title) {
    var l = lean || "unclear";
    return h("span", { class: "chip" + (ai ? " ai" : ""), title: title || LEAN_LONG[l] || l },
      h("span", { class: "swatch", style: "background:" + leanColor(l) }), LEAN_LABEL[l] || l);
  }
  function platformName(p) { return PLATFORM[p] || p || "?"; }
  function escapeRe(x) { return x.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"); }
  function norm(t) { return (t || "").toLowerCase().replace(/[’‘]/g, "'"); }
  function phraseRegex(p) {
    var body = escapeRe(norm(p)).replace(/\\-/g, "[\\s\\-]?").replace(/ /g, "[\\s\\-]+");
    return new RegExp("(^|[^a-z0-9#])#?" + body + "(?![a-z0-9])", "i");
  }
  function tacticLabel(code) {
    var t = state.index && state.index.tactics && state.index.tactics[code];
    return t ? t.label : code;
  }

  async function getJSON(path) {
    var res = await fetch(DATA + path, { cache: "no-store" });
    if (!res.ok) throw new Error(res.status + " " + path);
    return res.json();
  }

  // ---------- tooltip ----------
  function showTip(evt, build) {
    tooltip.textContent = "";
    append(tooltip, build());
    tooltip.hidden = false;
    var r = evt.target.getBoundingClientRect ? evt.target.getBoundingClientRect() : null;
    var x = evt.clientX, y = evt.clientY;
    if ((x === undefined || (x === 0 && y === 0)) && r) { x = r.left + r.width / 2; y = r.top; }
    var tw = tooltip.offsetWidth, th = tooltip.offsetHeight;
    var left = Math.min(window.innerWidth - tw - 8, Math.max(8, x + 14));
    var top = y - th - 12 < 8 ? y + 16 : y - th - 12;
    tooltip.style.left = left + "px";
    tooltip.style.top = top + "px";
  }
  function hideTip() { tooltip.hidden = true; }
  function tipRow(color, value, label) {
    return h("div", { class: "tt-row" }, h("span", { class: "tt-key", style: "background:" + color }), h("b", { text: fmt(value) }), h("span", { text: label }));
  }

  // ---------- charts ----------
  function sparkline(values, w, hgt) {
    w = w || 120; hgt = hgt || 28;
    var svg = s("svg", { class: "spark", width: w, height: hgt, viewBox: "0 0 " + w + " " + hgt, role: "img",
      "aria-label": "Daily counts, last " + values.length + " days: " + values.join(", ") });
    if (!values.length) return svg;
    var max = Math.max.apply(null, values.concat([1]));
    var pad = 5, step = (w - pad * 2) / Math.max(values.length - 1, 1);
    var pts = values.map(function (v, i) { return [pad + i * step, hgt - pad - (v / max) * (hgt - pad * 2)]; });
    svg.appendChild(s("polyline", { class: "line", points: pts.map(function (p) { return p[0].toFixed(1) + "," + p[1].toFixed(1); }).join(" ") }));
    var last = pts[pts.length - 1];
    svg.appendChild(s("circle", { class: "end", cx: last[0], cy: last[1], r: 4 }));
    return svg;
  }

  function segBar(counts, opts) {
    opts = opts || {};
    var total = LEANS.reduce(function (a, l) { return a + (counts[l] || 0); }, 0);
    var bar = h("div", { class: "segbar" + (opts.tall ? " tall" : ""), role: "img",
      "aria-label": LEANS.map(function (l) { return LEAN_LABEL[l] + " " + (counts[l] || 0); }).join(", ") });
    if (!total) { bar.appendChild(h("i", { style: "flex:1;background:var(--grid)" })); return bar; }
    LEANS.forEach(function (l) {
      var n = counts[l] || 0;
      if (!n) return;
      var share = n / total;
      var seg = h("i", { style: "flex:" + share + " 1 0;background:" + leanColor(l), tabindex: opts.tall ? "0" : null,
        class: l === "unclear" && opts.tall ? "dark-text" : null });
      if (opts.tall && share >= 0.12) seg.textContent = Math.round(share * 100) + "%";
      if (opts.tall) {
        var tip = function (e) { showTip(e, function () { return [h("div", { class: "tt-title", text: LEAN_LONG[l] }), tipRow(leanColor(l), n, Math.round(share * 100) + "% of flagged")]; }); };
        seg.addEventListener("pointermove", tip); seg.addEventListener("focus", tip);
        seg.addEventListener("pointerleave", hideTip); seg.addEventListener("blur", hideTip);
      }
      bar.appendChild(seg);
    });
    return bar;
  }

  function leanLegend() {
    return h("div", { class: "legend" }, LEANS.map(function (l) {
      return h("span", { title: LEAN_LONG[l] }, h("span", { class: "swatch", style: "background:" + leanColor(l) }), LEAN_LABEL[l]);
    }));
  }

  /* Daily columns, stacked by lean. One shared y-axis. Drawn at the container's real
     pixel width (and redrawn on resize) so text never scales with the card. */
  function stackedDaily(daily) {
    var box = h("div", { class: "chart" });
    var lastW = 0;
    function draw() {
      var w = Math.round(box.clientWidth);
      if (!w || w === lastW) return;
      lastW = w;
      box.textContent = "";
      box.appendChild(stackedDailySvg(daily, w));
    }
    if (window.ResizeObserver) new ResizeObserver(draw).observe(box);
    requestAnimationFrame(draw);
    return box;
  }
  function stackedDailySvg(daily, W) {
    var H = 240, L = 40, R = 8, T = 10, B = 24;
    var n = daily.length;
    var totals = daily.map(function (d) { return LEANS.reduce(function (a, l) { return a + (d[l] || 0); }, 0); });
    var max = niceMax(Math.max.apply(null, totals.concat([1])));
    var plotW = W - L - R, plotH = H - T - B;
    var band = plotW / n, colW = Math.min(24, band * 0.62);
    var labelEvery = band * 7 >= 60 ? 7 : 14;
    var y = function (v) { return T + plotH - (v / max) * plotH; };
    var svg = s("svg", { width: W, height: H, viewBox: "0 0 " + W + " " + H, role: "img",
      "aria-label": "Flagged comments per day by lean, last " + n + " days. Use the table view for exact values." });
    var ticks = max % 2 === 0 ? [0, max / 2, max] : [0, max];
    ticks.forEach(function (t) {
      svg.appendChild(s("line", { class: t === 0 ? "baseline" : "gridline", x1: L, x2: W - R, y1: y(t), y2: y(t) }));
      svg.appendChild(s("text", { class: "tick", x: L - 6, y: y(t) + 4, "text-anchor": "end", text: fmt(t) }));
    });
    daily.forEach(function (d, i) {
      var cx = L + band * i + band / 2;
      var g = s("g", { class: "col", tabindex: "0", role: "img",
        "aria-label": dateLabel(d.date) + ": " + totals[i] + " flagged; " + LEANS.map(function (l) { return LEAN_LABEL[l] + " " + (d[l] || 0); }).join(", ") });
      g.appendChild(s("rect", { class: "hit", x: L + band * i, y: T, width: band, height: plotH }));
      var base = 0;
      var visible = LEANS.filter(function (l) { return (d[l] || 0) > 0; });
      visible.forEach(function (l, k) {
        var v = d[l];
        var y0 = y(base), y1 = y(base + v);
        var top = y1 + (k > 0 ? 0 : 0), bottom = y0 - (k > 0 ? 2 : 0); // 2px surface gap between segments
        var hgt = Math.max(bottom - top, 0.5);
        var isTop = k === visible.length - 1;
        if (isTop && hgt > 4) g.appendChild(s("path", { class: "seg", d: roundedTop(cx - colW / 2, top, colW, hgt, 4), fill: leanColor(l) }));
        else g.appendChild(s("rect", { class: "seg", x: cx - colW / 2, y: top, width: colW, height: hgt, fill: leanColor(l) }));
        base += v;
      });
      var tip = function (e) {
        showTip(e, function () {
          return [h("div", { class: "tt-title", text: dateLabel(d.date) + " · " + fmt(totals[i]) + " flagged" })]
            .concat(LEANS.slice().reverse().map(function (l) { return tipRow(leanColor(l), d[l] || 0, LEAN_LABEL[l]); }))
            .concat(d.collected ? [h("div", { class: "tt-title", style: "margin:4px 0 0", text: fmt(d.collected) + " comments analysed" })] : []);
        });
      };
      g.addEventListener("pointermove", tip); g.addEventListener("focus", tip);
      g.addEventListener("pointerleave", hideTip); g.addEventListener("blur", hideTip);
      svg.appendChild(g);
      if (i % labelEvery === (n - 1) % labelEvery) svg.appendChild(s("text", { class: "tick", x: cx, y: H - 6, "text-anchor": "middle", text: dateLabel(d.date) }));
    });
    return svg;
  }
  function roundedTop(x, y, w, hgt, r) {
    r = Math.min(r, w / 2, hgt);
    return "M" + x + "," + (y + hgt) + "V" + (y + r) + "Q" + x + "," + y + " " + (x + r) + "," + y +
      "H" + (x + w - r) + "Q" + (x + w) + "," + y + " " + (x + w) + "," + (y + r) + "V" + (y + hgt) + "Z";
  }
  function niceMax(v) {
    var p = Math.pow(10, Math.floor(Math.log10(v)));
    var m = v / p;
    var nice = m <= 1 ? 1 : m <= 2 ? 2 : m <= 4 ? 4 : m <= 5 ? 5 : 10;
    var out = nice * p;
    return out < 2 ? 2 : out;
  }
  function dailyTable(daily) {
    return h("div", { class: "table-wrap" }, h("table", null,
      h("thead", null, h("tr", null, h("th", { text: "Day" }), LEANS.map(function (l) { return h("th", { class: "num", text: LEAN_LABEL[l] }); }),
        h("th", { class: "num", text: "Flagged" }), h("th", { class: "num", text: "Analysed" }))),
      h("tbody", null, daily.slice().reverse().map(function (d) {
        return h("tr", null, h("td", { text: dateLabel(d.date) }), LEANS.map(function (l) { return h("td", { class: "num", text: fmt(d[l] || 0) }); }),
          h("td", { class: "num", text: fmt(d.flagged) }), h("td", { class: "num", text: fmt(d.collected) }));
      }))));
  }
  function chartWithTable(daily, title, sub) {
    var body = h("div", null, stackedDaily(daily));
    var btnChart = h("button", { type: "button", "aria-pressed": "true", text: "Chart" });
    var btnTable = h("button", { type: "button", "aria-pressed": "false", text: "Table" });
    btnChart.onclick = function () { body.textContent = ""; body.appendChild(stackedDaily(daily)); btnChart.setAttribute("aria-pressed", "true"); btnTable.setAttribute("aria-pressed", "false"); };
    btnTable.onclick = function () { body.textContent = ""; body.appendChild(dailyTable(daily)); btnTable.setAttribute("aria-pressed", "true"); btnChart.setAttribute("aria-pressed", "false"); };
    return h("div", { class: "card pad" },
      h("div", { class: "section-head" }, h("div", null, h("h2", { text: title }), sub ? h("p", { text: sub }) : null),
        h("div", { class: "view-toggle" }, btnChart, btnTable)),
      leanLegend(), h("div", { style: "margin-top:10px" }, body));
  }

  function tile(label, value, note) {
    return h("div", { class: "card tile" }, h("div", { class: "label", text: label }), h("div", { class: "value", text: value }), note ? h("div", { class: "note", text: note }) : null);
  }

  function updatedLine(idx) {
    var stale = idx.generated_at && Date.now() - Date.parse(idx.generated_at) > 14 * 3600 * 1000;
    return h("div", { class: "updated" + (stale ? " stale" : ""), title: idx.generated_at || "" },
      h("span", { class: "dot", "aria-hidden": "true" }),
      "Updated " + ago(idx.generated_at) + (stale ? " — updates may be paused" : " · refreshes every few hours"));
  }

  // ---------- views ----------
  function viewHome() {
    var idx = state.index;
    var t = idx.totals || {};
    var cats = (idx.categories || []).slice().sort(function (a, b) {
      return (b.stats.flagged_2d - a.stats.flagged_2d) || (b.stats.flagged_7d - a.stats.flagged_7d);
    });
    var frag = h("div", null,
      h("div", { class: "page-head" },
        h("div", null, h("h1", { text: "What political bots are saying right now" }),
          h("p", { class: "lede", text: "Comments from bot-like and coordinated accounts on today's political topics, grouped by topic. Pick a topic to see the phrases being pushed, the messages being copy-pasted, and the comments themselves." })),
        updatedLine(idx)),
      h("div", { class: "tiles" },
        tile("Flagged comments, past 7 days", fmt(t.flagged_7d), "from " + fmt(t.accounts_7d) + " bot-like accounts"),
        tile("Copied messages, past 7 days", fmt(t.campaigns_7d), "each posted by " + minAccounts() + "+ accounts"),
        tile("Political comments read, past 2 days", fmt(t.collected_2d), "across all platforms"),
        tile("Sources working", String((idx.sources || []).filter(function (x) { return x.status === "ok" || x.status === "partial"; }).length),
          "of " + (idx.sources || []).length + ", details at the bottom")),
      idx.comments && idx.comments.length ? h("div", { class: "section" },
        h("div", { class: "section-head" }, h("h2", { text: "Newest flagged comments" }), h("p", { text: "One per account. Open a topic below to see them all." })),
        h("div", { class: "card" }, idx.comments.map(function (c) { return commentRow(c, true); }))) : null,
      h("div", { class: "section" },
        h("div", { class: "section-head" }, h("h2", { text: "Topics" }), h("p", { text: "Sorted by flagged comments in the past 2 days." })),
        h("div", { class: "topic-grid" }, cats.map(topicCard))),
      h("div", { class: "section card pad" },
        h("div", { class: "section-head" }, h("div", null, h("h2", { text: "Phrases being pushed now" }), h("p", { text: PHRASE_NOTE })),
          h("a", { href: "#/phrases", text: "All phrases" })),
        phrasesTable((idx.phrases || []).slice(0, 8), null, true)),
      idx.campaigns && idx.campaigns.length ? campaignsSection(idx.campaigns, "Top copied messages", true) : null,
      h("div", { class: "section card pad" },
        h("div", { class: "section-head" }, h("h2", { text: "Lean of flagged comments, past 7 days" }),
          h("p", { text: "Based on the framing words used, not on who wrote them." })),
        segBar(t.lean_7d || {}, { tall: true }), h("div", { style: "margin-top:10px" }, leanLegend())),
      idx.daily && idx.daily.length ? h("div", { class: "section" }, chartWithTable(idx.daily, "Flagged comments per day, all topics", "Each comment counted once, by the day it was posted.")) : null,
      statusSection(idx));
    return frag;
  }

  function topicCard(c) {
    var st = c.stats || {};
    var empty = !st.flagged_7d && !st.campaigns_7d;
    return h("a", { class: "card topic-card" + (empty ? " empty" : ""), href: "#/topic/" + encodeURIComponent(c.slug) },
      h("div", { class: "row" },
        h("div", null, h("h3", { text: c.name }), h("p", { class: "desc", text: c.description })),
        h("div", { class: "count", title: "Flagged comments in the past 2 days" }, fmt(st.flagged_2d), h("small", { text: "past 2 days" }))),
      h("div", { class: "row", style: "align-items:center" },
        sparkline(c.spark || []), h("span", { class: "small muted", text: fmt(st.flagged_7d) + " in 7 days" + (st.campaigns_7d ? " · " + st.campaigns_7d + " copied message" + (st.campaigns_7d > 1 ? "s" : "") : "") })),
      segBar(c.lean_7d || {}),
      c.top_phrases && c.top_phrases.length ? h("div", { class: "phrases" }, c.top_phrases.slice(0, 4).map(function (p) {
        return h("span", { class: "chip", title: LEAN_LONG[p.lean] + " · used by " + p.accounts + " accounts with bot-like signals" },
          h("span", { class: "swatch", style: "background:" + leanColor(p.lean) }), "“" + p.phrase + "”");
      })) : h("p", { class: "small muted", text: "No phrase stands out yet." }),
      c.overview ? h("p", { class: "overview", text: c.overview }) : null,
      c.trending_terms && c.trending_terms.length ? h("p", { class: "news", text: "In the news: " + c.trending_terms.join(" · ") }) : null);
  }

  function statusSection(idx) {
    var icons = { ok: "✓", partial: "!", error: "✕", skipped: "–" };
    var words = { ok: "Working", partial: "Partly working", error: "Not working", skipped: "Not set up" };
    var feeds = idx.feeds || [];
    var lastRun = (idx.runs || [])[(idx.runs || []).length - 1];
    var feedsOk = feeds.filter(function (f) { return f.ok; }).length;
    return h("details", { class: "section card pad" },
      h("summary", null, h("strong", { text: "Data sources" }), h("span", { class: "muted small", text: "  ·  " + (idx.sources || []).filter(function (x) { return x.status === "ok"; }).length + " sources working, " + feedsOk + "/" + feeds.length + " news feeds" })),
      h("div", { class: "status-list", style: "margin-top:12px" },
        (idx.sources || []).map(function (src) {
          return h("div", { class: "card status-item" },
            h("div", { class: "st" }, h("span", { class: "st-icon", "aria-hidden": "true", text: icons[src.status] || "?" }), (src.label || platformName(src.platform)) + " — " + (words[src.status] || src.status)),
            h("div", { class: "msg", text: (src.posts ? fmt(src.posts) + " comments last run. " : "") + (src.message || "") }));
        })),
      lastRun && lastRun.set_aside ? h("p", { class: "small muted", style: "margin-top:10px", text: "Last update: " + fmt(lastRun.collected) + " political comments read, " + fmt(lastRun.flagged) + " flagged, " + fmt(lastRun.set_aside) + " bot-like comments set aside as news relays (see How it works)." }) : null,
      h("p", { class: "small muted", style: "margin-top:10px", text: "News feeds used to detect trending topics: " + feeds.map(function (f) { return f.name + (f.ok ? "" : " (failed)"); }).join(", ") }));
  }

  async function viewTopic(slug) {
    var data = state.cats[slug];
    if (!data) { data = await getJSON("categories/" + encodeURIComponent(slug) + ".json"); state.cats[slug] = data; }
    var st = data.stats || {};
    var filters = { lean: "", platform: "", minScore: 0, q: "", phrase: "" };
    var FIRST = 10, shown = FIRST;    // the rest of the page comes after the comments

    var commentsBox = h("div", { class: "card" });
    var filterChip = h("span");
    function renderComments() {
      commentsBox.textContent = "";
      filterChip.textContent = "";
      if (filters.phrase) {
        filterChip.appendChild(h("span", { class: "active-filter" }, "Containing “" + filters.phrase + "”",
          h("button", { type: "button", "aria-label": "Clear phrase filter", text: "×", onclick: function () { filters.phrase = ""; shown = FIRST; renderComments(); } })));
      }
      var re = filters.phrase ? phraseRegex(filters.phrase) : null;
      var q = norm(filters.q.trim());
      var list = (data.comments || []).filter(function (c) {
        var lean = c.llm_lean || c.lean;
        if (filters.lean && lean !== filters.lean) return false;
        if (filters.platform && c.platform !== filters.platform) return false;
        if (c.score < filters.minScore) return false;
        if (re && !re.test(norm(c.text))) return false;
        if (q && norm(c.text).indexOf(q) < 0) return false;
        return true;
      });
      if (!list.length) { commentsBox.appendChild(h("div", { class: "empty-state", text: (data.comments || []).length ? "No comments match these filters." : "No flagged comments on this topic yet." })); return; }
      list.slice(0, shown).forEach(function (c) { commentsBox.appendChild(commentRow(c)); });
      if (list.length > shown) {
        commentsBox.appendChild(h("button", { class: "more", type: "button", text: "Show more (" + (list.length - shown) + " left)", onclick: function () { shown += 40; renderComments(); } }));
      }
    }
    function countPhrase(p) {
      var re = phraseRegex(p);
      return (data.comments || []).filter(function (c) { return re.test(norm(c.text)); }).length;
    }
    function setPhrase(p) {
      filters.phrase = p; shown = FIRST; renderComments();
      document.getElementById("comments").scrollIntoView({ behavior: "smooth", block: "start" });
    }

    var platforms = Object.keys(data.platforms_7d || {});
    var filterRow = h("div", { class: "filters" },
      h("input", { type: "search", placeholder: "Search comment text", "aria-label": "Search comment text", oninput: function (e) { filters.q = e.target.value; shown = FIRST; renderComments(); } }),
      h("select", { "aria-label": "Lean", onchange: function (e) { filters.lean = e.target.value; shown = FIRST; renderComments(); } },
        h("option", { value: "", text: "All leans" }), LEANS.map(function (l) { return h("option", { value: l, text: LEAN_LABEL[l] }); })),
      h("select", { "aria-label": "Platform", onchange: function (e) { filters.platform = e.target.value; shown = FIRST; renderComments(); } },
        h("option", { value: "", text: "All platforms" }), platforms.map(function (p) { return h("option", { value: p, text: platformName(p) }); })),
      h("select", { "aria-label": "Minimum score", onchange: function (e) { filters.minScore = Number(e.target.value); shown = FIRST; renderComments(); } },
        h("option", { value: "0", text: "All flagged" }), h("option", { value: String(state.index.settings.high_threshold || 70), text: "Highly bot-like only" })),
      filterChip);

    var page = h("div", null,
      h("a", { class: "back", href: "#/", text: "← All topics" }),
      h("div", { class: "page-head" },
        h("div", null, h("h1", { text: data.name }), h("p", { class: "lede", text: data.description })),
        updatedLine(state.index)),
      h("div", { class: "tiles" },
        tile("Flagged comments, past 2 days", fmt(st.flagged_2d), st.flagged_share_2d !== null && st.flagged_share_2d !== undefined ? pct(st.flagged_share_2d) + " of " + fmt(st.collected_2d) + " analysed" : fmt(st.collected_2d) + " analysed"),
        tile("Flagged comments, past 7 days", fmt(st.flagged_7d), fmt(st.high_7d) + " highly bot-like"),
        tile("Bot-like accounts, past 7 days", fmt(st.accounts_7d), "distinct accounts"),
        tile("Copied messages, past 7 days", fmt(st.campaigns_7d), "each posted by " + minAccounts() + "+ accounts")),
      h("div", { class: "section", id: "comments" },
        h("div", { class: "section-head" }, h("h2", { text: "Flagged comments" }),
          h("p", { text: "Newest first. Open “Why flagged” to see each signal. Click a phrase below to filter." })),
        filterRow, commentsBox),
      narrativesSection(data, setPhrase),
      phrasesSection(data, setPhrase, countPhrase),
      campaignsSection(data.campaigns || [], "Copied messages", false),
      h("div", { class: "section grid-2" },
        chartWithTable(data.daily || [], "Flagged comments per day", "Stacked by the lean of each comment's framing."),
        h("div", { class: "card pad" },
          h("h2", { text: "Lean, past 7 days" }),
          h("p", { class: "small muted", style: "margin:4px 0 12px", text: "Share of flagged comments by framing." }),
          segBar(data.lean_7d || {}, { tall: true }), h("div", { style: "margin:10px 0 18px" }, leanLegend()),
          tacticsBlock(data.tactics_7d || [], st.flagged_7d || 0))),
      newsSection(data));
    renderComments();
    return page;
  }

  function narrativesSection(data, setPhrase) {
    var n = data.narratives;
    if (!n || !n.narratives || !n.narratives.length) return null;
    return h("div", { class: "section card pad" },
      h("div", { class: "section-head" }, h("h2", { text: "Narratives being pushed" }),
        h("p", { text: "AI summary of " + fmt(n.comments_read) + " flagged comments · " + ago(n.generated_at) })),
      n.overview ? h("p", { style: "margin-bottom:6px", text: n.overview }) : null,
      n.narratives.map(function (x) {
        return h("div", { class: "narrative" },
          h("div", { class: "head" }, h("h3", { text: x.title }), leanChip(x.lean, true)),
          h("p", { text: x.summary }),
          x.apparent_goal ? h("p", { class: "goal" }, h("strong", { text: "Apparent goal: " }), x.apparent_goal) : null,
          x.key_phrases && x.key_phrases.length ? h("div", { class: "terms", style: "margin:8px 0 0" }, x.key_phrases.slice(0, 6).map(function (p) {
            return h("button", { type: "button", class: "chip", onclick: function () { setPhrase(p); }, text: "“" + p + "”" });
          })) : null);
      }),
      h("p", { class: "notice", style: "margin-top:10px", text: "Written by Claude from the flagged comments. It can be wrong; check the comments below. Goals describe what the messaging appears designed to do, not proven intent." }));
  }

  function tacticsBlock(tactics, total) {
    if (!tactics.length) return h("div", null, h("h3", { text: "Persuasion tactics" }), h("p", { class: "small muted", style: "margin-top:4px", text: "No known tactics matched in the past 7 days." }));
    var max = Math.max.apply(null, tactics.map(function (t) { return t.count; }));
    return h("div", null, h("h3", { text: "Persuasion tactics, past 7 days" }),
      h("p", { class: "small muted", style: "margin:2px 0 6px", text: "Comments matching each known pattern, and why it is used." }),
      tactics.map(function (t) {
        return h("div", { class: "tactic-row" },
          h("span", { class: "small", text: t.label }),
          h("span", { class: "bar", style: "width:" + Math.max(2, (t.count / max) * 100) + "%" }),
          h("span", { class: "small num", style: "text-align:right", text: fmt(t.count) }),
          h("span", { class: "motive", text: t.motive }));
      }));
  }

  var PHRASE_NOTE = "Used much more by accounts with bot-like signals than by everyone else on the same topic.";
  function minAccounts() { return (state.index && state.index.settings.coordination_min_accounts) || 3; }

  function phrasesTable(rows, onPick, showCats, count) {
    if (!rows.length) return h("div", { class: "empty-state", text: "No phrase stands out from normal use yet. Phrases appear once at least " + ((state.index.settings || {}).phrase_min_accounts || 3) + " accounts with bot-like signals use one far more than others do." });
    return h("div", { class: "table-wrap" }, h("table", null,
      h("thead", null, h("tr", null,
        h("th", { text: "Phrase" }), h("th", { text: "Lean" }), h("th", { class: "num", text: "Accounts", title: "Different accounts with bot-like signals using it" }),
        h("th", { class: "num", text: "Uses" }), h("th", { class: "num", text: "Over-use", title: "How many times more often these accounts use it than everyone else" }),
        h("th", { text: "Last 14 days" }), showCats ? h("th", { text: "Topics" }) : null)),
      h("tbody", null, rows.map(function (r) {
        var lift = r.lift === null || r.lift === undefined ? "not used by others" : r.lift + "×";
        var n = onPick ? count(r.phrase) : 0;
        return h("tr", null,
          h("td", { class: "phrase-cell" },
            n ? h("button", { type: "button", class: "phrase-btn", onclick: function () { onPick(r.phrase); }, title: "Show flagged comments with this phrase", text: "“" + r.phrase + "”" }) : h("span", { class: "phrase", text: "“" + r.phrase + "”" }),
            r.is_new ? h("span", { class: "badge-new", title: "First tracked " + dateLabel(r.tracked_since), text: "New" }) : null,
            n ? h("div", { class: "related", text: n + " flagged comment" + (n > 1 ? "s" : "") }) : null,
            r.related && r.related.length ? h("div", { class: "related", text: "Also: " + r.related.join(" · ") }) : null),
          h("td", null, leanChip(r.lean)),
          h("td", { class: "num", text: fmt(r.accounts) }),
          h("td", { class: "num", text: fmt(r.uses) }),
          h("td", { class: "num", text: lift }),
          h("td", null, sparkline(r.daily || [], 100, 24)),
          showCats ? h("td", { class: "small topics-cell" }, topicLinks(r.categories)) : null);
      }))));
  }

  function topicLinks(slugs) {
    return (slugs || []).map(function (c, i) {
      var cat = (state.index.categories || []).filter(function (x) { return x.slug === c; })[0];
      return [i ? ", " : "", h("a", { href: "#/topic/" + encodeURIComponent(c), text: cat ? cat.name : c })];
    });
  }

  function phrasesSection(data, setPhrase, count) {
    var win = (data.phrases["2d"] || []).length ? "2d" : "7d";
    var box = h("div");
    var b2 = h("button", { type: "button", text: "Past 2 days" });
    var b7 = h("button", { type: "button", text: "Past 7 days" });
    function render() {
      box.textContent = "";
      box.appendChild(phrasesTable(data.phrases[win] || [], setPhrase, false, count));
      b2.setAttribute("aria-pressed", String(win === "2d"));
      b7.setAttribute("aria-pressed", String(win === "7d"));
    }
    b2.onclick = function () { win = "2d"; render(); };
    b7.onclick = function () { win = "7d"; render(); };
    render();
    return h("div", { class: "section card pad" },
      h("div", { class: "section-head" },
        h("div", null, h("h2", { text: "Phrases being pushed" }), h("p", { text: PHRASE_NOTE })),
        h("div", { class: "seg-control" }, b2, b7)),
      box);
  }

  function campaignsSection(list, title, showCats) {
    return h("div", { class: "section card pad" },
      h("div", { class: "section-head" }, h("div", null, h("h2", { text: title }),
        h("p", { text: "The same message from at least " + minAccounts() + " accounts in the past 7 days. Real people organise too, so check how many of the accounts look bot-like." }))),
      list.length ? list.map(function (c) {
        return h("div", { class: "cluster" },
          h("blockquote", { text: "“" + c.text + "”" }),
          h("div", { class: "meta" },
            h("strong", { style: "color:var(--ink)", text: fmt(c.accounts) + " accounts" }),
            h("span", { text: c.suspicious ? fmt(c.suspicious) + " look bot-like" : "none look bot-like" }),
            c.automated ? h("span", { text: fmt(c.automated) + " say they are automated" }) : null,
            leanChip(c.lean),
            h("span", { text: Object.keys(c.platforms || {}).map(platformName).join(", ") }),
            h("span", { text: dateLabel(c.first_seen, true) + " – " + dateLabel(c.last_seen, true) }),
            (c.tactics || []).map(function (t) { return h("span", { class: "chip tactic", text: tacticLabel(t) }); })),
          showCats && c.categories.length ? h("div", { class: "meta", style: "margin-top:4px" }, h("span", null, "Topics: ", topicLinks(c.categories))) : null,
          c.links && c.links.length ? h("div", { class: "meta links", style: "margin-top:4px" }, "Examples: ",
            c.links.map(function (u, i) { return h("a", { href: u, target: "_blank", rel: "noopener noreferrer nofollow", text: "#" + (i + 1) }); })) : null);
      }) : h("p", { class: "small muted", text: "No message was posted by enough different accounts in the past 7 days." }));
  }

  function newsSection(data) {
    var heads = data.headlines || [];
    var terms = data.trending_terms || [];
    if (!heads.length && !terms.length) return null;
    return h("details", { class: "section card pad" },
      h("summary", null, h("strong", { text: "Background: today's news headlines" }), h("span", { class: "muted small", text: "  ·  from news outlets, not flagged comments" })),
      h("p", { class: "small muted", style: "margin:10px 0", text: "What outlets across the spectrum are reporting. The site uses these to know which subjects to look for in comment sections." }),
      terms.length ? h("div", { class: "terms" }, terms.map(function (t) { return h("span", { class: "chip", title: t.outlets + " outlets", text: t.term }); })) : null,
      h("ul", { class: "headlines" }, heads.map(function (x) {
        return h("li", null, x.link ? h("a", { href: x.link, target: "_blank", rel: "noopener noreferrer", text: x.title }) : h("span", { text: x.title }),
          h("div", { class: "meta", text: x.outlet + (x.published ? " · " + ago(x.published) : "") }));
      })));
  }

  // What the comment was written under: a post, or a forum thread, story or video.
  function contextLine(c) {
    var ctx = c.context || "";
    if (!ctx || ctx === "post" || ctx === "Demo data") return null;
    if (ctx === "reply") return h("div", { class: "ctx", text: "In reply to a post" });
    var post = ctx.indexOf("Reply to: ") === 0;
    return h("div", { class: "ctx" }, post ? "In reply to: " : "Comment on: ", h("q", { text: post ? ctx.slice(10) : ctx }));
  }

  function commentRow(c, showTopics) {
    var high = c.score >= (state.index.settings.high_threshold || 70);
    var lean = c.llm_lean || c.lean;
    var a = c.account || {};
    var facts = [];
    if (a.age_days !== null && a.age_days !== undefined) facts.push("account " + (a.age_days < 1 ? "<1" : Math.round(a.age_days)) + " days old");
    if (a.posts_per_day !== null && a.posts_per_day !== undefined) facts.push(fmt(Math.round(a.posts_per_day)) + " posts/day");
    if (a.followers !== null && a.followers !== undefined) facts.push(fmt(a.followers) + " followers");
    return h("article", { class: "comment" },
      h("div", { class: "top" },
        h("span", { class: "score " + (high ? "high" : "mid"), title: "Bot-likeness score out of 100", text: c.score }),
        h("span", { text: high ? "Highly bot-like" : "Bot-like" }),
        h("span", { text: "·" }), h("span", { text: platformName(c.platform) }),
        h("span", { text: "·" }), h("time", { datetime: c.created_at, title: c.created_at, text: ago(c.created_at) }),
        h("span", { text: "·" }), h("span", { text: "Account " + (a.ref || "?").slice(0, 6) }),
        c.url ? [h("span", { text: "·" }), h("a", { href: c.url, target: "_blank", rel: "noopener noreferrer nofollow", text: "View original" })] : null),
      contextLine(c),
      h("p", { class: "text", text: c.text }),
      h("div", { class: "tags" },
        leanChip(lean, !!c.llm_lean, c.lean_terms && c.lean_terms.length ? "Matched: " + c.lean_terms.join(", ") : LEAN_LONG[lean]),
        c.repeats > 1 ? h("span", { class: "chip", text: "Posted " + c.repeats + " times by this account" }) : null,
        c.cluster_accounts > 1 ? h("span", { class: "chip", text: "Same text from " + c.cluster_accounts + " accounts" }) : null,
        (c.tactics || []).map(function (t) { return h("span", { class: "chip tactic", title: (state.index.tactics[t] || {}).motive || "", text: tacticLabel(t) }); })),
      h("details", null, h("summary", { text: "Why flagged" + (facts.length ? " · " + facts.join(", ") : "") }),
        h("ul", null, (c.reasons || []).map(function (r) { return h("li", null, r.label + " ", h("span", { class: "muted", text: "(" + (r.points > 0 ? "+" : "−") + Math.abs(r.points) + ")" })); }))),
      showTopics && c.categories && c.categories.length ? h("div", { class: "small muted", style: "margin-top:6px" }, "Topics: ", topicLinks(c.categories)) : null);
  }

  async function viewPhrases() {
    if (!state.phrases) state.phrases = await getJSON("phrases.json");
    var rows = state.phrases.phrases || [];
    var box = h("div");
    var q = "";
    function render() {
      box.textContent = "";
      var f = q ? rows.filter(function (r) { return norm(r.phrase).indexOf(q) >= 0 || (r.related || []).some(function (x) { return norm(x).indexOf(q) >= 0; }); }) : rows;
      box.appendChild(phrasesTable(f, null, true));
    }
    render();
    return h("div", null,
      h("div", { class: "page-head" },
        h("div", null, h("h1", { text: "Phrases across all topics" }),
          h("p", { class: "lede", text: PHRASE_NOTE + " Past 7 days, all topics. Open a topic to see the comments behind a phrase." })),
        updatedLine(state.index)),
      h("div", { class: "filters" }, h("input", { type: "search", placeholder: "Search phrases", "aria-label": "Search phrases", oninput: function (e) { q = norm(e.target.value.trim()); render(); } })),
      h("div", { class: "card pad" }, box));
  }

  function viewAbout() {
    var set = state.index ? state.index.settings : { flag_threshold: 50, high_threshold: 70, retention_days: 14, coordination_min_accounts: 3, signal_threshold: 30 };
    var w = set.weights || {};
    var rows = [
      ["Account is under 30 days old", "new_account_30d"], ["Account is 30 to 90 days old", "new_account_90d"],
      ["Averages more than 144 posts a day", "very_high_volume"], ["Averages 72 to 144 posts a day", "high_volume"],
      ["Follows 500+ accounts but has under 5% as many followers", "follow_ratio"],
      ["No profile picture", "no_avatar"], ["Empty profile description", "no_bio"],
      ["Username looks auto-generated (e.g. a name plus 6+ digits)", "generated_handle"],
      ["Account says it is automated", "declared_bot"],
      ["Same message from " + set.coordination_min_accounts + " to 9 accounts on one platform", "coordinated"],
      ["Same message from 10+ accounts on one platform", "coordinated_large"],
      ["Same account pastes near-identical text: 3 to 5 comments", "copy_paste"],
      ["Same account pastes near-identical text: 6 to 9 comments", "copy_paste_many"],
      ["Same account pastes near-identical text: 10 or more comments", "copy_paste_flood"],
      ["12+ comments from one account within 6 hours in our sample", "burst"],
      ["5 or more hashtags in one post", "hashtag_stuffing"],
      ["Each known persuasion tactic, up to 2", "tactic"],
      ["Negative comment karma (Reddit)", "negative_karma"],
      ["5,000+ followers and at least 180 days old", "established"],
    ].filter(function (r) { return w[r[1]]; }).map(function (r) { return [r[0], (w[r[1]] > 0 ? "+" : "−") + Math.abs(w[r[1]])]; });
    return h("div", { class: "prose" },
      h("h1", { text: "How it works" }),
      h("p", { class: "lede muted", style: "margin-top:6px", text: "Polibot runs on its own every few hours. Nobody picks the comments by hand." }),
      h("h2", { text: "1. Find what's in the news" }),
      h("p", { text: "It reads political news feeds from outlets across the spectrum and picks out terms that at least two different outlets are using. Those terms are added to each topic's searches, so the site follows the news without anyone updating it." }),
      h("h2", { text: "2. Collect comments" }),
      h("p", { text: "It looks for political posts that people are replying to, opens them and reads the comments underneath. It does this on Bluesky (from searches and the public live stream), Mastodon and Nostr (an open network with no owner), and reads every new comment on Lemmy (a network of forums) and Hacker News. Reddit, YouTube and X are added when the site owner has API keys for them. Everything is read through interfaces the networks offer for this, and only public content is read." }),
      h("p", { text: "Only comments count: replies to someone else, and comments on a story, thread or video. Standalone posts, which is where the headlines and news feeds are, are used to find political conversations and then dropped. So are people adding to their own thread." }),
      h("h2", { text: "3. Score how bot-like each comment is" }),
      h("p", { text: "Each comment gets points for the signals below. A comment is flagged at " + set.flag_threshold + " points and called highly bot-like at " + set.high_threshold + ". No single signal is enough, except pasting the same text 10 or more times; otherwise a comment needs several." }),
      h("table", null, h("thead", null, h("tr", null, h("th", { text: "Signal" }), h("th", { class: "num", text: "Points" }))),
        h("tbody", null, rows.map(function (r) { return h("tr", null, h("td", { text: r[0] }), h("td", { class: "num", text: r[1] })); }))),
      h("p", { text: "Only political comments are kept. A post or comment counts as political if it has a specific topic keyword, or an everyday one (court, border, prices…) backed by a second keyword, a political word like “Congress”, or political framing. A reply under a political post counts too, whatever it says, because “lock him up” only makes sense with the post above it. Comments not in English are dropped." }),
      h("p", { text: "Most accounts that score as bots only relay the news: headline bots, RSS mirrors, bill trackers. Their comments are counted but not shown unless they push a message, meaning a persuasion tactic or two different loaded terms. Comments that just repeat the headline of the page they link to are treated the same way, whoever posts them." }),
      h("h2", { text: "4. Find copied messages and pushed phrases" }),
      h("p", { text: "A copied message is the same text from at least " + set.coordination_min_accounts + " accounts on one platform within three days. Shared headlines don't count, and neither do items that only news feeds carry or one person posting to several networks. Real people also copy messages, for petitions or call-your-senator drives, so each one shows how many of its accounts look bot-like." }),
      h("p", { text: "A pushed phrase is one that accounts with bot-like signals (" + set.signal_threshold + "+ points, news relays excluded) use much more than everyone else on the same topic, by a margin unlikely to be chance. The comparison allows for each network having its own vocabulary. Names on their own, like “White House”, are left out. That bar is lower than the one for flagging a comment, because it compares groups and says nothing about any single account. A few phrases will still be coincidences." }),
      h("h2", { text: "5. Label the lean and tactic" }),
      h("p", { text: "The lean label describes the framing of a comment — the loaded terms it uses, or which side's politicians it attacks — using public word lists for each side. It does not say who wrote it: bots often pose as the other side, and terms get used ironically. “Other” covers disengagement messages (“both parties are the same, don't vote”) and phrasing typical of foreign state media. Tactics (identity claims, discouraging voting, dehumanizing language, conspiracy framing, and more) come from patterns documented in research on influence operations; each one shows why it is used." }),
      h("p", { text: "If the site owner has added a Claude API key, Claude also reads each busy topic's flagged comments once a day, summarises the narratives and their apparent goals, and labels each comment's lean. Those labels are marked “AI”." }),
      h("h2", { text: "Limits — please read" }),
      h("ul", null,
        h("li", { text: "A flag means “behaves like a bot”, not “is a bot”. New, enthusiastic or very active real people can be flagged. Sophisticated bots that look human will be missed." }),
        h("li", { text: "This is a sample of what is posted on these networks, not everything. Facebook, Instagram, TikTok and Truth Social offer no open way to read them, so they are not covered. Counts show relative activity, not totals." }),
        h("li", { text: "Platforms differ in what they reveal about accounts, so scores are most informative within a platform. Nostr has no sign-up dates or follower counts, and Hacker News has no profile pictures or follower counts." }),
        h("li", { text: "Word lists and patterns are English and U.S.-focused." })),
      h("h2", { text: "Privacy" }),
      h("p", { text: "Usernames are not shown: each account appears as a short code, and @mentions inside comments are masked. Each shown comment does link to the original so anyone can check it in context, and that link leads to the account that posted it (on Mastodon the address itself contains the username). Each comment is shown with the first words of the post it answers, also without a name. For comments that aren't shown, only phrase counts and one-way codes are kept, not the text, the author or the address. Shown comments are removed after " + set.retention_days + " days." }),
      h("h2", { text: "Code" }),
      h("p", null, "Everything — the word lists, weights and topics — is in plain configuration files in the project's ", h("code", { text: "config/" }), " folder and can be adjusted."));
  }

  function viewEmpty(err) {
    return h("div", { class: "card pad", style: "max-width:640px;margin:40px auto" },
      h("h1", { text: "No data yet" }),
      h("p", { style: "margin-top:10px", text: "The first update hasn't finished yet. Updates run every few hours; this page fills in automatically after the first one." }),
      err ? h("p", { class: "small muted", style: "margin-top:10px", text: "Details: " + err }) : null);
  }

  // ---------- routing ----------
  async function route() {
    var hash = location.hash || "#/";
    var parts = hash.replace(/^#\/?/, "").split("/");
    var page = parts[0] || "home";
    document.querySelectorAll("[data-nav]").forEach(function (a) {
      var active = a.getAttribute("data-nav") === (page === "topic" ? "home" : page);
      if (active) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
    });
    hideTip();
    var view;
    try {
      if (page === "about") view = viewAbout();
      else if (!state.index) view = viewEmpty();
      else if (page === "topic" && parts[1]) view = await viewTopic(decodeURIComponent(parts[1]));
      else if (page === "phrases") view = await viewPhrases();
      else view = viewHome();
    } catch (e) {
      view = viewEmpty(String(e && e.message || e));
    }
    main.textContent = "";
    main.appendChild(view);
    var title = page === "topic" && state.cats[decodeURIComponent(parts[1] || "")] ? state.cats[decodeURIComponent(parts[1])].name + " — Polibot" : "Polibot — what political bots are saying right now";
    document.title = title;
  }

  async function loadIndex() {
    try {
      var idx = await getJSON("index.json");
      var changed = idx.generated_at !== state.lastGenerated;
      state.index = idx;
      state.lastGenerated = idx.generated_at;
      document.getElementById("demo-banner").hidden = !idx.demo;
      if (changed) { state.cats = {}; state.phrases = null; }
      return changed;
    } catch (e) {
      return false;
    }
  }

  document.getElementById("theme-toggle").addEventListener("click", function () {
    var root = document.documentElement;
    var dark = root.dataset.theme ? root.dataset.theme === "dark" : window.matchMedia("(prefers-color-scheme: dark)").matches;
    root.dataset.theme = dark ? "light" : "dark";
    try { localStorage.setItem("polibot-theme", root.dataset.theme); } catch (e) {}
  });
  window.addEventListener("hashchange", function () { route().then(function () { if (!/^#\/topic/.test(location.hash)) window.scrollTo(0, 0); }); });
  document.addEventListener("scroll", hideTip, { passive: true });

  loadIndex().then(route);
  // Pick up new data while the page is open, without disturbing someone mid-read.
  setInterval(function () {
    if (document.hidden) return;
    loadIndex().then(function (changed) {
      if (changed && !/^#\/topic/.test(location.hash)) route();
    });
  }, REFRESH_MS);
})();

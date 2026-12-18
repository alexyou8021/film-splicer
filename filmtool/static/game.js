"use strict";
// Game page: points, suggestions to accept or dismiss, and a timeline.
// Helpers ($, api, el, url, mins) are in common.js.

const gameId = Number(new URLSearchParams(location.search).get("id"));
const video = $("video");
let data = null;
let activity = null;    // from /activity: smoothed score per second and the quiet/busy levels
let ratings = null;     // from /ratings: per second motion, speed and counts, team colors, accuracy
let pollTimer = null;

const TYPE = { goal: "Goal", turnover: "Turnover", pull: "Pull" };
const COLOR = { goal: "#c0392b", turnover: "#2563a8", pull: "#8e44ad" };
const TEAM = { us: "Us", them: "Them" };

function message(kind, text, ...extra) {
  $("message").replaceChildren(text ? el("div", { class: "notice " + kind }, text, ...extra) : "");
}
window.addEventListener("filmtool:unauthorized", () =>
  message("err", "This server needs an access token. ", el("a", { href: "index.html" }, "Enter it on the main page.")));

let wasAnalyzing = false;
async function load() {
  if (!gameId) return message("err", "No game chosen. ", el("a", { href: "index.html" }, "Back to all games."));
  data = await api("GET", `/api/games/${gameId}`);
  if (!video.src && data.game.video_url) video.src = url(data.game.video_url);
  document.title = data.game.name + " · filmtool";
  $("gameTitle").textContent = data.game.name;
  render();
  $("reanalyze").textContent = data.analyzed ? "Analyze again" : "Analyze";
  $("reanalyze").disabled = data.analyzing;
  if (wasAnalyzing && !data.analyzing) { loadActivity(); resetBoxes(); }   // just finished: fetch the final results
  wasAnalyzing = data.analyzing;
  if (data.analyzing) {
    const a = data.game.analysis || {};
    const pct = a.progress ? ` ${Math.round(a.progress * 100)}%` : "";
    message("warn", a.stage === "finding players"
      ? `Points found. Finding players…${pct} (the slow part: on a small server, a long game takes hours). This page updates as it goes.`
      : `Finding points…${pct} this page updates when it's done.`);
    clearTimeout(pollTimer);
    pollTimer = setTimeout(async () => { await loadActivity(); load(); }, 2000);
  } else if (data.players_error) {
    message("err", data.players_error + " The points and activity are still fine.");
  } else if (/^(Finding|Points found)/.test($("message").textContent)) {
    message("", "");
  }
}
async function loadActivity() {
  try { activity = await api("GET", `/api/games/${gameId}/activity`); } catch (e) { activity = null; }
  try {
    const r = await api("GET", `/api/games/${gameId}/ratings`);
    ratings = r.far_speed_5s && r.far_speed_5s.length ? r : null;
    if (r.far_active) FAR_ON = r.far_active;
  } catch (e) { ratings = null; }
  draw();
}

// ---------- rendering ----------
function render() {
  const pts = data.points;
  const last = pts[pts.length - 1];
  $("score").textContent = last && (last.score_us || last.score_them) ? `Us ${last.score_us} – ${last.score_them} Them` : "";
  $("firstLine").value = pts[0] && pts[0].line && !pts[0].line_inferred ? pts[0].line : "";
  $("firstLine").disabled = !pts.length;
  $("lineHint").hidden = !!(pts[0] && pts[0].line);

  if (!pts.length) {
    $("points").replaceChildren(el("p", { class: "muted" },
      data.analyzing ? "Working on it…"
        : data.analyzed ? "No points were found. Try “Analyze again”, or mark points by hand."
        : "This game hasn't been analyzed yet. Press “Analyze” to find the points."));
    draw();
    return;
  }
  const byPoint = {};
  for (const s of data.suggestions) (byPoint[s.point_id] ||= []).push(s);

  $("points").replaceChildren(...pts.map((p, i) => {
    const sugs = (byPoint[p.id] || []).filter((s) => s.status !== "dismissed");
    const goal = sugs.find((s) => s.type === "goal");
    const outcome = goal && goal.detail.outcome;
    const lineSel = el("select", { "aria-label": `Our line in point ${i + 1}` },
      el("option", { value: "" }, p.line_inferred ? `${p.line} (from last point)` : "Line?"),
      el("option", { value: "O" }, "O"), el("option", { value: "D" }, "D"));
    lineSel.value = p.line_inferred ? "" : (p.line || "");
    lineSel.addEventListener("change", () => act(() => api("PATCH", `/api/points/${p.id}`, { line: lineSel.value })));

    return el("li", { class: "point" },
      el("div", { class: "point-head" },
        el("button", { class: "linklike", onclick: () => seek(p.start) }, `Point ${i + 1}`),
        el("span", { class: "muted" }, `${mins(p.start)}–${mins(p.end)}`),
        lineSel,
        outcome ? el("span", { class: "pill " + outcome, title: outcome === "hold" ? "offense scored" : "defense scored" }, outcome) : null,
        p.scorer ? el("span", {}, `${TEAM[p.scorer]} scored`) : null,
        el("span", { class: "grow" }),
        el("span", { class: "muted" }, `${p.score_us}–${p.score_them}`)),
      sugs.length ? el("ul", { class: "sugs" }, ...sugs.map(renderSuggestion)) : null);
  }));
  draw();
}

function renderSuggestion(s) {
  const accepted = s.status === "accepted";
  let what = TYPE[s.type];
  if (s.type === "goal") what += s.team ? ` by ${TEAM[s.team]}` : " (set our line to see who)";
  if (s.type === "turnover") what += s.team ? `: ${TEAM[s.team]} gave it up` : "";
  if (s.type === "pull") what += ": start the point here";
  const conf = s.confidence >= 0.75 ? "likely" : s.confidence >= 0.4 ? "maybe" : "unsure";

  const controls = [];
  if (accepted) {
    controls.push(el("span", { class: "done" }, "✓ Accepted"),
      el("button", { onclick: () => act(() => api("POST", `/api/suggestions/${s.id}/reopen`)) }, "Undo"));
  } else {
    let typeSel = null, teamSel = null;
    if (s.type === "turnover") {
      typeSel = el("select", { "aria-label": "Turnover type" },
        ...["throwaway", "drop", "stall", "block"].map((t) => el("option", { value: t }, t[0].toUpperCase() + t.slice(1))));
      controls.push(typeSel);
    }
    if (s.type !== "pull" && !s.team) {
      teamSel = el("select", { "aria-label": "Team" }, el("option", { value: "" }, "Team?"),
        el("option", { value: "us" }, "Us"), el("option", { value: "them" }, "Them"));
      controls.push(teamSel);
    }
    controls.push(
      el("button", { class: "primary", onclick: () => {
        const body = {};
        if (typeSel) body.event_type = typeSel.value;
        if (teamSel) {
          if (!teamSel.value) return message("err", "Choose a team first, or set our line in point 1.");
          body.team = teamSel.value;
        }
        act(() => api("POST", `/api/suggestions/${s.id}/accept`, body));
      } }, "Accept"),
      el("button", { onclick: () => act(() => api("POST", `/api/suggestions/${s.id}/dismiss`)) }, "Dismiss"));
  }
  return el("li", { class: "sug" + (accepted ? " accepted" : "") },
    el("i", { class: "dot", style: `background:${COLOR[s.type]}` }),
    el("button", { class: "linklike", onclick: () => seek(s.t - 5) }, mins(s.t)),
    el("span", { class: "grow" }, what, " ", el("span", { class: "muted small" }, conf)),
    ...controls);
}

async function act(fn) {
  try { await fn(); message("", ""); await load(); await loadActivity(); } catch (e) { message("err", e.message); }
}
function seek(t) { video.currentTime = Math.max(0, t); video.play().catch(() => {}); }

// ---------- metrics ----------
// Four panels, each with its own chart, its value at the playhead, and a note. Each one is
// shown (or turned off) on its own, and says so when it hasn't been measured.
const FAR_MAX = 2;
let FAR_ON = 0.7;       // replaced by the server's threshold
const SHOWN_KEY = "filmtool.metrics";
const shown = Object.assign({ activity: true, speed: true, motion: true, count: true },
  JSON.parse(localStorage.getItem(SHOWN_KEY) || "{}"));

function rgb(c, fallback) { return c ? `rgb(${c[0]},${c[1]},${c[2]})` : fallback; }
// lines use fixed, easy-to-tell-apart colors; the team's jersey color is shown as a chip by its name
function teamColor(k) { return k === "A" ? "#2f6fd6" : "#e07b22"; }
function jersey(k) {
  const c = ratings && ratings.teams && ratings.teams[k];
  return c ? el("i", { class: "sw jersey", title: "jersey color", style: `background:${rgb(c)}` }) : "";
}
const fmt2 = (v) => (v === null || v === undefined ? "–" : v.toFixed(2));
const fmt0 = (v) => (v === null || v === undefined ? "–" : String(Math.round(v)));
const swatch = (c) => el("i", { class: "sw", style: `background:${c}` });
const playersMissing = () => {
  const a = (data && data.game.analysis) || null;
  if (a && a.stage === "finding players")
    return `Finding players… ${Math.round((a.progress || 0) * 100)}%. Shown here when it's done.`;
  if (a) return "Measured after the points are found.";
  return data && data.analyzed ? "Not measured yet. Press “Analyze again”: it finds the players too."
    : "Not measured yet. Press Analyze.";
};

function activityLevels() {
  const xs = (activity && activity.smoothed) || [];
  const lv = (activity && activity.levels) || {};
  const span = (lv.active - lv.quiet) || 1;
  return xs.map((v) => (v === null ? null : (v - (lv.quiet || 0)) / span));
}

const METRICS = {
  activity: {
    title: "Activity",
    ready: () => activityLevels().length > 0,
    missing: () => "Not measured yet. Press Analyze.",
    chart: () => ({ max: 1.5, areas: [{ ys: activityLevels(), color: "#c9d2cc" }], guides: [1] }),
    now: (i) => {
      const v = activityLevels()[i], lv = activity.levels || {}, raw = (activity.smoothed || [])[i];
      const label = raw === undefined || raw === null ? "" : raw >= lv.enter ? "busy" : raw >= lv.exit ? "in between" : "quiet";
      return [fmt2(v), label ? ` (${label})` : ""];
    },
    note: () => "Movement in the picture. 0 = this video's typical quiet level, 1 = its typical busy level (dashed).",
  },
  speed: {
    title: "Speed of far players",
    ready: () => !!ratings,
    missing: playersMissing,
    chart: () => ({ max: FAR_MAX, areas: [{ ys: ratings.far_speed_5s, color: "#8fd1a8" }], guides: [FAR_ON], band: FAR_ON }),
    now: (i) => {
      const v = ratings.far_speed_5s[i];
      return [fmt2(v), " body heights/s", v === null || v === undefined ? " (can't tell)" : v > FAR_ON ? " (play on)" : " (calm)"];
    },
    note: () => accuracyText(),
  },
  motion: {
    title: "Motion",
    ready: () => !!ratings,
    missing: playersMissing,
    chart: () => ({ max: 1, lines: [{ ys: ratings.A_motion, color: teamColor("A") }, { ys: ratings.B_motion, color: teamColor("B") }] }),
    now: (i) => [swatch(teamColor("A")), "A", jersey("A"), ` ${fmt2(ratings.A_motion[i])}`, "  ", swatch(teamColor("B")), "B", jersey("B"), ` ${fmt2(ratings.B_motion[i])}`],
    note: () => "Share of each team's players on the field who are moving (faster than a brisk walk), 0 to 1, "
      + "out of those near enough to tell.",
  },
  count: {
    title: "Player count",
    ready: () => !!ratings,
    missing: playersMissing,
    chart: () => {
      const A = countSeries("A"), B = countSeries("B");
      const top = Math.max(9, ...A.filter((v) => v !== null), ...B.filter((v) => v !== null)) + 1;
      return { max: top, lines: [{ ys: A, color: teamColor("A") }, { ys: B, color: teamColor("B") }],
               guides: [7], flags: ratings.crowd || [] };
    },
    now: (i) => {
      const over = (ratings.crowd || [])[i] === 1;
      return [swatch(teamColor("A")), "A", jersey("A"), ` ${fmt0(countSeries("A")[i])}`, "  ",
              swatch(teamColor("B")), "B", jersey("B"), ` ${fmt0(countSeries("B")[i])}`,
              over ? el("span", { class: "flag" }, " over 7: might be stopped") : ""];
    },
    note: () => crowdText(),
  },
};

// on-field players of a team, before the 7-a-side cap (older results only have the capped count)
function countSeries(k) { return ratings[k + "_all"] && ratings[k + "_all"].length ? ratings[k + "_all"] : ratings[k]; }

function crowdText() {
  const what = "Players of each team on the field in view; the camera rarely sees everyone. "
    + "More than 7 of a team (dashed line) for a few seconds is shaded red: a crowd walking on after a score, "
    + "a huddle or a timeout, so play might be stopped. A hint, not an answer: people standing loosely at the field's edge "
    + "can count too (rows of them along a sideline don't). ";
  if (!ratings.crowd || !ratings.crowd.length)
    return what + `This game was measured before counts could go over 7: run the players step again to see it.`;
  const a = ratings.accuracy;
  if (!a || !a.points) return what + "Mark or detect points to see how often the hint is right.";
  if (!a.crowd_seconds) return what + "It never fired on this game.";
  return what + `On this game it fired for ${a.crowd_seconds} s; ${a.crowd_outside}% of that was outside points `
    + "(right), the rest during points.";
}

function accuracyText() {
  const a = ratings && ratings.accuracy;
  const what = `Body heights per second of the 3 fastest far players, 5 s median; over ${FAR_ON} (dashed) = play on. `;
  if (!a || !a.points) return what + "Accuracy: mark or detect points to compare against.";
  const p = (v) => (v === null ? "–" : v + "%");
  return what + `Accuracy against this game's ${a.points} points: inside points ${p(a.in_points_right)} called play on, `
    + `outside ${p(a.outside_right)} called calm, ${p(a.unmeasured)} unmeasured (3 s around each start and end left out).`;
}

// build the panels once
const panels = {};
for (const [key, m] of Object.entries(METRICS)) {
  const cv = el("canvas", { class: "metric-chart", role: "img", "aria-label": m.title + " over the game. Click to jump." });
  const now = el("span", { class: "metric-now" });
  const note = el("p", { class: "metric-note small muted" });
  const box = el("div", { class: "metric" }, el("div", { class: "metric-head" }, el("strong", {}, m.title), now), cv, note);
  cv.addEventListener("click", (e) => {
    const r = cv.getBoundingClientRect();
    seek(((e.clientX - r.left) / r.width) * (video.duration || data.game.duration));
  });
  panels[key] = { box, cv, now, note };
  $("metrics").append(box);
}
for (const cb of document.querySelectorAll(".metric-toggles input")) {
  cb.checked = shown[cb.dataset.metric] !== false;
  cb.addEventListener("change", () => {
    shown[cb.dataset.metric] = cb.checked;
    localStorage.setItem(SHOWN_KEY, JSON.stringify(shown));
    draw();
  });
}

let queued = false;
function draw() {
  if (queued) return;
  queued = true;
  requestAnimationFrame(() => { queued = false; drawNow(); });
}
function drawNow() {
  const dur = video.duration || (data && data.game.duration) || 1;
  const i = Math.floor(video.currentTime || 0);
  for (const [key, m] of Object.entries(METRICS)) {
    const p = panels[key];
    p.box.hidden = !shown[key];
    if (!shown[key]) continue;
    const ready = m.ready();
    p.cv.hidden = !ready;
    if (!ready) {
      p.now.replaceChildren();
      p.note.textContent = m.missing();
      continue;
    }
    drawChart(p.cv, m.chart(), dur);
    p.now.replaceChildren(` at ${mins(i)}: `, ...m.now(i));
    p.note.textContent = m.note();
  }
}

// areas: filled step areas; lines: step lines (with a dark underlay so light jersey colors show);
// guides: dashed horizontal lines; band: light background where the first area is above it.
// Gaps (null) are left empty.
function drawChart(c, spec, dur) {
  const dpr = window.devicePixelRatio || 1, w = c.clientWidth, h = c.clientHeight;
  c.width = w * dpr; c.height = h * dpr;
  const ctx = c.getContext("2d");
  ctx.scale(dpr, dpr);
  const x = (t) => (t / dur) * w, top = 3, base = h - 2;
  const y = (v) => base - Math.max(0, Math.min(1, v / spec.max)) * (base - top);
  if (spec.flags) {
    ctx.fillStyle = "#fbe3e0";
    spec.flags.forEach((v, i) => { if (v === 1) ctx.fillRect(x(i), top, x(i + 1) - x(i) + 0.5, base - top); });
  }
  if (spec.band !== undefined && spec.areas) {
    ctx.fillStyle = "#eef8f1";
    spec.areas[0].ys.forEach((v, i) => { if (v !== null && v > spec.band) ctx.fillRect(x(i), top, x(i + 1) - x(i) + 0.5, base - top); });
  }
  for (const a of spec.areas || []) {
    ctx.fillStyle = a.color; ctx.strokeStyle = "rgba(0,0,0,.35)"; ctx.lineWidth = 1;
    let run = [];
    const flush = () => {
      if (!run.length) return;
      ctx.beginPath(); ctx.moveTo(x(run[0][0]), base);
      for (const [i, v] of run) { ctx.lineTo(x(i), y(v)); ctx.lineTo(x(i + 1), y(v)); }
      ctx.lineTo(x(run[run.length - 1][0] + 1), base); ctx.closePath(); ctx.fill(); ctx.stroke();
      run = [];
    };
    a.ys.forEach((v, i) => (v === null || v === undefined ? flush() : run.push([i, v])));
    flush();
  }
  for (const l of spec.lines || []) {
    for (const [color, width] of [[l.color, 2]]) {
      ctx.strokeStyle = color; ctx.lineWidth = width; ctx.beginPath();
      let pen = false;
      l.ys.forEach((v, i) => {
        if (v === null || v === undefined) { pen = false; return; }
        if (!pen) { ctx.moveTo(x(i), y(v)); pen = true; } else ctx.lineTo(x(i), y(v));
        ctx.lineTo(x(i + 1), y(v));
      });
      ctx.stroke();
    }
  }
  ctx.setLineDash([4, 3]); ctx.strokeStyle = "#666"; ctx.lineWidth = 1;
  for (const g of spec.guides || []) { ctx.beginPath(); ctx.moveTo(0, y(g)); ctx.lineTo(w, y(g)); ctx.stroke(); }
  ctx.setLineDash([]);
  ctx.fillStyle = "#111";
  ctx.fillRect(x(video.currentTime || 0) - 1, 0, 2, h);
}
video.addEventListener("timeupdate", draw);
video.addEventListener("loadedmetadata", draw);
window.addEventListener("resize", draw);

// ---------- controls ----------
$("firstLine").addEventListener("change", () => {
  const p = data.points[0];
  if (p) act(() => api("PATCH", `/api/points/${p.id}`, { line: $("firstLine").value }));
});
$("reanalyze").addEventListener("click", () => act(async () => {
  await api("POST", `/api/games/${gameId}/analyze`);
}));

load().then(loadActivity).catch((e) => message("err", e.message));

// ---------- player boxes over the video ----------
// Drawn from the players results (about 2 samples a second), moved smoothly between samples by
// following each person's track. Team A blue, team B orange (thick when moving), off the field
// gray with the reason. Not shown in the browser's full-screen mode.
const BOXES_KEY = "filmtool.boxes";
const boxCanvas = $("boxes");
let boxData = null, boxLoading = false, boxFrame = null;
const OFF_SHORT = { "beside the camera": "near", "far edge": "far", "standing still": "still",
                    "over 7": "8+", "sideline": "side" };

async function loadBoxes() {
  if (boxData || boxLoading) return;
  boxLoading = true;
  try {
    boxData = await api("GET", `/api/games/${gameId}/players/boxes`);
  } catch (e) {
    boxData = null;
    message("warn", e.message.includes("Analyze") ? e.message : "Couldn't load the player boxes: " + e.message);
    $("showBoxes").checked = false;
    localStorage.setItem(BOXES_KEY, "0");
    boxCanvas.hidden = true;
  } finally { boxLoading = false; }
  drawBoxes();
}

function resetBoxes() {
  boxData = null;
  if ($("showBoxes").checked) loadBoxes();
}

function sampleAt(t) {
  // index of the last sample at or before t (samples are evenly spaced)
  const s = boxData.samples;
  if (!s.length) return -1;
  const step = s.length > 1 ? s[1][0] - s[0][0] : 0.5;
  let i = Math.max(0, Math.min(s.length - 1, Math.floor((t - s[0][0]) / step)));
  while (i > 0 && s[i][0] > t) i--;
  while (i < s.length - 1 && s[i + 1][0] <= t) i++;
  return i;
}

function drawBoxes() {
  const on = $("showBoxes").checked && boxData;
  boxCanvas.hidden = !on;
  if (!on) return;
  // the picture inside the video element (letterboxed to keep its shape)
  const vw = video.videoWidth || 16, vh = video.videoHeight || 9;
  const ew = video.clientWidth, eh = video.clientHeight;
  const scale = Math.min(ew / vw, eh / vh), pw = vw * scale, ph = vh * scale;
  const ox = (ew - pw) / 2, oy = (eh - ph) / 2;
  const dpr = window.devicePixelRatio || 1;
  if (boxCanvas.width !== Math.round(ew * dpr) || boxCanvas.height !== Math.round(eh * dpr)) {
    boxCanvas.width = Math.round(ew * dpr); boxCanvas.height = Math.round(eh * dpr);
    boxCanvas.style.width = ew + "px"; boxCanvas.style.height = eh + "px";
  }
  const ctx = boxCanvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, ew, eh);
  const t = video.currentTime || 0;
  const i = sampleAt(t);
  if (i < 0) return;
  const [t0, a] = boxData.samples[i];
  const next = boxData.samples[i + 1];
  // blend towards the next sample, person by person (same track)
  const f = next && next[0] > t0 ? Math.max(0, Math.min(1, (t - t0) / (next[0] - t0))) : 0;
  const later = new Map(next ? next[1].map((p) => [p[6], p]) : []);
  ctx.font = "11px system-ui, sans-serif";
  ctx.textBaseline = "bottom";
  for (const p of a) {
    const q = later.get(p[6]);
    const lerp = (k) => (q ? p[k] + (q[k] - p[k]) * f : p[k]);
    const x1 = ox + lerp(0) * pw, y1 = oy + lerp(1) * ph, x2 = ox + lerp(2) * pw, y2 = oy + lerp(3) * ph;
    const team = p[4], why = p[5], moving = p[7];
    let color, label;
    if (team === "A") { color = "#2f6fd6"; label = "A"; }
    else if (team === "B") { color = "#e07b22"; label = "B"; }
    else if (!why) { color = "#ffffff"; label = "?"; }     // on the field, team unsure
    else { color = "rgba(200,200,200,0.8)"; label = OFF_SHORT[why] || "off"; }
    ctx.strokeStyle = color;
    ctx.lineWidth = team && moving ? 2.5 : 1.2;
    ctx.setLineDash(why ? [3, 3] : []);
    ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
    if (y2 - y1 > 14) {
      ctx.setLineDash([]);
      const w = ctx.measureText(label).width + 4;
      ctx.fillStyle = "rgba(0,0,0,0.55)";
      ctx.fillRect(x1, y1 - 13, w, 13);
      ctx.fillStyle = color;
      ctx.fillText(label, x1 + 2, y1 - 1);
    }
  }
}

function boxLoop() {
  drawBoxes();
  if (!video.paused && $("showBoxes").checked) boxFrame = requestAnimationFrame(boxLoop);
  else boxFrame = null;
}
function startBoxLoop() { if (!boxFrame) boxFrame = requestAnimationFrame(boxLoop); }

$("showBoxes").checked = localStorage.getItem(BOXES_KEY) === "1";
$("showBoxes").addEventListener("change", () => {
  localStorage.setItem(BOXES_KEY, $("showBoxes").checked ? "1" : "0");
  if ($("showBoxes").checked) { loadBoxes(); startBoxLoop(); } else drawBoxes();
});
video.addEventListener("play", startBoxLoop);
video.addEventListener("seeked", drawBoxes);
video.addEventListener("loadedmetadata", drawBoxes);
window.addEventListener("resize", drawBoxes);
if ($("showBoxes").checked) loadBoxes();

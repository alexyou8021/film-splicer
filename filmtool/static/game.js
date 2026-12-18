"use strict";
// Game page: points, suggestions to accept or dismiss, and a timeline.
// Helpers ($, api, el, url, mins) are in common.js.

const gameId = Number(new URLSearchParams(location.search).get("id"));
const video = $("video");
const canvas = $("timeline");
let data = null;
let activity = [];
let ratings = null;     // per second: A_motion, B_motion, far_speed_5s (and team colors)
const ratingsCanvas = $("ratings");
let pollTimer = null;

const TYPE = { goal: "Goal", turnover: "Turnover", pull: "Pull" };
const COLOR = { goal: "#c0392b", turnover: "#2563a8", pull: "#8e44ad" };
const TEAM = { us: "Us", them: "Them" };

function message(kind, text, ...extra) {
  $("message").replaceChildren(text ? el("div", { class: "notice " + kind }, text, ...extra) : "");
}
window.addEventListener("filmtool:unauthorized", () =>
  message("err", "This server needs an access token. ", el("a", { href: "index.html" }, "Enter it on the main page.")));

async function load() {
  if (!gameId) return message("err", "No game chosen. ", el("a", { href: "index.html" }, "Back to all games."));
  data = await api("GET", `/api/games/${gameId}`);
  if (!video.src && data.game.video_url) video.src = url(data.game.video_url);
  document.title = data.game.name + " · filmtool";
  $("gameTitle").textContent = data.game.name;
  render();
  $("reanalyze").textContent = data.analyzed ? "Analyze again" : "Analyze";
  $("reanalyze").disabled = data.analyzing;
  if (data.analyzing) {
    message("warn", "Finding points… this page updates when it's done.");
    clearTimeout(pollTimer);
    pollTimer = setTimeout(async () => { await loadActivity(); load(); }, 2000);
  } else if ($("message").textContent.startsWith("Finding")) {
    message("", "");
  }
}
async function loadActivity() {
  activity = (await api("GET", `/api/games/${gameId}/activity`)).motion || [];
  try {
    const r = await api("GET", `/api/games/${gameId}/ratings`);
    ratings = r.far_speed_5s && r.far_speed_5s.length ? r : null;
    if (r.far_active) FAR_ON = r.far_active;
  } catch (e) { ratings = null; }
  $("ratingsBox").hidden = !ratings;
  if (ratings) showAccuracy();
  $("ratingsHint").hidden = !!ratings;
  $("ratingsHint").textContent = ratings ? "" :
    `Player ratings (each team moving, far players' speed) appear here after: python -m filmtool players ${gameId}`;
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
  try { await fn(); message("", ""); await load(); if (ratings) await loadActivity(); } catch (e) { message("err", e.message); }
}
function seek(t) { video.currentTime = Math.max(0, t); video.play().catch(() => {}); }

// ---------- timeline ----------
let queued = false;
function draw() {
  if (queued) return;
  queued = true;
  requestAnimationFrame(() => { queued = false; drawNow(); });
}
function drawNow() {
  const dpr = window.devicePixelRatio || 1, w = canvas.clientWidth, h = canvas.clientHeight;
  canvas.width = w * dpr; canvas.height = h * dpr;
  const ctx = canvas.getContext("2d");
  ctx.scale(dpr, dpr);
  const dur = video.duration || (data && data.game.duration) || 1;
  const x = (t) => (t / dur) * w;
  if (activity.length) {
    const max = [...activity].sort((a, b) => a - b)[Math.floor(activity.length * 0.98)] || 1;
    ctx.fillStyle = "#d5dbd7";
    ctx.beginPath(); ctx.moveTo(0, h);
    activity.forEach((v, i) => ctx.lineTo(x(i), h - Math.min(1, v / max) * (h - 4)));
    ctx.lineTo(x(activity.length), h); ctx.closePath(); ctx.fill();
  }
  ctx.fillStyle = "#111";
  ctx.fillRect(x(video.currentTime || 0) - 1, 0, 2, h);
  if (ratings) drawRatings(dur);
}

// Three lanes, one per rating. Gaps where nothing could be measured.
const FAR_MAX = 2;
let FAR_ON = 0.7;       // replaced by the server's threshold
function rgb(c, fallback) { return c ? `rgb(${c[0]},${c[1]},${c[2]})` : fallback; }
function lanes() {
  const t = ratings.teams || {};
  return [
    { key: "A_motion", label: "Team A moving", max: 1, fill: rgb(t.A, "#4a7bd0") },
    { key: "B_motion", label: "Team B moving", max: 1, fill: rgb(t.B, "#d07a4a") },
    { key: "far_speed_5s", label: "Far players' speed", max: FAR_MAX, fill: "#8fd1a8", on: FAR_ON },
    { keys: ["A", "B"], label: "Players on field (A, B)", max: 7, colors: [rgb(t.A, "#4a7bd0"), rgb(t.B, "#d07a4a")] },
  ];
}
function drawRatings(dur) {
  const c = ratingsCanvas, dpr = window.devicePixelRatio || 1, w = c.clientWidth, h = c.clientHeight;
  c.width = w * dpr; c.height = h * dpr;
  const ctx = c.getContext("2d");
  ctx.scale(dpr, dpr);
  const L = lanes(), x = (t) => (t / dur) * w, lh = h / L.length;
  L.forEach((lane, k) => {
    const top = k * lh + 3, base = (k + 1) * lh - 2, span = base - top;
    const y = (v) => base - Math.min(1, v / lane.max) * span;
    if (lane.keys) { drawCountLane(ctx, lane, x, y, w, top, base); return; }
    const ys = ratings[lane.key] || [];
    // where play is on by far speed: a light band behind the lane
    if (lane.on !== undefined) {
      ctx.fillStyle = "#eef8f1";
      ys.forEach((v, i) => { if (v !== null && v > lane.on) ctx.fillRect(x(i), top, x(i + 1) - x(i) + 0.5, span); });
    }
    // filled area, broken at gaps
    ctx.fillStyle = lane.fill; ctx.strokeStyle = "rgba(0,0,0,.45)"; ctx.lineWidth = 1;
    let run = [];
    const flush = () => {
      if (!run.length) return;
      ctx.beginPath(); ctx.moveTo(x(run[0][0]), base);
      for (const [i, v] of run) { ctx.lineTo(x(i), y(v)); ctx.lineTo(x(i + 1), y(v)); }
      ctx.lineTo(x(run[run.length - 1][0] + 1), base); ctx.closePath(); ctx.fill(); ctx.stroke();
      run = [];
    };
    ys.forEach((v, i) => (v === null ? flush() : run.push([i, v])));
    flush();
    if (lane.on !== undefined) {
      ctx.setLineDash([4, 3]); ctx.strokeStyle = "#555";
      ctx.beginPath(); ctx.moveTo(0, y(lane.on)); ctx.lineTo(w, y(lane.on)); ctx.stroke(); ctx.setLineDash([]);
    }
    ctx.strokeStyle = "#e3e6e4";
    ctx.beginPath(); ctx.moveTo(0, base + 1); ctx.lineTo(w, base + 1); ctx.stroke();
    ctx.font = "11px system-ui, sans-serif";
    ctx.fillStyle = "rgba(255,255,255,.85)";
    ctx.fillRect(2, top, ctx.measureText(lane.label).width + 6, 13);
    ctx.fillStyle = "#333";
    ctx.fillText(lane.label, 5, top + 10);
  });
  ctx.fillStyle = "#111";
  ctx.fillRect(x(video.currentTime || 0) - 1, 0, 2, h);
  showRatingsNow();
}
// two step lines (one per team), dashed guide at 7 a side
function drawCountLane(ctx, lane, x, y, w, top, base) {
  ctx.setLineDash([2, 3]); ctx.strokeStyle = "#bbb"; ctx.lineWidth = 1;
  ctx.beginPath(); ctx.moveTo(0, y(7)); ctx.lineTo(w, y(7)); ctx.stroke(); ctx.setLineDash([]);
  lane.keys.forEach((key, j) => {
    const ys = ratings[key] || [];
    ctx.strokeStyle = lane.colors[j]; ctx.lineWidth = 2;
    ctx.beginPath();
    let pen = false;
    ys.forEach((v, i) => {
      if (v === null) { pen = false; return; }
      if (!pen) { ctx.moveTo(x(i), y(v)); pen = true; } else ctx.lineTo(x(i), y(v));
      ctx.lineTo(x(i + 1), y(v));
    });
    ctx.stroke();
  });
  ctx.strokeStyle = "rgba(0,0,0,.25)"; ctx.lineWidth = 0.5;
  ctx.font = "11px system-ui, sans-serif";
  ctx.fillStyle = "rgba(255,255,255,.85)";
  ctx.fillRect(2, top, ctx.measureText(lane.label).width + 6, 13);
  ctx.fillStyle = "#333"; ctx.fillText(lane.label, 5, top + 10);
}
function showAccuracy() {
  const a = ratings.accuracy;
  if (!a || !a.points) {
    $("ratingsAccuracy").textContent = "Accuracy: mark or detect points to compare far players' speed against them.";
    return;
  }
  const p = (v) => (v === null ? "–" : v + "%");
  $("ratingsAccuracy").replaceChildren(
    el("strong", {}, "Accuracy of far players' speed "),
    `against this game's ${a.points} points: inside points ${p(a.in_points_right)} called play on (${a.in_points_seconds} s), `,
    `outside points ${p(a.outside_right)} called calm (${a.outside_seconds} s), ${p(a.unmeasured)} unmeasured. `,
    el("span", { class: "muted" }, "Seconds within 3 s of a point's start or end are left out. Only as right as the points are: correct them and this updates."));
}
function showRatingsNow() {
  const i = Math.floor(video.currentTime || 0);
  const fmt = (v) => (v === null || v === undefined ? "–" : v.toFixed(2));
  const cnt = (v) => (v === null || v === undefined ? "–" : String(Math.round(v)));
  const far = ratings.far_speed_5s[i];
  const state = far === null || far === undefined ? "can't tell" : far > FAR_ON ? "play on" : "calm";
  const part = (label, v, note) => el("span", { class: "rating" }, el("strong", {}, label + " "), fmt(v), note ? ` (${note})` : "");
  $("ratingsNow").replaceChildren(
    `At ${mins(i)}: `,
    part("Team A moving", ratings.A_motion[i]), " · ",
    part("Team B moving", ratings.B_motion[i]), " · ",
    part("Far players' speed", far, state), " · ",
    el("span", { class: "rating" }, el("strong", {}, "On field "),
      `A ${cnt(ratings.A[i])}, B ${cnt(ratings.B[i])}`),
    el("span", { class: "muted" }, ` — share 0–1 of players near enough to tell; speed in body heights/s, over ${FAR_ON} = play on`));
}
for (const cv of [canvas, ratingsCanvas]) {
  cv.addEventListener("click", (e) => {
    const r = cv.getBoundingClientRect();
    seek(((e.clientX - r.left) / r.width) * (video.duration || data.game.duration));
  });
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

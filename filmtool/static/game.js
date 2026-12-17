"use strict";
// Game page: points, suggestions to accept or dismiss, and a timeline.
// Helpers ($, api, el, url, mins) are in common.js.

const gameId = Number(new URLSearchParams(location.search).get("id"));
const video = $("video");
const canvas = $("timeline");
let data = null;
let activity = [];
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
  try { await fn(); message("", ""); await load(); } catch (e) { message("err", e.message); }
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
    ctx.beginPath(); ctx.moveTo(0, 30);
    activity.forEach((v, i) => ctx.lineTo(x(i), 30 - Math.min(1, v / max) * 26));
    ctx.lineTo(x(activity.length), 30); ctx.closePath(); ctx.fill();
  }
  if (data) {
    ctx.fillStyle = "#8fd1a8";
    for (const p of data.points) ctx.fillRect(x(p.start), 34, Math.max(2, x(p.end) - x(p.start)), 10);
    for (const s of data.suggestions) {
      if (s.status === "dismissed") continue;
      const cx = x(s.t), cy = s.type === "goal" ? 56 : s.type === "turnover" ? 56 : 39;
      ctx.beginPath();
      ctx.arc(cx, cy, 5, 0, Math.PI * 2);
      ctx.strokeStyle = ctx.fillStyle = COLOR[s.type];
      ctx.lineWidth = 2;
      s.status === "accepted" ? ctx.fill() : ctx.stroke();
      ctx.fillStyle = "#8fd1a8";
    }
  }
  ctx.fillStyle = "#111";
  ctx.fillRect(x(video.currentTime || 0) - 1, 0, 2, h);
}
canvas.addEventListener("click", (e) => {
  const r = canvas.getBoundingClientRect();
  seek(((e.clientX - r.left) / r.width) * (video.duration || data.game.duration));
});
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

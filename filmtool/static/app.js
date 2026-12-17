"use strict";

const $ = (id) => document.getElementById(id);
const video = $("video");
const canvas = $("timeline");

const TYPES = { g: "goal", t: "throwaway", r: "drop", s: "stall", b: "block" };
const TYPE_LABEL = { goal: "Goal", throwaway: "Throwaway", drop: "Drop", stall: "Stall", block: "Block" };
const TURNOVERS = ["throwaway", "drop", "stall"];

const state = {
  gameId: null, game: null, points: [], events: [], stats: null, activity: [],
  team: "us", buffer: "", undo: [], playlist: null, currentPointId: null,
};

// ---------- helpers ----------
function clock(s) {
  s = Math.max(0, Math.floor(s));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  const mm = h ? String(m).padStart(2, "0") : String(m);
  return (h ? h + ":" : "") + mm + ":" + String(sec).padStart(2, "0");
}
function el(tag, attrs = {}, ...children) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") e.className = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v);
  }
  for (const c of children) if (c != null) e.append(c);
  return e;
}
async function api(method, url, body) {
  const res = await fetch(url, {
    method, headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) throw new Error((await res.text()) || res.statusText);
  return res.json();
}
let statusTimer;
function flash(msg) {
  $("status").textContent = msg;
  clearTimeout(statusTimer);
  statusTimer = setTimeout(() => ($("status").textContent = ""), 2500);
}
function nearestPoint(t) {
  let best = null, bestD = Infinity;
  for (const p of state.points) {
    const d = t < p.start ? p.start - t : t > p.end ? t - p.end : 0;
    if (d < bestD) { best = p; bestD = d; }
  }
  return best;
}
function pointAt(t) { return state.points.find((p) => t >= p.start && t <= p.end) || null; }
function describePlayers(e) {
  if (!e.player && !e.player2) return "";
  if (e.type === "goal") return "#" + (e.player || "?") + (e.player2 ? " from #" + e.player2 : "");
  if (e.type === "drop") return "#" + (e.player || "?") + (e.player2 ? " (thrown by #" + e.player2 + ")" : "");
  return "#" + e.player;
}

// ---------- loading ----------
async function loadGames() {
  const games = await api("GET", "/api/games");
  const sel = $("gameSelect");
  sel.replaceChildren(...games.map((g) => el("option", { value: g.id }, g.name)));
  if (!games.length) {
    $("tab-points").replaceChildren(el("p", { class: "empty" }, "No games yet. Run: python -m filmtool add game.mp4"));
    return;
  }
  const fromHash = Number(new URLSearchParams(location.hash.slice(1)).get("game"));
  const id = games.some((g) => g.id === fromHash) ? fromHash : games[0].id;
  sel.value = id;
  await openGame(id);
}

async function openGame(id) {
  state.gameId = id;
  location.hash = "game=" + id;
  video.src = `/api/games/${id}/video`;
  const act = await api("GET", `/api/games/${id}/activity`);
  state.activity = act.motion || [];
  await refresh();
}

async function refresh() {
  const data = await api("GET", `/api/games/${state.gameId}`);
  state.game = data.game;
  state.points = data.points;
  state.events = data.events;
  state.stats = data.stats;
  renderPoints();
  renderEvents();
  renderStats();
  renderPlaylistList();
  updateScoreboard();
  draw();
}

// ---------- rendering ----------
function renderPoints() {
  const box = $("tab-points");
  if (!state.points.length) {
    box.replaceChildren(el("p", { class: "empty" }, "No points yet. Run analyze, or press N at the start of a point."));
    return;
  }
  const list = el("ol", { class: "list" });
  state.points.forEach((p, i) => {
    const lineSel = el("select", { "aria-label": "Our line", title: "Our line this point" },
      el("option", { value: "" }, p.line_inferred ? `(${p.effective_line})` : "–"),
      el("option", { value: "O" }, "O"), el("option", { value: "D" }, "D"));
    lineSel.value = p.line || "";
    lineSel.addEventListener("click", (ev) => ev.stopPropagation());
    lineSel.addEventListener("change", async () => {
      await api("PATCH", `/api/points/${p.id}`, { line: lineSel.value });
      refresh();
    });
    const row = el("li", { class: "row" + (p.id === state.currentPointId ? " current" : ""), "data-id": p.id,
      onclick: () => { video.currentTime = p.start; } },
      el("b", {}, String(i + 1)),
      el("span", { class: "grow" }, `${clock(p.start)}–${clock(p.end)} `,
        el("span", { class: "muted" }, `${Math.round(p.end - p.start)}s`)),
      lineSel,
      p.outcome ? el("span", { class: "tag " + p.outcome }, p.outcome) : null,
      el("span", { class: "muted", title: "Score after this point" }, `${p.score_us}–${p.score_them}`),
      el("button", { title: "Merge with next point", onclick: async (ev) => {
        ev.stopPropagation();
        try { await api("POST", `/api/points/${p.id}/merge-next`); refresh(); } catch (e) { flash("No next point"); }
      } }, "merge↓"),
      el("button", { title: "Delete point", "aria-label": "Delete point", onclick: async (ev) => {
        ev.stopPropagation();
        await api("DELETE", `/api/points/${p.id}`); refresh();
      } }, "✕"));
    list.append(row);
  });
  box.replaceChildren(list);
}

function renderEvents() {
  const box = $("tab-events");
  if (!state.events.length) {
    box.replaceChildren(el("p", { class: "empty" }, "No tags yet. Type a player number and press G, T, R, S or B."));
    return;
  }
  const list = el("ol", { class: "list" });
  for (const e of state.events) {
    list.append(el("li", { class: "row", onclick: () => { video.currentTime = Math.max(0, e.t - 5); } },
      el("span", { class: "muted" }, clock(e.t)),
      el("span", { class: "dot", style: `background:var(--${e.team})`, title: e.team }),
      el("b", {}, TYPE_LABEL[e.type] || e.type),
      el("span", { class: "grow" }, describePlayers(e)),
      el("button", { "aria-label": "Delete tag", onclick: async (ev) => {
        ev.stopPropagation(); await api("DELETE", `/api/events/${e.id}`); refresh();
      } }, "✕")));
  }
  box.replaceChildren(list);
}

function renderStats() {
  const t = state.stats.team;
  const pct = (v) => (v == null ? "" : ` (${Math.round(v * 100)}%)`);
  const stat = (big, label) => el("div", { class: "stat" }, el("b", {}, big), el("span", {}, label));
  const grid = el("div", { class: "team-grid" },
    stat(`${t.score_us}–${t.score_them}`, "Score"),
    stat(`${t.points}`, "Points"),
    stat(`${t.holds}/${t.o_points}${pct(t.hold_pct)}`, "O-line holds"),
    stat(`${t.breaks}/${t.d_points}${pct(t.break_pct)}`, "D-line breaks"),
    stat(`${t.turnovers_us} / ${t.turnovers_them}`, "Turnovers (us / them)"),
    stat(`${t.blocks_us}`, "Our blocks"));
  const cols = [["player", "#"], ["goals", "G"], ["assists", "A"], ["blocks", "D"], ["throwaways", "TA"], ["drops", "Drp"], ["stalls", "St"], ["plus_minus", "+/-"]];
  const table = el("table", {},
    el("thead", {}, el("tr", {}, ...cols.map(([, h]) => el("th", {}, h)))),
    el("tbody", {}, ...state.stats.players.map((r) => el("tr", {}, ...cols.map(([k]) => el("td", {}, String(r[k])))))));
  const links = el("div", { class: "links" },
    el("a", { href: `/api/games/${state.gameId}/players.csv`, download: "players.csv" }, "Player stats CSV"),
    el("a", { href: `/api/games/${state.gameId}/events.csv`, download: "tags.csv" }, "Tags CSV"));
  $("tab-stats").replaceChildren(grid,
    state.stats.players.length ? table : el("p", { class: "empty" }, "Tag events with player numbers to see player stats."),
    links);
}

function updateScoreboard() {
  if (!state.game) return;
  const t = video.currentTime || 0;
  let us = 0, them = 0;
  for (const e of state.events) if (e.type === "goal" && e.t <= t) e.team === "us" ? us++ : them++;
  $("scoreboard").textContent = `${state.game.us} ${us} – ${them} ${state.game.them}`;
}

// ---------- timeline ----------
let drawQueued = false;
function draw() {
  if (drawQueued) return;
  drawQueued = true;
  requestAnimationFrame(() => { drawQueued = false; drawNow(); });
}
function drawNow() {
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth, h = canvas.clientHeight;
  canvas.width = w * dpr; canvas.height = h * dpr;
  const ctx = canvas.getContext("2d");
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, w, h);
  const dur = video.duration || (state.game && state.game.duration) || 1;
  const x = (t) => (t / dur) * w;

  // activity sparkline
  const a = state.activity;
  if (a.length) {
    const sorted = [...a].sort((p, q) => p - q);
    const max = sorted[Math.floor(sorted.length * 0.98)] || 1;
    ctx.fillStyle = "#d5dbd7";
    ctx.beginPath(); ctx.moveTo(0, 32);
    a.forEach((v, i) => ctx.lineTo(x(i), 32 - Math.min(1, v / max) * 28));
    ctx.lineTo(x(a.length), 32); ctx.closePath(); ctx.fill();
  }
  // points
  for (const p of state.points) {
    ctx.fillStyle = p.id === state.currentPointId ? "#1f6f4a" : "#8fd1a8";
    ctx.fillRect(x(p.start), 36, Math.max(2, x(p.end) - x(p.start)), 12);
  }
  // events
  for (const e of state.events) {
    ctx.fillStyle = e.team === "us" ? "#c0392b" : "#2563a8";
    const tall = e.type === "goal";
    ctx.fillRect(x(e.t) - 1, tall ? 50 : 54, 2, tall ? 14 : 10);
  }
  // playlist clips
  if (state.playlist) {
    ctx.strokeStyle = "#f39c12";
    for (const c of state.playlist.clips) ctx.strokeRect(x(c.start), 35, x(c.end) - x(c.start), 14);
  }
  // playhead
  ctx.fillStyle = "#111";
  ctx.fillRect(x(video.currentTime || 0) - 1, 0, 2, h);
}
canvas.addEventListener("click", (ev) => {
  const r = canvas.getBoundingClientRect();
  const dur = video.duration || state.game.duration;
  video.currentTime = ((ev.clientX - r.left) / r.width) * dur;
});
window.addEventListener("resize", draw);

// ---------- playback tracking ----------
video.addEventListener("timeupdate", () => {
  const p = pointAt(video.currentTime);
  const id = p ? p.id : null;
  if (id !== state.currentPointId) {
    state.currentPointId = id;
    document.querySelectorAll("#tab-points .row").forEach((r) => r.classList.toggle("current", Number(r.dataset.id) === id));
  }
  updateScoreboard();
  stepPlaylist();
  draw();
});
video.addEventListener("loadedmetadata", draw);

// ---------- tagging ----------
function setTeam(team) {
  state.team = team;
  const l = $("teamLabel");
  l.textContent = team.toUpperCase();
  l.className = "team-" + team;
}
function setBuffer(b) { state.buffer = b; $("playerBuf").textContent = b || "–"; }

async function tag(type, snap) {
  const [player, player2] = snap.buffer.split("/").map((s) => s.trim() || null);
  const t = Math.round(snap.t * 10) / 10;
  const res = await api("POST", `/api/games/${state.gameId}/events`, { t, type, team: snap.team, player, player2 });
  state.undo.push(res.id);
  flash(`${TYPE_LABEL[type]} ${snap.team === "us" ? "" : "(them) "}${player ? "#" + player : ""} @ ${clock(t)}`);
  await refresh();
}

async function undo() {
  const id = state.undo.pop();
  if (!id) return flash("Nothing to undo");
  await api("DELETE", `/api/events/${id}`);
  flash("Removed last tag");
  await refresh();
}

async function setBoundary(which) {
  const t = Math.round(video.currentTime * 10) / 10;
  const p = nearestPoint(t);
  if (!p) return flash("No point to adjust. Press N to add one.");
  const start = which === "start" ? t : p.start, end = which === "end" ? t : p.end;
  if (end <= start) return flash("Start must be before end");
  await api("PATCH", `/api/points/${p.id}`, { [which]: t });
  flash(`Point ${which} → ${clock(t)}`);
  refresh();
}

async function newPoint() {
  const t = Math.round(video.currentTime * 10) / 10;
  const dur = video.duration || state.game.duration;
  await api("POST", `/api/games/${state.gameId}/points`, { start: t, end: Math.min(dur, t + 60) });
  flash(`New point at ${clock(t)}. Press ] at its end.`);
  refresh();
}

async function setLine(line) {
  const p = pointAt(video.currentTime) || nearestPoint(video.currentTime);
  if (!p) return;
  await api("PATCH", `/api/points/${p.id}`, { line });
  flash(`Our line: ${line}`);
  refresh();
}

function jumpPoint(dir) {
  const t = video.currentTime;
  const pts = state.points;
  const target = dir > 0 ? pts.find((p) => p.start > t + 0.5) : [...pts].reverse().find((p) => p.start < t - 1);
  if (target) video.currentTime = target.start;
}

// Run edits one at a time so e.g. undo never races a tag that is still saving.
let editChain = Promise.resolve();
function queued(fn) {
  return (...args) => {
    editChain = editChain.then(() => fn(...args)).catch((e) => flash("Error: " + e.message));
    return editChain;
  };
}
const qTag = queued(tag), qUndo = queued(undo), qBoundary = queued(setBoundary),
  qNewPoint = queued(newPoint), qLine = queued(setLine);

document.addEventListener("keydown", (ev) => {
  const tagName = (ev.target.tagName || "").toLowerCase();
  if (["input", "select", "textarea"].includes(tagName) || ev.metaKey || ev.ctrlKey || ev.altKey) return;
  const k = ev.key;
  let handled = true;
  if (k === " ") video.paused ? video.play() : video.pause();
  else if (k === "ArrowLeft") video.currentTime -= ev.shiftKey ? 1 : 5;
  else if (k === "ArrowRight") video.currentTime += ev.shiftKey ? 1 : 5;
  else if (k === "ArrowUp") jumpPoint(-1);
  else if (k === "ArrowDown") jumpPoint(1);
  else if (k === "Tab") setTeam(state.team === "us" ? "them" : "us");
  else if (/^[0-9]$/.test(k)) setBuffer(state.buffer + k);
  else if (k === "/") setBuffer(state.buffer.includes("/") ? state.buffer : state.buffer + "/");
  else if (k === "Backspace") setBuffer(state.buffer.slice(0, -1));
  else if (k === "Escape") setBuffer("");
  else if (k === "O" && ev.shiftKey) qLine("O");
  else if (k === "D" && ev.shiftKey) qLine("D");
  else if (!ev.shiftKey && TYPES[k.toLowerCase()]) {
    // capture the buffer, team and time now, not when the queued save runs
    const snap = { buffer: state.buffer, team: state.team, t: video.currentTime };
    setBuffer("");
    qTag(TYPES[k.toLowerCase()], snap);
  }
  else if (k.toLowerCase() === "z") qUndo();
  else if (k === "[") qBoundary("start");
  else if (k === "]") qBoundary("end");
  else if (k.toLowerCase() === "n") qNewPoint();
  else handled = false;
  if (handled) ev.preventDefault();
});

// ---------- tabs ----------
document.querySelectorAll(".tabs button").forEach((b) => b.addEventListener("click", () => {
  document.querySelectorAll(".tabs button").forEach((x) => x.setAttribute("aria-selected", String(x === b)));
  document.querySelectorAll(".tab").forEach((t) => (t.hidden = t.id !== "tab-" + b.dataset.tab));
}));

// ---------- playlist ----------
function playlistClips() {
  const type = $("plType").value, team = $("plTeam").value, player = $("plPlayer").value.trim();
  const before = Number($("plBefore").value) || 0, after = Number($("plAfter").value) || 0;
  return state.events.filter((e) => {
    if (type && !(e.type === type || (type === "turnover" && TURNOVERS.includes(e.type)))) return false;
    if (team && e.team !== team) return false;
    if (player && ![e.player, e.player2].map(String).includes(player)) return false;
    return true;
  }).map((e) => ({ event: e, start: Math.max(0, e.t - before), end: e.t + after }));
}
function renderPlaylistList() {
  const clips = playlistClips();
  $("plCount").textContent = `${clips.length} clip${clips.length === 1 ? "" : "s"}`;
  $("plList").replaceChildren(...clips.map((c, i) => el("li", { class: "row", onclick: () => startPlaylist(i) },
    el("span", { class: "muted" }, clock(c.event.t)),
    el("span", { class: "dot", style: `background:var(--${c.event.team})` }),
    el("b", {}, TYPE_LABEL[c.event.type]),
    el("span", { class: "grow" }, describePlayers(c.event)))));
}
["plType", "plTeam", "plPlayer", "plBefore", "plAfter"].forEach((id) => $(id).addEventListener("input", renderPlaylistList));

function startPlaylist(from = 0) {
  const clips = playlistClips();
  if (!clips.length) return flash("No clips match");
  state.playlist = { clips, i: from };
  playClip();
}
function playClip() {
  const pl = state.playlist;
  const c = pl.clips[pl.i];
  video.currentTime = c.start;
  video.play();
  const b = $("clipBanner");
  b.hidden = false;
  b.textContent = `Clip ${pl.i + 1}/${pl.clips.length} · ${TYPE_LABEL[c.event.type]} ${describePlayers(c.event)}`;
  draw();
}
function stepPlaylist() {
  const pl = state.playlist;
  if (!pl || video.seeking) return;
  if (video.currentTime >= pl.clips[pl.i].end) {
    if (pl.i + 1 < pl.clips.length) { pl.i++; playClip(); } else stopPlaylist();
  }
}
function stopPlaylist() {
  state.playlist = null;
  video.pause();
  $("clipBanner").hidden = true;
  draw();
}
$("plPlay").addEventListener("click", () => startPlaylist(0));
$("plStop").addEventListener("click", stopPlaylist);

$("gameSelect").addEventListener("change", (e) => openGame(Number(e.target.value)));
loadGames().catch((e) => flash("Error: " + e.message));

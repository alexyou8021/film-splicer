"use strict";
const $ = (id) => document.getElementById(id);
let files = [];          // File objects in listed order
let uploadId = null;
let busy = false;
let currentXhr = null;
let cancelled = false;

// ---------- server connection ----------
const defaults = window.FILMTOOL_CONFIG || { apiBase: "" };
function apiBase() {
  return (localStorage.getItem("filmtool.apiBase") ?? defaults.apiBase ?? "").replace(/\/+$/, "");
}
function token() { return localStorage.getItem("filmtool.token") || ""; }
function authHeaders() { return token() ? { Authorization: "Bearer " + token() } : {}; }
function url(path) { return apiBase() + path; }

// ---------- helpers ----------
function el(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") e.className = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v);
  }
  for (const c of kids) if (c != null) e.append(c);
  return e;
}
function mb(bytes) {
  return bytes >= 1e9 ? (bytes / 1e9).toFixed(2) + " GB" : Math.max(0.1, bytes / 1e6).toFixed(1) + " MB";
}
function mins(sec) {
  const s = Math.round(sec), h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(r).padStart(2, "0");
}
async function api(method, path, body) {
  let r;
  try {
    r = await fetch(url(path), {
      method,
      headers: { ...authHeaders(), ...(body ? { "Content-Type": "application/json" } : {}) },
      body: body ? JSON.stringify(body) : undefined,
    });
  } catch (e) {
    throw new Error(`Can't reach the server${apiBase() ? " at " + apiBase() : ""}. Check Server settings.`);
  }
  const data = await r.json().catch(() => ({}));
  if (r.status === 401) { openSettings(); throw new Error("The server needs a valid access token. Enter it in Server settings."); }
  if (!r.ok) throw new Error(data.detail || r.statusText);
  return data;
}
function setProgress(stage, frac, detail) {
  $("progressBox").hidden = false;
  $("stage").textContent = stage;
  const pct = Math.round(Math.max(0, Math.min(1, frac)) * 100);
  $("barFill").style.width = pct + "%";
  document.querySelector(".bar").setAttribute("aria-valuenow", pct);
  $("progressDetail").textContent = detail || "";
}
function notice(kind, title, ...body) {
  $("result").replaceChildren(el("div", { class: "notice " + kind }, el("b", {}, title), ...body));
}

// ---------- choosing files ----------
function addFiles(list) {
  if (busy) return;
  for (const f of list) {
    if (!files.some((g) => g.name === f.name && g.size === f.size && g.lastModified === f.lastModified)) files.push(f);
  }
  if (!$("gameName").value && files.length) $("gameName").placeholder = files[0].name.replace(/\.[^.]+$/, "");
  renderFiles();
}
function renderFiles(uploaded = new Set()) {
  $("fileList").replaceChildren(...files.map((f, i) => el("li", {},
    el("span", { class: "name", title: f.name }, `${i + 1}. ${f.name}`),
    el("span", { class: "muted" }, mb(f.size)),
    uploaded.has(i) ? el("span", { class: "done", "aria-label": "uploaded" }, "✓") : null,
    el("button", { class: "icon", title: "Move up", "aria-label": `Move ${f.name} up`, disabled: busy || i === 0 ? "" : null,
      onclick: () => { [files[i - 1], files[i]] = [files[i], files[i - 1]]; renderFiles(); } }, "↑"),
    el("button", { class: "icon", title: "Move down", "aria-label": `Move ${f.name} down`, disabled: busy || i === files.length - 1 ? "" : null,
      onclick: () => { [files[i + 1], files[i]] = [files[i], files[i + 1]]; renderFiles(); } }, "↓"),
    el("button", { class: "icon", title: "Remove", "aria-label": `Remove ${f.name}`, disabled: busy ? "" : null,
      onclick: () => { files.splice(i, 1); renderFiles(); } }, "✕"))));
  // el() sets disabled="" for true; drop the attribute entirely when null
  document.querySelectorAll("#fileList button[disabled='null']").forEach((b) => b.removeAttribute("disabled"));
  $("addBtn").disabled = busy || !files.length;
}
$("fileInput").addEventListener("change", (e) => { addFiles(e.target.files); e.target.value = ""; });
const drop = $("drop");
["dragenter", "dragover"].forEach((t) => drop.addEventListener(t, (e) => { e.preventDefault(); drop.classList.add("over"); }));
["dragleave", "drop"].forEach((t) => drop.addEventListener(t, (e) => { e.preventDefault(); drop.classList.remove("over"); }));
drop.addEventListener("drop", (e) => addFiles(e.dataTransfer.files));

// ---------- uploading ----------
function putFile(index, file, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    currentXhr = xhr;
    xhr.open("PUT", url(`/api/uploads/${uploadId}/files/${index}?name=${encodeURIComponent(file.name)}`));
    for (const [k, v] of Object.entries(authHeaders())) xhr.setRequestHeader(k, v);
    xhr.upload.onprogress = (e) => onProgress(e.loaded);
    xhr.onload = () => (xhr.status < 300 ? resolve() : reject(new Error(JSON.parse(xhr.responseText || "{}").detail || "Upload failed")));
    xhr.onerror = () => reject(new Error("Network error while uploading " + file.name));
    xhr.onabort = () => reject(new Error("cancelled"));
    xhr.send(file);
  });
}

async function uploadAndProcess(allowDuplicate = false) {
  busy = true; cancelled = false;
  $("result").replaceChildren();
  $("cancelBtn").hidden = false;
  renderFiles();
  try {
    if (!uploadId) {
      uploadId = (await api("POST", "/api/uploads")).upload_id;
      const total = files.reduce((s, f) => s + f.size, 0);
      let done = 0;
      const uploaded = new Set();
      for (let i = 0; i < files.length; i++) {
        await putFile(i, files[i], (loaded) =>
          setProgress(`Uploading file ${i + 1} of ${files.length}`, (done + loaded) / total, `${mb(done + loaded)} of ${mb(total)}`));
        done += files[i].size;
        uploaded.add(i);
        renderFiles(uploaded);
      }
    }
    $("cancelBtn").hidden = true;
    const job = await api("POST", `/api/uploads/${uploadId}/ingest`, {
      name: $("gameName").value.trim() || $("gameName").placeholder || null,
      order: $("order").value, allow_duplicate: allowDuplicate,
    });
    await waitForJob(job.id);
  } catch (e) {
    if (e.message === "cancelled") {
      notice("warn", "Upload cancelled.");
    } else {
      notice("err", "Something went wrong", el("div", {}, e.message));
    }
    $("progressBox").hidden = true;
    busy = false;
    renderFiles();
  } finally {
    $("cancelBtn").hidden = true;
  }
}

async function waitForJob(jobId) {
  for (;;) {
    const j = await api("GET", `/api/jobs/${jobId}`);
    if (j.status === "queued") setProgress("Waiting for another game to finish processing", 0);
    else if (j.status === "running") setProgress("Processing: checking, ordering and merging", j.progress, `${Math.round(j.progress * 100)}%`);
    else if (j.status === "done") return finished(j.result);
    else return failed(j);
    await new Promise((r) => setTimeout(r, 800));
  }
}

function finished(r) {
  setProgress("Done", 1);
  const how = { remux: "Ready to play as-is, no re-encoding needed.",
    concat: "Files joined without re-encoding.",
    transcode: "Re-encoded so it plays in any browser (" + r.reasons.join("; ") + ")." }[r.method];
  const parts = [
    el("div", {}, `Game ${r.game_id}: ${mins(r.duration)} long, ${r.width}×${r.height}, ${mb(r.size)}. ${how}`),
  ];
  if (r.files.length > 1) {
    parts.push(el("div", {}, `Files were put in this order (${r.order_reason}):`),
      el("ol", {}, ...r.files.map((f) => el("li", {}, `${f.name} (${mins(f.duration)}${f.recorded ? ", recorded " + new Date(f.recorded).toLocaleString() : ""})`))));
  }
  const title = $("gameName").value || $("gameName").placeholder || "Game " + r.game_id;
  parts.push(el("div", {}, el("button", { onclick: () => play(r.video_url, title) }, "Watch")));
  notice("ok", "Game added", ...parts);
  if (r.warnings.length) {
    $("result").append(el("div", { class: "notice warn" }, el("b", {}, "Worth checking"),
      el("ul", {}, ...r.warnings.map((w) => el("li", {}, w)))));
  }
  reset();
  loadGames();
}

function failed(j) {
  $("progressBox").hidden = true;
  busy = false;
  const body = [el("div", {}, j.error)];
  if (j.duplicate_of) {
    body.push(el("div", {}, el("button", { onclick: () => uploadAndProcess(true) }, "Add it again anyway")));
  }
  body.push(el("div", { class: "small" }, "Your upload is kept, so you can retry without uploading again."));
  notice("err", "Couldn't add this game", ...body);
  renderFiles();
}

function reset() {
  files = []; uploadId = null; busy = false;
  $("gameName").value = ""; $("gameName").placeholder = "e.g. vs. Rival, Regionals round 2";
  renderFiles();
}

$("addBtn").addEventListener("click", () => uploadAndProcess(false));
$("cancelBtn").addEventListener("click", async () => {
  cancelled = true;
  if (currentXhr) currentXhr.abort();
  if (uploadId) { await api("DELETE", `/api/uploads/${uploadId}`).catch(() => {}); uploadId = null; }
});
// Changing files or order after a failed attempt starts a fresh upload.
$("fileList").addEventListener("click", (e) => { if (e.target.tagName === "BUTTON" && !busy) uploadId = null; });

// ---------- games ----------
async function loadGames() {
  const games = await api("GET", "/api/games");
  $("noGames").hidden = games.length > 0;
  $("games").hidden = games.length === 0;
  $("games").tBodies[0].replaceChildren(...games.map((g) => el("tr", {},
    el("td", {}, String(g.id)),
    el("td", {}, g.name),
    el("td", {}, g.duration ? mins(g.duration) : "–"),
    el("td", {}, g.size ? mb(g.size) : "–"),
    el("td", {}, new Date(g.created.replace(" ", "T") + "Z").toLocaleDateString()),
    el("td", {}, g.status === "ready" && g.video_url
      ? el("button", { onclick: () => play(g.video_url, g.name) }, "Watch")
      : el("span", { class: "muted" }, g.status)))));
}
function play(videoUrl, name) {
  $("player").hidden = false;
  $("playerTitle").textContent = name;
  $("video").src = url(videoUrl);
  $("player").scrollIntoView({ behavior: "smooth", block: "nearest" });
}
$("closePlayer").addEventListener("click", () => { $("video").pause(); $("video").removeAttribute("src"); $("player").hidden = true; });

// ---------- settings ----------
function openSettings() {
  $("settings").hidden = false;
  $("settingsBtn").setAttribute("aria-expanded", "true");
  $("apiBaseInput").value = apiBase();
  $("tokenInput").value = token();
}
$("settingsBtn").addEventListener("click", () => {
  if ($("settings").hidden) openSettings();
  else { $("settings").hidden = true; $("settingsBtn").setAttribute("aria-expanded", "false"); }
});
$("saveSettings").addEventListener("click", () => {
  localStorage.setItem("filmtool.apiBase", $("apiBaseInput").value.trim());
  localStorage.setItem("filmtool.token", $("tokenInput").value.trim());
  connect();
});
$("clearSettings").addEventListener("click", () => {
  localStorage.removeItem("filmtool.apiBase");
  localStorage.removeItem("filmtool.token");
  openSettings();
  connect();
});

async function connect() {
  const where = apiBase() || location.origin;
  $("conn").textContent = "Connecting…";
  try {
    const h = await fetch(url("/api/health")).then((r) => r.json());
    if (h.auth_required && !token()) {
      $("conn").textContent = "Needs access token";
      openSettings();
      return;
    }
    await loadGames();
    $("conn").textContent = "Connected to " + where.replace(/^https?:\/\//, "");
    $("settings").hidden = true;
    $("settingsBtn").setAttribute("aria-expanded", "false");
  } catch (e) {
    $("conn").textContent = "Not connected";
    notice("err", "Can't load games", el("div", {}, e.message.startsWith("Can't") || e.message.includes("token") ? e.message
      : `Can't reach the server at ${where}. Check Server settings.`));
    openSettings();
  }
}

renderFiles();
connect();

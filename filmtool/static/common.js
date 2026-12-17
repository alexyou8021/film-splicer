"use strict";
// Shared by the upload page and the game page: server address, access token,
// API calls and small formatting helpers.

const $ = (id) => document.getElementById(id);
const defaults = window.FILMTOOL_CONFIG || { apiBase: "" };

function apiBase() {
  return (localStorage.getItem("filmtool.apiBase") ?? defaults.apiBase ?? "").replace(/\/+$/, "");
}
function token() { return localStorage.getItem("filmtool.token") || ""; }
function authHeaders() { return token() ? { Authorization: "Bearer " + token() } : {}; }
function url(path) { return apiBase() + path; }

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
  if (r.status === 401) {
    window.dispatchEvent(new Event("filmtool:unauthorized"));
    throw new Error("The server needs a valid access token. Enter it in Server settings.");
  }
  if (!r.ok) throw new Error(data.detail || r.statusText);
  return data;
}

function el(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") e.className = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v === true ? "" : v);
  }
  for (const c of kids) if (c != null) e.append(c);
  return e;
}
function mb(bytes) {
  return bytes >= 1e9 ? (bytes / 1e9).toFixed(2) + " GB" : Math.max(0.1, bytes / 1e6).toFixed(1) + " MB";
}
function mins(sec) {
  const s = Math.max(0, Math.round(sec)), h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(r).padStart(2, "0");
}

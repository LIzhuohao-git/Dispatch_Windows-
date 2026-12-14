"use strict";

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

const ROLE_LABEL = {
  "": "未分配",
  kitchen: "厨房（取餐）",
  table: "餐桌（送达）",
  other: "其他",
};

const NODE_TYPE_LABEL = {
  waypoint: "普通途经点",
  parking: "停靠点（待命/回位）",
  passing_bay: "避让点（让行）",
  charger: "充电位",
  station: "站点（固定）",
};

const NODE_STYLE = {
  station: { color: "#2563eb", r: 8 },
  parking: { color: "#0ea5e9", r: 6 },
  passing_bay: { color: "#16a34a", r: 6 },
  charger: { color: "#f59e0b", r: 6 },
  waypoint: { color: "#94a3b8", r: 4 },
};

const state = {
  config: null,
  view: { scale: 50, offsetX: 0, offsetY: 0 },
  dpr: 1,
  cssW: 800,
  cssH: 360,
  mapImage: null,
  busy: false,
};

let toastTimer = null;

document.addEventListener("DOMContentLoaded", init);

async function init() {
  $("#btn-reload").addEventListener("click", loadConfig);
  $("#btn-save").addEventListener("click", saveRoles);
  window.addEventListener("resize", resizeCanvas);
  await loadConfig();
}

async function fetchJSON(url, options) {
  const resp = await fetch(url, { cache: "no-store", ...(options || {}) });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.detail || ("HTTP " + resp.status));
  return data;
}

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[ch]));
}

function fmt(value, digits = 2) {
  const number = Number(value);
  return Number.isFinite(number) ? number.toFixed(digits) : "—";
}

function setPill(text, kind) {
  const el = $("#save-state");
  el.textContent = text;
  el.className = "pill pill-" + kind;
}

function showNotice(kind, text) {
  const el = $("#notice");
  el.className = "notice " + kind;
  el.textContent = text;
}

function hideNotice() {
  const el = $("#notice");
  el.className = "notice hidden";
  el.textContent = "";
}

function toast(message, isError = false) {
  const el = $("#toast");
  el.textContent = message;
  el.className = "toast show" + (isError ? " error" : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.className = "toast"; }, 3200);
}

/* ------------------------------------------------------------------ */
/* 加载与渲染                                                          */
/* ------------------------------------------------------------------ */

async function loadConfig() {
  setPill("加载中…", "gray");
  hideNotice();
  $("#btn-save").disabled = true;
  try {
    state.config = await fetchJSON("/api/config");
    renderSummary();
    checkMapConsistency();
    renderStations();
    renderNodes();
    renderRobots();
    loadMapImage();
    resizeCanvas();
    setPill("已加载", "green");
    $("#btn-save").disabled = false;
  } catch (err) {
    state.config = null;
    setPill("加载失败", "red");
    showNotice("error", "读取调度配置失败：" + err.message);
  }
}

function checkMapConsistency() {
  const cfg = state.config || {};
  const overlay = cfg.map && cfg.map.overlay;
  const uploadedNodes = overlay && overlay.routes && overlay.routes.nodes;
  if (!Array.isArray(uploadedNodes) || !uploadedNodes.length) return;

  const applied = new Set((cfg.nodes || []).map((node) => node.name));
  const uploaded = new Set(uploadedNodes.map((node) => node.name));
  let same = applied.size === uploaded.size;
  if (same) {
    for (const name of applied) {
      if (!uploaded.has(name)) { same = false; break; }
    }
  }
  if (!same) {
    showNotice("warn",
      "当前地图包的节点与调度路网不一致（地图包 " + uploaded.size +
      " 个节点 / 调度路网 " + applied.size + " 个节点）。" +
      "请先在主页面点“更新调度路网”，否则这里的角色会落到旧路网上。");
  }
}

function stationByNode() {
  const map = {};
  for (const station of (state.config && state.config.stations) || []) {
    map[station.node] = station;
  }
  return map;
}

function renderSummary() {
  const cfg = state.config || {};
  const map = cfg.map || {};
  const nodes = cfg.nodes || [];
  const stations = cfg.stations || [];
  const robots = cfg.robots || [];
  const parking = nodes.filter((n) => n.type === "parking").length;
  const bays = nodes.filter((n) => n.type === "passing_bay").length;

  $("#map-info").textContent = map.uploaded_map
    ? "地图包 " + map.uploaded_map
    : "未上传地图";
  $("#map-info").title = $("#map-info").textContent;

  const rows = [
    ["调度版本 graph_version", cfg.version || "—"],
    ["当前地图包", map.uploaded_map || "—"],
    ["地图分辨率", map.resolution != null ? Number(map.resolution) + " m/px" : "—"],
    ["路网", nodes.length + " 节点 / " + (cfg.edges || []).length + " 边"],
    ["站点", stations.length + " 个"],
    ["停靠点 / 避让点", parking + " / " + bays],
    ["小车", robots.length + " 台"],
  ];
  $("#summary").innerHTML = rows.map(([key, value]) =>
    '<div class="kv"><span>' + esc(key) + "</span><b>" +
    esc(value) + "</b></div>").join("");
}

function roleOptions(current) {
  return ["", "kitchen", "table", "other"].map((role) =>
    '<option value="' + role + '"' +
    (role === (current || "") ? " selected" : "") + ">" +
    esc(ROLE_LABEL[role]) + "</option>").join("");
}

function nodeTypeOptions(current) {
  const types = ["waypoint", "parking", "passing_bay", "charger"];
  const value = types.includes(current) ? current : "waypoint";
  return types.map((type) =>
    '<option value="' + type + '"' +
    (type === value ? " selected" : "") + ">" +
    esc(NODE_TYPE_LABEL[type]) + "</option>").join("");
}

function renderStations() {
  const stations = (state.config && state.config.stations) || [];
  const tbody = $("#station-body");
  if (!stations.length) {
    tbody.innerHTML =
      '<tr><td colspan="4">当前调度配置没有站点。请先在小车 Web 建站点、' +
      "上传地图，并在中控点“更新调度路网”。</td></tr>";
    return;
  }
  tbody.innerHTML = stations.map((station) =>
    '<tr data-station="' + esc(station.name) + '">' +
    "<td><code>" + esc(station.name) + "</code></td>" +
    "<td><code>" + esc(station.node) + "</code></td>" +
    '<td><input type="text" data-field="display" value="' +
    esc(station.display || station.name) + '"></td>' +
    '<td><select data-field="role">' +
    roleOptions(station.role) + "</select></td></tr>").join("");
}

function renderNodes() {
  const nodes = (state.config && state.config.nodes) || [];
  const byNode = stationByNode();
  const tbody = $("#node-body");
  if (!nodes.length) {
    tbody.innerHTML = '<tr><td colspan="3">当前调度配置没有节点。</td></tr>';
    return;
  }
  tbody.innerHTML = nodes.map((node) => {
    const station = byNode[node.name];
    const isStation = node.type === "station" || Boolean(station);
    const suffix = isStation
      ? '<span class="muted">· 站点 ' +
        esc(station ? station.display || station.name : node.station || "") +
        "</span>"
      : "";
    return '<tr data-node="' + esc(node.name) + '"' +
      (isStation ? ' class="station-row"' : "") + ">" +
      "<td><code>" + esc(node.name) + "</code>" + suffix + "</td>" +
      '<td class="muted">' + fmt(node.x) + ", " + fmt(node.y) + "</td>" +
      "<td>" + (isStation
        ? '<span class="type-fixed">站点（固定）</span>'
        : '<select data-field="type">' + nodeTypeOptions(node.type) + "</select>") +
      "</td></tr>";
  }).join("");
}

function nodeOptionLabel(node, byNode) {
  const station = byNode[node.name];
  if (station) return node.name + "（站点 " + (station.display || station.name) + "）";
  if (node.type === "parking") return node.name + "（停靠点）";
  if (node.type === "passing_bay") return node.name + "（避让点）";
  if (node.type === "charger") return node.name + "（充电位）";
  return node.name;
}

function nodeDegreeMap() {
  const degree = {};
  for (const node of (state.config && state.config.nodes) || []) {
    degree[node.name] = 0;
  }
  for (const edge of (state.config && state.config.edges) || []) {
    if (degree[edge.a] !== undefined) degree[edge.a] += 1;
    if (degree[edge.b] !== undefined) degree[edge.b] += 1;
  }
  return degree;
}

function renderRobots() {
  const robots = (state.config && state.config.robots) || [];
  const nodes = (state.config && state.config.nodes) || [];
  const byNode = stationByNode();
  const degrees = nodeDegreeMap();
  const tbody = $("#robot-body");
  if (!robots.length) {
    tbody.innerHTML = '<tr><td colspan="3">当前调度配置没有小车。</td></tr>';
    return;
  }
  const options = nodes.map((node) => {
    const degree = degrees[node.name] || 0;
    const hint = degree <= 1 ? "（尽头，推荐）" : "（通道节点，可能挡路）";
    return '<option value="' + esc(node.name) + '">' +
      esc(nodeOptionLabel(node, byNode) + hint) + "</option>";
  }).join("");

  tbody.innerHTML = robots.map((robot) =>
    '<tr data-robot="' + esc(robot.id) + '">' +
    "<td><code>" + esc(robot.id) + "</code></td>" +
    "<td>" + esc(robot.name || robot.id) + "</td>" +
    '<td><select data-field="home" data-current="' +
    esc(robot.home) + '">' + options + "</select></td></tr>").join("");

  for (const select of $$('#robot-body select[data-field="home"]')) {
    select.value = select.dataset.current || "";
  }
}

/* ------------------------------------------------------------------ */
/* 地图预览                                                            */
/* ------------------------------------------------------------------ */

function loadMapImage() {
  const map = state.config && state.config.map;
  if (!map || !map.image) {
    state.mapImage = null;
    return;
  }
  const img = new Image();
  img.onload = () => { state.mapImage = img; draw(); };
  img.onerror = () => { state.mapImage = null; draw(); };
  img.src = /^(https?:)?\//.test(map.image) ? map.image : "/static/" + map.image;
}

function resizeCanvas() {
  const canvas = $("#preview");
  if (!canvas) return;
  const wrap = canvas.parentElement;
  const rect = wrap.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  state.dpr = dpr;
  state.cssW = Math.max(320, rect.width);
  state.cssH = Math.max(260, rect.height);
  canvas.width = Math.round(state.cssW * dpr);
  canvas.height = Math.round(state.cssH * dpr);
  canvas.style.width = state.cssW + "px";
  canvas.style.height = state.cssH + "px";
  fitView();
  draw();
}

function fitView() {
  const nodes = (state.config && state.config.nodes) || [];
  if (!nodes.length) return;
  const xs = nodes.map((node) => Number(node.x));
  const ys = nodes.map((node) => Number(node.y));
  const pad = 0.9;
  const minX = Math.min(...xs) - pad;
  const maxX = Math.max(...xs) + pad;
  const minY = Math.min(...ys) - pad;
  const maxY = Math.max(...ys) + pad;
  const scale = Math.min(
    state.cssW / Math.max(1e-6, maxX - minX),
    state.cssH / Math.max(1e-6, maxY - minY)) * 0.9;
  state.view.scale = scale;
  state.view.offsetX = state.cssW / 2 - ((minX + maxX) / 2) * scale;
  state.view.offsetY = state.cssH / 2 + ((minY + maxY) / 2) * scale;
}

function w2s(x, y) {
  return [
    state.view.offsetX + x * state.view.scale,
    state.view.offsetY - y * state.view.scale,
  ];
}

function draw() {
  const canvas = $("#preview");
  if (!canvas) return;
  const ctx = canvas.getContext("2d");
  ctx.setTransform(state.dpr, 0, 0, state.dpr, 0, 0);
  ctx.clearRect(0, 0, state.cssW, state.cssH);
  ctx.fillStyle = "#f8fafc";
  ctx.fillRect(0, 0, state.cssW, state.cssH);
  if (!state.config) return;

  drawMapImage(ctx);
  const nodes = state.config.nodes || [];
  const nodeMap = {};
  for (const node of nodes) nodeMap[node.name] = node;

  for (const edge of state.config.edges || []) {
    const a = nodeMap[edge.a];
    const b = nodeMap[edge.b];
    if (!a || !b) continue;
    const points = [[Number(a.x), Number(a.y)]];
    for (const point of edge.via || []) {
      points.push([Number(point[0]), Number(point[1])]);
    }
    points.push([Number(b.x), Number(b.y)]);
    ctx.beginPath();
    points.forEach((point, index) => {
      const [sx, sy] = w2s(point[0], point[1]);
      if (index === 0) ctx.moveTo(sx, sy);
      else ctx.lineTo(sx, sy);
    });
    ctx.strokeStyle = "rgba(148, 163, 184, 0.85)";
    ctx.lineWidth = 2;
    ctx.stroke();
  }

  const byNode = stationByNode();
  for (const node of nodes) {
    const type = node.type || "waypoint";
    const style = NODE_STYLE[type] || NODE_STYLE.waypoint;
    const [sx, sy] = w2s(Number(node.x), Number(node.y));
    ctx.beginPath();
    ctx.arc(sx, sy, style.r, 0, Math.PI * 2);
    ctx.fillStyle = style.color;
    ctx.fill();
    if (type !== "waypoint") {
      ctx.lineWidth = 2;
      ctx.strokeStyle = "#ffffff";
      ctx.stroke();
    }

    let label = node.name;
    if (type === "station") {
      const station = byNode[node.name];
      label = station ? station.display || station.name : node.name;
    } else if (type === "parking") {
      label = node.name + " 停靠";
    } else if (type === "passing_bay") {
      label = node.name + " 避让";
    } else if (type === "charger") {
      label = node.name + " 充电";
    }
    // 站点/避让点标签在节点上方，停靠点/普通点放在下方，
    // 避免相邻节点的标签互相压住。
    const below = type === "parking" || type === "waypoint";
    const labelY = below ? sy + style.r + 4 : sy - style.r - 4;
    ctx.font = "11px ui-monospace, Consolas, monospace";
    ctx.textAlign = "center";
    ctx.textBaseline = below ? "top" : "bottom";
    ctx.lineWidth = 3;
    ctx.strokeStyle = "rgba(248, 250, 252, 0.9)";
    ctx.strokeText(label, sx, labelY);
    ctx.fillStyle = type === "waypoint" ? "#64748b" : "#0f172a";
    ctx.fillText(label, sx, labelY);
  }
}

function drawMapImage(ctx) {
  const map = state.config && state.config.map;
  if (!map || !map.resolution || !state.mapImage) return;
  const resolution = Number(map.resolution);
  const ox = Number((map.origin && map.origin[0]) || 0);
  const oy = Number((map.origin && map.origin[1]) || 0);
  const img = state.mapImage;
  const [x0, y0] = w2s(ox, oy + img.height * resolution);
  ctx.save();
  ctx.globalAlpha = 0.55;
  ctx.drawImage(
    img, x0, y0,
    img.width * resolution * state.view.scale,
    img.height * resolution * state.view.scale);
  ctx.restore();
}

/* ------------------------------------------------------------------ */
/* 保存                                                                */
/* ------------------------------------------------------------------ */

async function saveRoles() {
  if (!state.config || state.busy) return;

  const stations = $$("#station-body tr[data-station]").map((row) => ({
    name: row.dataset.station,
    display: $('[data-field="display"]', row).value.trim(),
    role: $('[data-field="role"]', row).value,
  }));

  const node_types = {};
  for (const row of $$("#node-body tr[data-node]")) {
    const select = $('[data-field="type"]', row);
    if (select) node_types[row.dataset.node] = select.value;
  }

  const robots = $$("#robot-body tr[data-robot]").map((row) => ({
    id: row.dataset.robot,
    home: $('[data-field="home"]', row).value,
  }));

  state.busy = true;
  $("#btn-save").disabled = true;
  setPill("保存中…", "orange");
  hideNotice();
  try {
    const result = await fetchJSON("/api/roles", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ stations, node_types, robots }),
    });
    toast(result.message || "调度角色已保存");
    await loadConfig();
  } catch (err) {
    setPill("保存失败", "red");
    showNotice("error", "保存失败：" + err.message);
    $("#btn-save").disabled = false;
  } finally {
    state.busy = false;
  }
}

"use strict";

const $ = (sel) => document.querySelector(sel);

const state = {
  config: null,
  snap: null,
  view: { scale: 50, offsetX: 0, offsetY: 0, initialized: false, userAdjusted: false },
  mapImage: null,
  dpr: 1,
  cssW: 800,
  cssH: 500,
  dragging: false,
  moved: false,
  dragStart: null,
  viewStart: null,
  selectedRobot: null,
  ws: null,
  reconnectTimer: null,
  toastTimer: null,
  mapRev: null,
};

const MODE_LABEL = {
  FLEET: "调度控制",
  LOCAL: "人工驾驶",
  SAFE: "安全停止",
  FAULT: "故障",
  OFFLINE: "离线",
};

const MODE_COLOR = {
  FLEET: "#2563eb",
  LOCAL: "#7c3aed",
  SAFE: "#ea580c",
  FAULT: "#dc2626",
  OFFLINE: "#94a3b8",
};

const NAV_LABEL = {
  IDLE: "待命",
  DONE: "待命",
  ASSIGNED: "已派单",
  DRIVE: "行驶中",
  WAIT_PERMIT: "等待通行许可",
  WAIT_ROUTE: "等待路径",
  WAIT_FLEET: "等待车端确认车队模式",
  LOADING: "装载中",
  BLOCKED: "阻塞",
  FAULT: "故障",
  LOCAL: "人工驾驶",
  CANCELLING: "停止中",
  STOPPED: "已停止",
  SAFE: "安全停止",
  OFFLINE: "离线",
};

const TASK_STATUS = {
  PENDING: ["等待分配", "gray"],
  ASSIGNED: ["已派单", "blue"],
  LOADING: ["装载中", "orange"],
  DELIVERING: ["配送中", "blue"],
  WAITING_ROUTE: ["等待路径", "orange"],
  REPOSITION: ["回位中", "gray"],
  DONE: ["已完成", "green"],
  FAILED: ["失败", "red"],
  CANCELLED: ["已取消", "gray"],
};

const ACTIVE_TASK = new Set(["PENDING", "ASSIGNED", "LOADING", "DELIVERING", "WAITING_ROUTE", "REPOSITION"]);

document.addEventListener("DOMContentLoaded", init);

async function init() {
  bindUI();
  resizeCanvas();
  const wrap = document.querySelector(".map-wrap");
  if (window.ResizeObserver && wrap) {
    new ResizeObserver(() => resizeCanvas()).observe(wrap);
  } else {
    window.addEventListener("resize", resizeCanvas);
  }

  try {
    state.config = await fetchJSON("/api/config");
    populateStations();
    loadMapImage();
    fitView();
    const snap = await fetchJSON("/api/state");
    render(snap);
  } catch (err) {
    toast("加载配置失败：" + err.message, true);
  }

  connectWS();
}

function bindUI() {
  $("#btn-create").addEventListener("click", createTask);
  $("#btn-fit").addEventListener("click", fitView);
  $("#btn-apply-map").addEventListener("click", () => {
    runButton($("#btn-apply-map"), applyCurrentMapToScheduler);
  });
  $("#btn-pause").addEventListener("click", () => runButton($("#btn-pause"), async () => {
    await postJSON("/api/system/pause");
    toast("调度已暂停");
  }));
  $("#btn-resume").addEventListener("click", () => runButton($("#btn-resume"), async () => {
    await postJSON("/api/system/resume");
    toast("调度已恢复");
  }));
  $("#btn-estop").addEventListener("click", () => {
    if (!confirm("确认紧急停止所有小车？")) return;
    runButton($("#btn-estop"), async () => {
      await postJSON("/api/system/emergency_stop");
      toast("已发送紧急停止");
    });
  });

  $("#task-list").addEventListener("click", onTaskAction);
  $("#robot-list").addEventListener("click", onRobotAction);

  const canvas = $("#map");
  canvas.addEventListener("wheel", onWheel, { passive: false });
  canvas.addEventListener("mousedown", onMouseDown);
  canvas.addEventListener("mousemove", onMouseMove);
  canvas.addEventListener("mouseup", onMouseUp);
  canvas.addEventListener("mouseleave", onMouseUp);
  canvas.addEventListener("dblclick", fitView);
  canvas.addEventListener("click", onCanvasClick);
}

/* ------------------------------------------------------------------ */
/* HTTP / WebSocket                                                    */
/* ------------------------------------------------------------------ */

async function fetchJSON(url, options) {
  const res = await fetch(url, options);
  let data = {};
  try { data = await res.json(); } catch (e) { /* ignore */ }
  if (!res.ok) throw new Error(data.detail || ("HTTP " + res.status));
  return data;
}

function postJSON(url, body) {
  return fetchJSON(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : "{}",
  });
}

function connectWS() {
  if (state.ws && (state.ws.readyState === WebSocket.OPEN || state.ws.readyState === WebSocket.CONNECTING)) {
    return;
  }
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(proto + "://" + location.host + "/ws/ui");
  state.ws = ws;

  ws.onopen = () => setStatus("调度运行中", "green");
  ws.onmessage = (ev) => {
    try { render(JSON.parse(ev.data)); } catch (err) { console.error(err); }
  };
  ws.onclose = () => {
    setStatus("连接已断开", "gray");
    clearTimeout(state.reconnectTimer);
    state.reconnectTimer = setTimeout(connectWS, 2000);
  };
  ws.onerror = () => { try { ws.close(); } catch (e) { /* ignore */ } };
}

function setStatus(text, color) {
  const el = $("#system-status");
  if (!el) return;
  el.textContent = text;
  el.className = "pill pill-" + color;
}

/* ------------------------------------------------------------------ */
/* 渲染                                                                */
/* ------------------------------------------------------------------ */

function render(snap) {
  state.snap = snap;
  if (snap.map_rev !== undefined && snap.map_rev !== state.mapRev) {
    const firstSnapshot = state.mapRev === null;
    state.mapRev = snap.map_rev;
    if (!firstSnapshot) reloadMapConfig();
  }
  $("#map-empty").style.display = "none";
  renderStatus(snap);
  renderTasks(snap);
  renderRobots(snap);
  renderEvents(snap);
  drawMap();
}

async function reloadMapConfig() {
  try {
    state.config = await fetchJSON("/api/config");
    populateStations();
    loadMapImage();
    fitView();
    toast("中控地图已更新");
  } catch (err) {
    toast("刷新中控地图失败：" + err.message, true);
  }
}

async function applyCurrentMapToScheduler() {
  const map = state.config && state.config.map;
  const name = map && map.uploaded_map;
  if (!name) {
    toast("中控还没有上传地图，无法更新调度路网", true);
    return;
  }
  const ok = confirm(
    `确认把地图 ${name} 的 routes.json / stations.json 应用为调度路网？\n\n`
    + "要求当前没有进行中的任务，且所有在线小车处于待命/停止状态。\n"
    + "应用后各车需要重新从车端 Web 拉取地图包，graph_version 不会改变。",
  );
  if (!ok) return;
  const result = await postJSON(
    "/api/maps/" + encodeURIComponent(name) + "/apply");
  await reloadMapConfig();
  const snap = await fetchJSON("/api/state");
  render(snap);
  toast(result.message);
}

function renderStatus(snap) {
  if (snap.emergency) {
    setStatus("紧急停止", "red");
  } else if (snap.paused) {
    setStatus("调度已暂停", "orange");
  } else {
    setStatus("调度运行中", "green");
  }
  $("#graph-version").textContent = "配置 " + (snap.graph_version || "—");

  $("#btn-pause").disabled = snap.paused || snap.emergency;
  $("#btn-resume").disabled = !snap.paused && !snap.emergency;

  const active = (snap.tasks || []).filter((t) => ACTIVE_TASK.has(t.status)).length;
  const online = (snap.robots || []).filter((r) => r.connected).length;
  $("#task-count").textContent = active + " 个进行中";
  $("#robot-count").textContent = online + "/" + (snap.robots || []).length + " 在线";
}

function renderTasks(snap) {
  const tasks = (snap.tasks || []).slice().sort((a, b) => {
    const aa = ACTIVE_TASK.has(a.status) ? 1 : 0;
    const bb = ACTIVE_TASK.has(b.status) ? 1 : 0;
    if (aa !== bb) return bb - aa;
    return b.created_at - a.created_at;
  }).slice(0, 30);

  $("#task-list").innerHTML = tasks.map((t) => taskCard(t, snap)).join("");
}

function taskCard(t, snap) {
  const isMove = t.kind === "MOVE";
  const title = taskTitle(t);
  const st = TASK_STATUS[t.status] || [t.status, "gray"];
  const robot = (snap.robots || []).find((r) => r.id === t.robot_id);
  const subs = [];
  if (robot) subs.push(robot.name);
  if (t.message) subs.push(t.message);
  if (isMove) subs.push("自动返回待命点");
  const sub = subs.join(" · ") || "等待调度分配";

  const actions = [];
  if (!isMove && t.status === "LOADING") {
    actions.push('<button class="btn" data-action="confirm-load" data-id="' + esc(t.id) + '">确认装载</button>');
  }
  if (!isMove && ACTIVE_TASK.has(t.status)) {
    actions.push('<button class="btn" data-action="cancel-task" data-id="' + esc(t.id) + '">取消</button>');
  }

  return (
    '<div class="item">' +
      '<div class="item-top">' +
        '<span class="task-id">' + esc(t.id) + "</span>" +
        '<span class="badge badge-' + st[1] + '">' + esc(st[0]) + "</span>" +
      "</div>" +
      '<div class="item-title">' + esc(title) + "</div>" +
      '<div class="item-sub">' + esc(sub) + "</div>" +
      (actions.length ? '<div class="item-actions">' + actions.join("") + "</div>" : "") +
    "</div>"
  );
}

function renderRobots(snap) {
  const robots = snap.robots || [];
  $("#robot-list").innerHTML = robots.map((r) => robotCard(r, snap)).join("");
}

function robotCard(r, snap) {
  const task = r.task_id ? (snap.tasks || []).find((t) => t.id === r.task_id) : null;
  const modeLabel = MODE_LABEL[r.mode] || r.mode;
  const navLabel = NAV_LABEL[r.nav_state] || r.nav_state;
  let nodeText = r.current_node ? nodeLabel(r.current_node) : "未知";
  if (!r.localized) {
    nodeText = "未定位";
  } else if (r.current_node && r.node_source === "NEAREST") {
    const dist = Number(r.node_distance);
    if (Number.isFinite(dist) && dist > 0.05) {
      nodeText += " · " + dist.toFixed(1) + "m";
    }
  }
  const taskText = task ? (task.id + " " + taskTitle(task)) : "—";
  const battery = Number.isFinite(Number(r.battery_voltage))
    ? Number(r.battery_voltage).toFixed(1) + "V"
    : "—";
  let permit = task && task.path && task.path.length
    ? r.permit_index + "/" + Math.max(0, task.path.length - 1)
    : "—";
  const leaseLeft = r.lease_remaining_sec == null ? NaN : Number(r.lease_remaining_sec);
  if (permit !== "—" && Number.isFinite(leaseLeft)) {
    permit += " · 租约剩 " + leaseLeft.toFixed(1) + "s";
  }
  const dotClass = "mode-" + String(r.mode || "offline").toLowerCase();
  const cls = !r.connected ? "robot-offline" : (r.mode === "FAULT" ? "robot-fault" : "");
  const last = r.connected ? ("心跳 " + ago(r.last_seen)) : "离线，保留最后占用";
  let alert = (r.mode === "FAULT" || r.nav_state === "BLOCKED") ? " · 需要处理" : "";
  if (r.yield_requested) {
    alert += " · 等待让路";
  }
  if (r.authority === "local") {
    alert += " · 车端已抢占控制权";
  }

  const localLocked = r.authority === "local";
  const lockTip = localLocked
    ? " 小车端已在车机 Web 上抢占控制权，请先在小车端“释放控制权”"
    : "";
  const actions = [
    '<button class="btn" data-action="takeover" data-id="' + esc(r.id) + '"' +
      (r.connected && !localLocked ? "" : " disabled") +
      ' title="' + esc(lockTip || "接管后调度器不再控制该车") + '">抢占控制权</button>',
    '<button class="btn" data-action="clear" data-id="' + esc(r.id) + '"' +
      (localLocked ? " disabled" : "") +
      ' title="' + esc(lockTip || "清除旧占用并交回调度") + '">清除占用</button>',
    r.connected ? '<button class="btn" data-action="block" data-id="' + esc(r.id) + '">模拟阻塞</button>' : "",
  ].join("");

  return (
    '<div class="item ' + cls + '">' +
      '<div class="item-top">' +
        '<span class="robot-name"><i class="dot ' + dotClass + '"></i>' + esc(r.name || r.id) + "</span>" +
        '<span class="badge badge-' + modeBadge(r.mode) + '">' + esc(modeLabel) + "</span>" +
      "</div>" +
      '<div class="robot-grid">' +
        "<span>状态</span><b>" + esc(navLabel) + "</b>" +
        "<span>位置</span><b>" + esc(nodeText) + "</b>" +
        "<span>任务</span><b>" + esc(taskText) + "</b>" +
        "<span>许可</span><b>" + esc(permit) + "</b>" +
        "<span>电量</span><b>" + esc(battery) + "</b>" +
        "<span>连接</span><b>" + esc(last) + "</b>" +
        "<span>控制权</span><b>" + (localLocked
          ? '<span class="badge badge-red">车端本地锁</span>'
          : '<span class="badge badge-blue">可接管</span>') + "</b>" +
      "</div>" +
      '<div class="item-sub">' + esc((r.last_event || "等待事件") + alert) + "</div>" +
      '<div class="item-actions">' + actions + "</div>" +
    "</div>"
  );
}

function modeBadge(mode) {
  if (mode === "FLEET") return "blue";
  if (mode === "LOCAL") return "orange";
  if (mode === "SAFE") return "orange";
  if (mode === "FAULT") return "red";
  return "gray";
}

function renderEvents(snap) {
  const events = (snap.events || []).slice(-80).reverse();
  $("#event-log").innerHTML = events.map((e) => {
    const cls = eventClass(e.event);
    const robot = e.robot_id ? "[" + e.robot_id + "]" : "";
    return (
      '<div class="ev ' + cls + '">' +
        '<span class="ev-time">' + esc(fmtTime(e.ts)) + "</span>" +
        '<span class="ev-robot">' + esc(robot) + "</span>" +
        esc(e.event) + " " + esc(e.detail || "") +
      "</div>"
    );
  }).join("");
}

function eventClass(ev) {
  if (["FAILED", "OFFLINE", "EMERGENCY_STOP", "DEVIATED", "LEASE_LOST",
       "POSITION_MISMATCH", "POSITION_CONFLICT", "AUTHORITY_DENIED"].includes(ev)) return "ev-bad";
  if (["TASK_DONE", "ARRIVED_DROPOFF", "ONLINE", "CLEAR_UNKNOWN",
       "YIELD", "AUTHORITY_RELEASED"].includes(ev)) return "ev-good";
  if (["PAUSED", "BLOCKED", "WAITING_PERMIT", "WAIT_ROUTE",
       "TASK_CANCELLED", "POSITION_UNKNOWN", "YIELD_REQUEST",
       "YIELD_NO_TARGET", "AUTHORITY_LOCAL"].includes(ev)) return "ev-warn";
  return "";
}

/* ------------------------------------------------------------------ */
/* 操作                                                                */
/* ------------------------------------------------------------------ */

async function createTask() {
  const pickup = $("#pickup").value;
  const dropoff = $("#dropoff").value;
  const priority = Number($("#priority").value);
  if (!pickup || !dropoff) return toast("请选择取餐点和送达点", true);
  if (pickup === dropoff) return toast("取餐点和送达点不能相同", true);

  const btn = $("#btn-create");
  btn.disabled = true;
  try {
    const res = await postJSON("/api/tasks", { pickup, dropoff, priority });
    if (res.state) render(res.state);
    toast("任务 " + res.task_id + " 已创建");
  } catch (err) {
    toast("创建失败：" + err.message, true);
  } finally {
    btn.disabled = false;
  }
}

async function onTaskAction(ev) {
  const btn = ev.target.closest("button[data-action]");
  if (!btn) return;
  const id = btn.dataset.id;
  const action = btn.dataset.action;

  if (action === "cancel-task" && !confirm("确定取消任务 " + id + "？")) return;

  btn.disabled = true;
  try {
    let res;
    if (action === "confirm-load") {
      res = await postJSON("/api/tasks/" + encodeURIComponent(id) + "/confirm_load");
      toast("已确认装载，小车前往送达点");
    } else if (action === "cancel-task") {
      res = await postJSON("/api/tasks/" + encodeURIComponent(id) + "/cancel");
      toast("任务已取消");
    }
    if (res && res.state) render(res.state);
  } catch (err) {
    toast("操作失败：" + err.message, true);
  } finally {
    btn.disabled = false;
  }
}

async function onRobotAction(ev) {
  const btn = ev.target.closest("button[data-action]");
  if (!btn) return;
  const id = btn.dataset.id;
  const action = btn.dataset.action;

  if (action === "takeover" && !confirm("确认抢占 " + id + " 的控制权？抢占后调度器不再控制该车；若小车端已本地抢占，需先在车机 Web 上释放。")) return;
  if (action === "clear" && !confirm("清除 " + id + " 的旧占用并交回调度？清除后会以车端实时上报的节点重新登记位置。")) return;

  btn.disabled = true;
  try {
    let res;
    if (action === "takeover") {
      res = await postJSON("/api/robots/" + encodeURIComponent(id) + "/takeover");
      toast("已切换为人工驾驶");
    } else if (action === "clear") {
      res = await postJSON("/api/robots/" + encodeURIComponent(id) + "/clear_unknown");
      toast("已清除占用");
    } else if (action === "block") {
      res = await postJSON("/api/debug/block/" + encodeURIComponent(id));
      toast("已发送模拟阻塞 10 秒");
    }
    if (res && res.state) render(res.state);
  } catch (err) {
    toast("操作失败：" + err.message, true);
  } finally {
    btn.disabled = false;
  }
}

async function runButton(btn, fn) {
  btn.disabled = true;
  try {
    await fn();
  } catch (err) {
    toast("操作失败：" + err.message, true);
  } finally {
    btn.disabled = false;
  }
}

/* ------------------------------------------------------------------ */
/* 工具                                                                */
/* ------------------------------------------------------------------ */

function toast(msg, isError) {
  const el = $("#toast");
  el.textContent = msg;
  el.className = "toast show" + (isError ? " error" : "");
  clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(() => { el.className = "toast"; }, 3200);
}

function esc(value) {
  return String(value == null ? "" : value).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function fmtTime(ts) {
  const d = new Date(Number(ts) * 1000);
  if (Number.isNaN(d.getTime())) return "--:--:--";
  return d.toLocaleTimeString("zh-CN", { hour12: false });
}

function ago(ts) {
  if (!ts) return "—";
  const sec = Math.max(0, Date.now() / 1000 - Number(ts));
  if (sec < 2) return "刚刚";
  if (sec < 60) return Math.round(sec) + "秒前";
  return Math.round(sec / 60) + "分钟前";
}

function stationLabel(name) {
  const st = (state.config && state.config.stations || []).find((s) => s.name === name);
  return st ? st.display : (name || "—");
}

function nodeLabel(name) {
  if (!name) return "—";
  const node = (state.config && state.config.nodes || []).find((n) => n.name === name);
  if (node && node.station) return stationLabel(node.station);
  if (node && node.type === "parking") return node.label || "待命位";
  if (node && node.type === "passing_bay") return node.label || "避让点";
  return name;
}

function taskTitle(t) {
  if (t.kind === "MOVE") {
    const target = t.path && t.path.length ? nodeLabel(t.path[t.path.length - 1]) : "待命点";
    return (t.move_reason === "YIELD" ? "让路 → " : "回位 → ") + target;
  }
  return stationLabel(t.pickup) + " → " + stationLabel(t.dropoff);
}

function populateStations() {
  const stations = (state.config && state.config.stations) || [];
  const options = stations.map((s) =>
    '<option value="' + esc(s.name) + '">' + esc(s.display || s.name) + "</option>"
  ).join("");
  $("#pickup").innerHTML = options;
  $("#dropoff").innerHTML = options;

  const kitchen = stations.find((s) => s.name === "kitchen");
  const table = stations.find((s) => s.name === "table1") || stations.find((s) => s.name !== (kitchen && kitchen.name));
  if (kitchen) $("#pickup").value = kitchen.name;
  if (table) $("#dropoff").value = table.name;
}

function loadMapImage() {
  const map = state.config && state.config.map;
  if (!map || !map.image) {
    state.mapImage = null;
    drawMap();
    return;
  }
  const img = new Image();
  img.onload = () => { state.mapImage = img; drawMap(); };
  img.onerror = () => { state.mapImage = null; drawMap(); };
  // 中控地图仓库返回的是 /maps/<name>/preview.png，绝对路径直接使用。
  img.src = /^(https?:)?\//.test(map.image) ? map.image : "/static/" + map.image;
}

/* ------------------------------------------------------------------ */
/* 画布                                                                */
/* ------------------------------------------------------------------ */

function resizeCanvas() {
  const canvas = $("#map");
  if (!canvas) return;
  const wrap = canvas.parentElement;
  const rect = wrap.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  state.dpr = dpr;
  state.cssW = Math.max(320, rect.width);
  state.cssH = Math.max(280, rect.height);
  canvas.width = Math.round(state.cssW * dpr);
  canvas.height = Math.round(state.cssH * dpr);
  canvas.style.width = state.cssW + "px";
  canvas.style.height = state.cssH + "px";
  if (state.config && !state.view.userAdjusted) fitView();
  drawMap();
}

function displayNodes() {
  const overlay = state.config && state.config.map && state.config.map.overlay;
  const routeNodes = overlay && overlay.routes && overlay.routes.nodes;
  if (Array.isArray(routeNodes) && routeNodes.length) return routeNodes;
  return (state.config && state.config.nodes) || [];
}

function fitView() {
  const nodes = displayNodes();
  if (!nodes.length) return;
  const xs = nodes.map((n) => Number(n.x));
  const ys = nodes.map((n) => Number(n.y));
  const pad = 1.2;
  const minX = Math.min(...xs) - pad;
  const maxX = Math.max(...xs) + pad;
  const minY = Math.min(...ys) - pad;
  const maxY = Math.max(...ys) + pad;
  const w = Math.max(1, state.cssW);
  const h = Math.max(1, state.cssH);
  const scale = Math.min(w / (maxX - minX), h / (maxY - minY)) * 0.9;
  state.view.scale = scale;
  state.view.offsetX = w / 2 - ((minX + maxX) / 2) * scale;
  state.view.offsetY = h / 2 + ((minY + maxY) / 2) * scale;
  state.view.initialized = true;
  state.view.userAdjusted = false;
  drawMap();
}

function w2s(x, y) {
  return [state.view.offsetX + x * state.view.scale, state.view.offsetY - y * state.view.scale];
}

function s2w(sx, sy) {
  return [(sx - state.view.offsetX) / state.view.scale, (state.view.offsetY - sy) / state.view.scale];
}

function drawMap() {
  const canvas = $("#map");
  if (!canvas) return;
  const ctx = canvas.getContext("2d");
  ctx.setTransform(state.dpr, 0, 0, state.dpr, 0, 0);
  ctx.clearRect(0, 0, state.cssW, state.cssH);
  ctx.fillStyle = "#f8fafc";
  ctx.fillRect(0, 0, state.cssW, state.cssH);

  if (!state.config) return;

  if (state.mapImage) drawMapImage(ctx);
  drawGrid(ctx);
  const overlay = state.config.map && state.config.map.overlay;
  if (overlay) {
    drawUploadedOverlay(ctx, overlay);
  } else {
    drawEdges(ctx);
    drawNodes(ctx);
  }
  drawTaskPaths(ctx);
  drawRobots(ctx);
}

// 中控当前地图包里的站点/路网。它只影响显示；调度仍使用启动时的 CONFIG。
function drawUploadedOverlay(ctx, overlay) {
  const routes = overlay.routes || {};
  const stations = overlay.stations || [];
  const nodes = routes.nodes || [];
  const nodeMap = {};
  for (const n of nodes) nodeMap[n.name] = n;

  for (const e of routes.edges || []) {
    const a = nodeMap[e.a];
    const b = nodeMap[e.b];
    if (!a || !b) continue;
    const pts = [[Number(a.x), Number(a.y)]];
    for (const p of e.via || []) pts.push([Number(p[0]), Number(p[1])]);
    pts.push([Number(b.x), Number(b.y)]);
    drawPolyline(ctx, pts, "rgba(203, 213, 225, 0.95)", 2);
  }

  for (const n of nodes) {
    const [sx, sy] = w2s(Number(n.x), Number(n.y));
    ctx.beginPath();
    ctx.arc(sx, sy, 3, 0, Math.PI * 2);
    ctx.fillStyle = "#9333ea";
    ctx.fill();
  }

  for (const st of stations) {
    const [sx, sy] = w2s(Number(st.x), Number(st.y));
    ctx.beginPath();
    ctx.arc(sx, sy, 8, 0, Math.PI * 2);
    ctx.fillStyle = "#2563eb";
    ctx.fill();
    ctx.lineWidth = 2;
    ctx.strokeStyle = "#ffffff";
    ctx.stroke();
    drawLabel(ctx, st.name || "站点", sx, sy - 18, "#0f172a", 12);
  }
}

function drawMapImage(ctx) {
  const map = state.config.map;
  if (!map || !map.resolution) return;
  const res = Number(map.resolution);
  const ox = Number((map.origin && map.origin[0]) || 0);
  const oy = Number((map.origin && map.origin[1]) || 0);
  const img = state.mapImage;
  const [x0, y0] = w2s(ox, oy + img.height * res);
  const w = img.width * res * state.view.scale;
  const h = img.height * res * state.view.scale;
  ctx.save();
  ctx.globalAlpha = 0.62;
  ctx.drawImage(img, x0, y0, w, h);
  ctx.restore();
}

function drawGrid(ctx) {
  if (state.view.scale < 5) return;
  const nodes = displayNodes();
  if (!nodes.length) return;
  const xs = nodes.map((n) => Number(n.x));
  const ys = nodes.map((n) => Number(n.y));
  const minX = Math.min(...xs) - 1;
  const maxX = Math.max(...xs) + 1;
  const minY = Math.min(...ys) - 1;
  const maxY = Math.max(...ys) + 1;
  const step = state.view.scale > 70 ? 1 : 2;

  const [sx0] = w2s(minX, 0);
  const [sx1] = w2s(maxX, 0);
  const [, syTop] = w2s(0, maxY);
  const [, syBottom] = w2s(0, minY);

  ctx.save();
  ctx.strokeStyle = "#e6edf6";
  ctx.lineWidth = 1;
  ctx.fillStyle = "#94a3b8";
  ctx.font = "10px ui-monospace, Consolas, monospace";
  ctx.textAlign = "left";
  ctx.textBaseline = "top";

  for (let x = Math.ceil(minX / step) * step; x <= maxX; x += step) {
    const [sx] = w2s(x, 0);
    ctx.beginPath();
    ctx.moveTo(sx, syTop);
    ctx.lineTo(sx, syBottom);
    ctx.stroke();
    ctx.fillText(x.toFixed(0) + "m", sx + 3, syBottom + 3);
  }
  for (let y = Math.ceil(minY / step) * step; y <= maxY; y += step) {
    const [, sy] = w2s(0, y);
    ctx.beginPath();
    ctx.moveTo(sx0, sy);
    ctx.lineTo(sx1, sy);
    ctx.stroke();
    ctx.fillText(y.toFixed(0) + "m", sx0 + 3, sy + 2);
  }
  ctx.restore();
}

function drawEdges(ctx) {
  const reserved = (state.snap && state.snap.reservations && state.snap.reservations.edges) || {};
  const nodeMap = nodeMapByName();

  for (const e of state.config.edges || []) {
    const a = nodeMap[e.a];
    const b = nodeMap[e.b];
    if (!a || !b) continue;

    const pts = [[a.x, a.y]];
    for (const p of e.via || []) pts.push([Number(p[0]), Number(p[1])]);
    pts.push([b.x, b.y]);

    const key = [e.a, e.b].sort().join("|");
    const isReserved = Boolean(reserved[key]);

    drawPolyline(ctx, pts, "#ffffff", isReserved ? 8 : 5);
    drawPolyline(ctx, pts, isReserved ? "#ef4444" : "#cbd5e1", isReserved ? 4 : 2);

    if (e.direction && e.direction !== "both") {
      const [mx, my] = w2s((a.x + b.x) / 2, (a.y + b.y) / 2);
      let ang = Math.atan2(-(b.y - a.y), b.x - a.x);
      if (e.direction === "b_to_a") ang += Math.PI;
      drawArrowHead(ctx, mx, my, ang, isReserved ? "#ef4444" : "#94a3b8");
    }
  }
}

function drawTaskPaths(ctx) {
  if (!state.snap) return;
  const nodeMap = nodeMapByName();
  const tasks = (state.snap.tasks || []).filter((t) =>
    ["ASSIGNED", "DELIVERING", "REPOSITION"].includes(t.status) &&
    t.points && t.points.length > 1
  );

  ctx.save();
  for (const t of tasks) {
    ctx.setLineDash([8, 8]);
    drawPolyline(ctx, t.points, "#2563eb", 3);
    ctx.setLineDash([]);

    const permitNode = t.path && t.path[t.permit_index];
    const n = nodeMap[permitNode];
    if (n) {
      const [sx, sy] = w2s(n.x, n.y);
      ctx.beginPath();
      ctx.arc(sx, sy, 11, 0, Math.PI * 2);
      ctx.strokeStyle = "#f59e0b";
      ctx.lineWidth = 2;
      ctx.stroke();
    }
  }
  ctx.restore();
}

function drawNodes(ctx) {
  const stationByNode = {};
  for (const st of state.config.stations || []) stationByNode[st.node] = st.display;

  for (const n of state.config.nodes || []) {
    const [sx, sy] = w2s(Number(n.x), Number(n.y));

    if (n.type === "station") {
      const isCharger = /charger|充电/i.test(n.station || "") || /充电/.test(stationByNode[n.name] || "");
      ctx.beginPath();
      ctx.arc(sx, sy, 9, 0, Math.PI * 2);
      ctx.fillStyle = isCharger ? "#f59e0b" : "#2563eb";
      ctx.fill();
      ctx.lineWidth = 2.5;
      ctx.strokeStyle = "#ffffff";
      ctx.stroke();
      drawLabel(ctx, stationByNode[n.name] || n.name, sx, sy - 20, "#0f172a");
    } else if (n.type === "passing_bay") {
      ctx.beginPath();
      ctx.arc(sx, sy, 7, 0, Math.PI * 2);
      ctx.fillStyle = "#16a34a";
      ctx.fill();
      ctx.lineWidth = 2;
      ctx.strokeStyle = "#ffffff";
      ctx.stroke();
      drawLabel(ctx, n.label || "避让", sx, sy + 20, "#166534");
    } else if (n.type === "parking") {
      ctx.beginPath();
      ctx.arc(sx, sy, 6, 0, Math.PI * 2);
      ctx.fillStyle = "#0ea5e9";
      ctx.fill();
      ctx.lineWidth = 2;
      ctx.strokeStyle = "#ffffff";
      ctx.stroke();
      drawLabel(ctx, n.label || "待命", sx, sy + 18, "#0369a1", 10);
    } else {
      ctx.beginPath();
      ctx.arc(sx, sy, 3.5, 0, Math.PI * 2);
      ctx.fillStyle = "#94a3b8";
      ctx.fill();
      if (state.view.scale > 62) {
        drawLabel(ctx, n.name, sx, sy + 14, "#64748b", 10);
      }
    }

  }
}

function drawRobots(ctx) {
  if (!state.snap) return;
  const nodeMap = nodeMapByName();

  for (const r of state.snap.robots || []) {
    let x = Number(r.pose && r.pose.x);
    let y = Number(r.pose && r.pose.y);
    if (!Number.isFinite(x) || !Number.isFinite(y) ||
        (Math.abs(x) < 1e-6 && Math.abs(y) < 1e-6 && r.current_node && r.current_node !== "n1")) {
      const n = nodeMap[r.current_node];
      if (n) { x = Number(n.x); y = Number(n.y); }
    }
    if (!Number.isFinite(x) || !Number.isFinite(y)) continue;

    const [sx, sy] = w2s(x, y);
    const color = MODE_COLOR[r.mode] || MODE_COLOR.OFFLINE;
    const alert = r.mode === "FAULT" || r.nav_state === "BLOCKED";

    ctx.beginPath();
    ctx.arc(sx, sy + 2, 13, 0, Math.PI * 2);
    ctx.fillStyle = "rgba(15, 23, 42, 0.18)";
    ctx.fill();

    ctx.beginPath();
    ctx.arc(sx, sy, 12, 0, Math.PI * 2);
    ctx.fillStyle = color;
    ctx.fill();
    ctx.lineWidth = 3;
    ctx.strokeStyle = "#ffffff";
    ctx.stroke();

    const yaw = Number(r.pose && r.pose.yaw) || 0;
    const ang = -yaw;
    ctx.beginPath();
    ctx.moveTo(sx, sy);
    ctx.lineTo(sx + Math.cos(ang) * 22, sy + Math.sin(ang) * 22);
    ctx.strokeStyle = color;
    ctx.lineWidth = 4;
    ctx.lineCap = "round";
    ctx.stroke();

    if (state.selectedRobot === r.id) {
      ctx.beginPath();
      ctx.arc(sx, sy, 18, 0, Math.PI * 2);
      ctx.strokeStyle = "#0f172a";
      ctx.lineWidth = 2;
      ctx.stroke();
    }

    if (alert) {
      ctx.beginPath();
      ctx.arc(sx, sy, 17, 0, Math.PI * 2);
      ctx.strokeStyle = "#dc2626";
      ctx.lineWidth = 2.5;
      ctx.setLineDash([4, 3]);
      ctx.stroke();
      ctx.setLineDash([]);
      drawLabel(ctx, "!", sx + 20, sy - 16, "#dc2626", 16);
    }

    drawLabel(ctx, r.name || r.id, sx, sy - 22, "#0f172a", 12);
    if (!r.connected) {
      drawLabel(ctx, "离线", sx, sy + 22, "#dc2626", 10);
    }
  }
}

function drawPolyline(ctx, points, color, width) {
  if (!points || points.length < 2) return;
  ctx.save();
  ctx.beginPath();
  points.forEach((p, i) => {
    const [sx, sy] = w2s(Number(p[0]), Number(p[1]));
    if (i === 0) ctx.moveTo(sx, sy);
    else ctx.lineTo(sx, sy);
  });
  ctx.strokeStyle = color;
  ctx.lineWidth = width;
  ctx.lineCap = "round";
  ctx.lineJoin = "round";
  ctx.stroke();
  ctx.restore();
}

function drawArrowHead(ctx, x, y, angle, color) {
  const size = 7;
  ctx.save();
  ctx.translate(x, y);
  ctx.rotate(angle);
  ctx.beginPath();
  ctx.moveTo(size, 0);
  ctx.lineTo(-size * 0.7, size * 0.6);
  ctx.lineTo(-size * 0.7, -size * 0.6);
  ctx.closePath();
  ctx.fillStyle = color;
  ctx.fill();
  ctx.restore();
}

function drawLabel(ctx, text, x, y, color, size) {
  ctx.save();
  ctx.font = "700 " + (size || 12) + "px -apple-system, 'Microsoft YaHei', sans-serif";
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  ctx.lineWidth = 4;
  ctx.strokeStyle = "rgba(255,255,255,0.96)";
  ctx.strokeText(text, x, y);
  ctx.fillStyle = color || "#0f172a";
  ctx.fillText(text, x, y);
  ctx.restore();
}

function nodeMapByName() {
  const map = {};
  for (const n of (state.config && state.config.nodes) || []) {
    map[n.name] = { x: Number(n.x), y: Number(n.y), type: n.type, station: n.station };
  }
  return map;
}

/* ------------------------------------------------------------------ */
/* 缩放 / 平移 / 选中                                                   */
/* ------------------------------------------------------------------ */

function onWheel(ev) {
  ev.preventDefault();
  const canvas = $("#map");
  const rect = canvas.getBoundingClientRect();
  const mx = ev.clientX - rect.left;
  const my = ev.clientY - rect.top;
  const [wx, wy] = s2w(mx, my);
  const factor = ev.deltaY < 0 ? 1.12 : 0.89;
  const next = Math.max(4, Math.min(500, state.view.scale * factor));
  state.view.scale = next;
  state.view.userAdjusted = true;
  state.view.offsetX = mx - wx * next;
  state.view.offsetY = my + wy * next;
  drawMap();
}

function onMouseDown(ev) {
  if (ev.button !== 0) return;
  state.dragging = true;
  state.moved = false;
  state.dragStart = { x: ev.clientX, y: ev.clientY };
  state.viewStart = { x: state.view.offsetX, y: state.view.offsetY };
}

function onMouseMove(ev) {
  if (!state.dragging) return;
  const dx = ev.clientX - state.dragStart.x;
  const dy = ev.clientY - state.dragStart.y;
  if (Math.abs(dx) + Math.abs(dy) > 3) {
    state.moved = true;
    state.view.userAdjusted = true;
  }
  state.view.offsetX = state.viewStart.x + dx;
  state.view.offsetY = state.viewStart.y + dy;
  drawMap();
}

function onMouseUp() {
  state.dragging = false;
}

function onCanvasClick(ev) {
  if (state.moved || !state.snap) return;
  const canvas = $("#map");
  const rect = canvas.getBoundingClientRect();
  const mx = ev.clientX - rect.left;
  const my = ev.clientY - rect.top;

  let best = null;
  let bestD = 24;
  for (const r of state.snap.robots || []) {
    let x = Number(r.pose && r.pose.x);
    let y = Number(r.pose && r.pose.y);
    if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
    const [sx, sy] = w2s(x, y);
    const d = Math.hypot(sx - mx, sy - my);
    if (d < bestD) { bestD = d; best = r.id; }
  }
  state.selectedRobot = best;
  drawMap();
}

"use strict";

const state = {
  layout: null,
  meta: null,
  dirty: false,
  busy: false,
};

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));
const ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ESC[ch]);
}

function toNumber(value) {
  const text = String(value ?? "").trim();
  return text === "" ? NaN : Number(text);
}

function setInput(selector, value) {
  $(selector).value = value === undefined || value === null ? "" : value;
}

function setPill(text, kind) {
  const el = $("#save-state");
  el.textContent = text;
  el.className = "pill pill-" + kind;
}

function showNotice(kind, html) {
  const el = $("#notice");
  el.className = "notice " + kind;
  el.innerHTML = html;
}

function hideNotice() {
  const el = $("#notice");
  el.className = "notice hidden";
  el.innerHTML = "";
}

function markDirty() {
  if (state.layout) state.dirty = true;
}

function tbodyFor(kind) {
  return {
    stations: $("#stations-body"),
    parking: $("#parking-body"),
    passing_bays: $("#bay-body"),
    robots: $("#robot-body"),
  }[kind];
}

function normalizeLayout(layout) {
  const next = layout && typeof layout === "object" ? layout : {};
  next.stations = Array.isArray(next.stations) ? next.stations : [];
  next.parking = Array.isArray(next.parking) ? next.parking : [];
  next.passing_bays = Array.isArray(next.passing_bays) ? next.passing_bays : [];
  next.robots = Array.isArray(next.robots) ? next.robots : [];
  next.settings = next.settings && typeof next.settings === "object" ? next.settings : {};
  next.grid = next.grid && typeof next.grid === "object" ? next.grid : {};
  return next;
}

// ---------------------------------------------------------------------
// 加载 / 渲染
// ---------------------------------------------------------------------
async function loadLayout() {
  setPill("加载中…", "gray");
  hideNotice();
  try {
    const resp = await fetch("/api/layout", { cache: "no-store" });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || ("HTTP " + resp.status));
    state.meta = data;
    state.layout = normalizeLayout(data.layout);
    state.dirty = false;
    renderAll();
    renderMeta();
    setPill(data.save_allowed ? "已加载" : "只读（非本机）",
      data.save_allowed ? "green" : "orange");
    $("#btn-save").disabled = !data.save_allowed;
    $("#btn-validate").disabled = false;
  } catch (err) {
    state.layout = null;
    setPill("加载失败", "red");
    showNotice("error", esc(err.message));
    $("#btn-save").disabled = true;
    $("#btn-validate").disabled = true;
    $("#summary").textContent = "无法读取布局文件。";
  }
}

function renderMeta() {
  const meta = state.meta;
  if (!meta) return;
  $("#path-info").textContent =
    "布局 " + meta.layout_path + " · 生成 " + meta.generated_path;
  $("#path-info").title = $("#path-info").textContent;

  const parts = [];
  if (!meta.running_matches) {
    parts.push(
      "<b>当前中控读取的不是这个生成配置。</b> 中控: <code>" +
      esc(meta.running_config) + "</code>；保存写入: <code>" +
      esc(meta.generated_path) + "</code>。重启时请让 FLEET_CONFIG " +
      "指向生成文件，或直接使用 start_demo.bat。");
  }
  if (!meta.save_allowed) {
    const port = location.port ? ":" + location.port : "";
    parts.push(
      "<b>只读模式：</b>布局保存只允许在中控本机操作。请在 Windows " +
      "本机打开 <code>http://127.0.0.1" + esc(port) + "/layout</code>。");
  }
  if (parts.length) {
    showNotice(meta.save_allowed ? "warn" : "error", parts.join("<br>"));
  }
}

function renderAll() {
  const layout = state.layout;
  const grid = layout.grid || {};
  setInput("#version", layout.version || "");
  setInput("#grid-cols", grid.cols ?? 9);
  setInput("#grid-rows", grid.rows ?? 7);
  setInput("#grid-sx", grid.spacing_x ?? 2);
  setInput("#grid-sy", grid.spacing_y ?? 2);
  setInput("#grid-ox", grid.origin_x ?? 0);
  setInput("#grid-oy", grid.origin_y ?? 0);
  renderRowsOnly();
  renderSettings();
  $("#summary").textContent = "点“验证”查看生成结果。";
}

function renderRowsOnly() {
  const layout = state.layout;
  $("#stations-body").innerHTML = layout.stations.map(stationRow).join("");
  $("#parking-body").innerHTML = layout.parking.map(parkingRow).join("");
  $("#bay-body").innerHTML = layout.passing_bays.map(bayRow).join("");
  $("#robot-body").innerHTML = layout.robots.map(robotRow).join("");
  renderParkingOptions();
}

function renderSettings() {
  const settings = state.layout.settings || {};
  $("#set-fair").checked = Boolean(settings.fair_assignment);
  $("#set-auto-yield").checked = settings.auto_yield_any_node !== false;
  setInput("#set-fair-tolerance", settings.fairness_tolerance ?? 0);
  setInput("#set-auto-load", settings.auto_load_sec ?? 4);
  setInput("#set-lease", settings.lease_sec ?? 10);
  setInput("#set-lookahead", settings.lookahead_nodes ?? 3);
  setInput("#set-heartbeat", settings.heartbeat_timeout_sec ?? 6);
  setInput("#set-blocked", settings.blocked_fault_sec ?? 30);
  setInput("#set-node-dist", settings.node_report_max_dist ?? 1);
}

function renderParkingOptions() {
  const names = (state.layout.parking || [])
    .map((point) => point && point.name)
    .filter(Boolean);
  $("#parking-options").innerHTML = names
    .map((name) => `<option value="${esc(name)}"></option>`)
    .join("");
}

function modeOf(point) {
  return Array.isArray(point.at) ? "at" : "xy";
}

function atValue(point, index) {
  return Array.isArray(point.at) ? point.at[index] : "";
}

function xyValue(point, key) {
  return point[key] === undefined || point[key] === null ? "" : point[key];
}

function stagingValue(point) {
  if (Array.isArray(point.staging)) return point.staging.join(",");
  return point.staging || "";
}

function posEditor(point) {
  const mode = modeOf(point);
  const atHidden = mode === "xy" ? " hidden" : "";
  const xyHidden = mode === "at" ? " hidden" : "";
  return `<div class="pos-editor">
    <select data-field="mode">
      <option value="at"${mode === "at" ? " selected" : ""}>格点</option>
      <option value="xy"${mode === "xy" ? " selected" : ""}>坐标</option>
    </select>
    <span class="pos-fields at-fields${atHidden}">
      <input data-field="col" type="number" step="1" value="${esc(atValue(point, 0))}" placeholder="列">
      <span class="sep">,</span>
      <input data-field="row" type="number" step="1" value="${esc(atValue(point, 1))}" placeholder="行">
    </span>
    <span class="pos-fields xy-fields${xyHidden}">
      <input data-field="x" type="number" step="0.1" value="${esc(xyValue(point, "x"))}" placeholder="x 米">
      <span class="sep">,</span>
      <input data-field="y" type="number" step="0.1" value="${esc(xyValue(point, "y"))}" placeholder="y 米">
    </span>
  </div>`;
}

function stationRow(point, index) {
  return `<tr data-kind="stations" data-index="${index}">
    <td><input data-field="name" type="text" value="${esc(point.name || "")}" placeholder="kitchen2"></td>
    <td><input data-field="display" type="text" value="${esc(point.display || "")}" placeholder="厨房2"></td>
    <td>${posEditor(point)}</td>
    <td><input data-field="staging" type="text" value="${esc(stagingValue(point))}" placeholder="自动" title="留空自动；可填节点名，或 列,行"></td>
    <td><button class="btn btn-small row-remove" data-remove>删除</button></td>
  </tr>`;
}

function parkingRow(point, index) {
  return `<tr data-kind="parking" data-index="${index}">
    <td><input data-field="name" type="text" value="${esc(point.name || "")}" placeholder="p5"></td>
    <td>${posEditor(point)}</td>
    <td><button class="btn btn-small row-remove" data-remove>删除</button></td>
  </tr>`;
}

function bayRow(point, index) {
  return `<tr data-kind="passing_bays" data-index="${index}">
    <td><input data-field="name" type="text" value="${esc(point.name || "")}" placeholder="可选"></td>
    <td>${posEditor(point)}</td>
    <td><button class="btn btn-small row-remove" data-remove>删除</button></td>
  </tr>`;
}

function robotRow(robot, index) {
  return `<tr data-kind="robots" data-index="${index}">
    <td><input data-field="id" type="text" value="${esc(robot.id || "")}" placeholder="rb05"></td>
    <td><input data-field="name" type="text" value="${esc(robot.name || "")}" placeholder="小车05"></td>
    <td><input data-field="home" list="parking-options" type="text" value="${esc(robot.home || "")}" placeholder="p5"></td>
    <td><button class="btn btn-small row-remove" data-remove>删除</button></td>
  </tr>`;
}

// ---------------------------------------------------------------------
// 表单 <-> 布局对象
// ---------------------------------------------------------------------
function syncRowsFromDom() {
  if (!state.layout) return;
  syncKind("stations", $("#stations-body"));
  syncKind("parking", $("#parking-body"));
  syncKind("passing_bays", $("#bay-body"));
  syncKind("robots", $("#robot-body"));
}

function syncKind(kind, tbody) {
  const original = state.layout[kind] || [];
  const rows = $$("tr[data-index]", tbody);
  state.layout[kind] = rows.map((tr) => {
    const index = Number(tr.dataset.index);
    const base = original[index] ? { ...original[index] } : {};
    return readRow(kind, tr, base);
  });
}

function field(tr, name) {
  return tr.querySelector(`[data-field="${name}"]`);
}

function parseCell(text) {
  const match = text.match(/^\s*(-?\d+)\s*,\s*(-?\d+)\s*$/);
  return match ? [Number(match[1]), Number(match[2])] : null;
}

function readPosition(tr, point) {
  const mode = field(tr, "mode").value;
  if (mode === "xy") {
    point.x = toNumber(field(tr, "x").value);
    point.y = toNumber(field(tr, "y").value);
    delete point.at;
  } else {
    point.at = [
      toNumber(field(tr, "col").value),
      toNumber(field(tr, "row").value),
    ];
    delete point.x;
    delete point.y;
  }
}

function readRow(kind, tr, point) {
  if (kind === "robots") {
    point.id = field(tr, "id").value.trim();
    const name = field(tr, "name").value.trim();
    if (name) point.name = name; else delete point.name;
    point.home = field(tr, "home").value.trim();
    return point;
  }

  if (kind === "stations") {
    point.name = field(tr, "name").value.trim();
    const display = field(tr, "display").value.trim();
    if (display) point.display = display; else delete point.display;
    readPosition(tr, point);
    const staging = field(tr, "staging").value.trim();
    if (staging) {
      point.staging = parseCell(staging) || staging;
    } else {
      delete point.staging;
    }
    return point;
  }

  if (kind === "parking") {
    point.name = field(tr, "name").value.trim();
    readPosition(tr, point);
    return point;
  }

  if (kind === "passing_bays") {
    const name = field(tr, "name").value.trim();
    if (name) point.name = name; else delete point.name;
    readPosition(tr, point);
  }
  return point;
}

function collectLayout() {
  syncRowsFromDom();
  const layout = state.layout;
  return {
    ...layout,
    version: $("#version").value.trim(),
    grid: {
      cols: toNumber($("#grid-cols").value),
      rows: toNumber($("#grid-rows").value),
      spacing_x: toNumber($("#grid-sx").value),
      spacing_y: toNumber($("#grid-sy").value),
      origin_x: toNumber($("#grid-ox").value),
      origin_y: toNumber($("#grid-oy").value),
    },
    stations: layout.stations,
    parking: layout.parking,
    passing_bays: layout.passing_bays,
    robots: layout.robots,
    settings: {
      ...(layout.settings || {}),
      fair_assignment: $("#set-fair").checked,
      auto_yield_any_node: $("#set-auto-yield").checked,
      fairness_tolerance: toNumber($("#set-fair-tolerance").value),
      auto_load_sec: toNumber($("#set-auto-load").value),
      lease_sec: toNumber($("#set-lease").value),
      lookahead_nodes: toNumber($("#set-lookahead").value),
      heartbeat_timeout_sec: toNumber($("#set-heartbeat").value),
      blocked_fault_sec: toNumber($("#set-blocked").value),
      node_report_max_dist: toNumber($("#set-node-dist").value),
    },
  };
}

function validateClient(layout) {
  const errors = [];
  if (!layout.version) errors.push("版本 version 不能为空");
  if (!layout.stations.length) errors.push("至少需要一个站点");

  const grid = layout.grid;
  if (!Number.isInteger(grid.cols) || grid.cols < 2) {
    errors.push("格子 cols 必须是 >=2 的整数");
  }
  if (!Number.isInteger(grid.rows) || grid.rows < 2) {
    errors.push("格子 rows 必须是 >=2 的整数");
  }
  for (const key of ["spacing_x", "spacing_y"]) {
    if (!(grid[key] > 0)) errors.push("格子 " + key + " 必须大于 0");
  }
  for (const key of ["origin_x", "origin_y"]) {
    if (!Number.isFinite(grid[key])) errors.push("格子 " + key + " 必须是数字");
  }

  const checkPoint = (label, point, nameRequired) => {
    if (nameRequired && !point.name) errors.push(label + " 缺少 name");
    if (Array.isArray(point.at)) {
      if (!Number.isInteger(point.at[0]) || !Number.isInteger(point.at[1])) {
        errors.push(label + " 的列/行必须是整数");
      }
    } else if (!Number.isFinite(point.x) || !Number.isFinite(point.y)) {
      errors.push(label + " 的 x/y 必须是数字");
    }
  };
  layout.stations.forEach((point, i) =>
    checkPoint("站点[" + (i + 1) + "]", point, true));
  layout.parking.forEach((point, i) =>
    checkPoint("待命位[" + (i + 1) + "]", point, true));
  layout.passing_bays.forEach((point, i) =>
    checkPoint("避让点[" + (i + 1) + "]", point, false));
  layout.robots.forEach((robot, i) => {
    if (!robot.id) errors.push("小车[" + (i + 1) + "] 缺少 id");
    if (!robot.home) errors.push("小车[" + (i + 1) + "] 缺少 home");
  });

  const settings = layout.settings;
  for (const key of ["auto_load_sec", "lease_sec", "heartbeat_timeout_sec",
    "blocked_fault_sec", "node_report_max_dist"]) {
    if (!Number.isFinite(settings[key])) {
      errors.push("参数 " + key + " 必须是数字");
    }
  }
  if (!Number.isInteger(settings.lookahead_nodes)
      || settings.lookahead_nodes < 1) {
    errors.push("参数 lookahead_nodes 必须是 >=1 的整数");
  }
  if (!Number.isInteger(settings.fairness_tolerance)
      || settings.fairness_tolerance < 0) {
    errors.push("参数 fairness_tolerance 必须是 >=0 的整数");
  }

  if (errors.length) {
    const shown = errors.slice(0, 8).join("；");
    throw new Error(shown + (errors.length > 8 ? " …" : ""));
  }
}

// ---------------------------------------------------------------------
// 增删行
// ---------------------------------------------------------------------
function uniqueName(prefix, existing) {
  let i = 1;
  while (existing.has(prefix + i)) i += 1;
  return prefix + i;
}

function firstFreeCell() {
  const cols = Math.max(2, Math.floor(toNumber($("#grid-cols").value) || 9));
  const rows = Math.max(2, Math.floor(toNumber($("#grid-rows").value) || 7));
  const sx = toNumber($("#grid-sx").value) || 2;
  const sy = toNumber($("#grid-sy").value) || 2;
  const ox = toNumber($("#grid-ox").value) || 0;
  const oy = toNumber($("#grid-oy").value) || 0;
  const used = new Set();
  for (const kind of ["stations", "parking", "passing_bays"]) {
    for (const point of state.layout[kind] || []) {
      if (Array.isArray(point.at)) {
        used.add(point.at[0] + "," + point.at[1]);
        continue;
      }
      if (!Number.isFinite(point.x) || !Number.isFinite(point.y)) continue;
      const col = Math.round((point.x - ox) / sx);
      const row = Math.round((point.y - oy) / sy);
      const onGrid = Math.abs((point.x - ox) / sx - col) < 1e-6
        && Math.abs((point.y - oy) / sy - row) < 1e-6
        && col >= 0 && col < cols && row >= 0 && row < rows;
      if (onGrid) used.add(col + "," + row);
    }
  }
  for (let row = 0; row < rows; row += 1) {
    for (let col = 0; col < cols; col += 1) {
      if (!used.has(col + "," + row)) return [col, row];
    }
  }
  return [0, 0];
}

function addRow(kind) {
  if (!state.layout) return;
  syncRowsFromDom();
  const existing = new Set();
  for (const key of ["stations", "parking", "passing_bays"]) {
    for (const point of state.layout[key] || []) {
      if (point.name) existing.add(point.name);
    }
  }
  const cell = firstFreeCell();
  let point;
  if (kind === "stations") {
    point = {
      name: uniqueName("station", existing),
      display: "新站点",
      at: cell,
    };
  } else if (kind === "parking") {
    point = { name: uniqueName("p", existing), at: cell };
  } else if (kind === "passing_bays") {
    point = { name: uniqueName("bay", existing), at: cell };
  } else if (kind === "robots") {
    const ids = new Set((state.layout.robots || [])
      .map((robot) => robot.id).filter(Boolean));
    let n = 1;
    while (ids.has("rb" + String(n).padStart(2, "0"))) n += 1;
    const id = "rb" + String(n).padStart(2, "0");
    point = {
      id,
      name: "小车" + String(n).padStart(2, "0"),
      home: (state.layout.parking[0] || {}).name || "",
    };
  } else {
    return;
  }
  state.layout[kind].push(point);
  state.dirty = true;
  renderRowsOnly();
  const body = tbodyFor(kind);
  const input = body && body.querySelector("tr:last-child input");
  if (input) input.focus();
}

function removeRow(tr) {
  if (!tr || !state.layout) return;
  const kind = tr.dataset.kind;
  const index = Number(tr.dataset.index);
  if (!kind || !Number.isInteger(index)) return;
  if (!window.confirm("删除这个点位？")) return;
  syncRowsFromDom();
  state.layout[kind].splice(index, 1);
  state.dirty = true;
  renderRowsOnly();
}

function toggleMode(select) {
  const tr = select.closest("tr");
  if (!tr) return;
  const isAt = select.value === "at";
  tr.querySelector(".at-fields").classList.toggle("hidden", !isAt);
  tr.querySelector(".xy-fields").classList.toggle("hidden", isAt);
  state.dirty = true;
}

// ---------------------------------------------------------------------
// 验证 / 保存
// ---------------------------------------------------------------------
async function submit(kind) {
  if (!state.layout || state.busy) return;
  let layout;
  try {
    layout = collectLayout();
    validateClient(layout);
  } catch (err) {
    setPill("有错误", "red");
    showNotice("error", esc(err.message));
    return;
  }

  state.busy = true;
  setBusy(true);
  try {
    const isSave = kind === "save";
    const resp = await fetch(isSave ? "/api/layout" : "/api/layout/validate", {
      method: isSave ? "PUT" : "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ layout }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || ("HTTP " + resp.status));

    $("#summary").textContent = data.description || JSON.stringify(data, null, 2);
    if (isSave) {
      state.layout = layout;
      state.dirty = false;
      setPill("已保存，等待重启", "orange");
      const mismatch = state.meta && !state.meta.running_matches;
      showNotice(mismatch ? "warn" : "success",
        esc(data.message || "布局已保存") +
        (mismatch
          ? "<br><b>提醒：</b>当前中控读取的不是这个生成文件，请按上面的路径重启。"
          : ""));
    } else {
      setPill("验证通过", "green");
      showNotice("success", "验证通过，可以保存。");
    }
  } catch (err) {
    setPill(kind === "save" ? "保存失败" : "验证失败", "red");
    showNotice("error", esc(err.message));
  } finally {
    state.busy = false;
    setBusy(false);
  }
}

function setBusy(busy) {
  $("#btn-validate").disabled = busy;
  $("#btn-reload").disabled = busy;
  $("#btn-save").disabled = busy
    || !(state.meta && state.meta.save_allowed);
}

function bind() {
  $("#btn-reload").addEventListener("click", () => {
    if (state.dirty && !window.confirm("放弃未保存的修改并重新加载？")) return;
    loadLayout();
  });
  $("#btn-validate").addEventListener("click", () => submit("validate"));
  $("#btn-save").addEventListener("click", () => submit("save"));

  document.addEventListener("click", (event) => {
    const add = event.target.closest("[data-add]");
    if (add) {
      addRow(add.dataset.add);
      return;
    }
    const remove = event.target.closest("[data-remove]");
    if (remove) removeRow(remove.closest("tr"));
  });

  document.addEventListener("change", (event) => {
    markDirty();
    if (event.target.matches("[data-field='mode']")) toggleMode(event.target);
  });

  document.addEventListener("input", markDirty);
  window.addEventListener("beforeunload", (event) => {
    if (state.dirty) {
      event.preventDefault();
      event.returnValue = "";
    }
  });
}

document.addEventListener("DOMContentLoaded", () => {
  bind();
  loadLayout();
});

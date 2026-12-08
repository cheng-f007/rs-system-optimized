/* RS-System 前端逻辑 */
const $ = (s) => document.querySelector(s);
const $$ = (s) => document.querySelectorAll(s);
const API = "";

/* ---------- 滚动可用性加固 ----------
   背景：所有文件上传控件都是视觉隐藏的 input[type=file]（position:absolute + clip），
   选择文件后浏览器会把焦点留在这个隐藏元素上。该元素脱离 .panel 滚动流，焦点停留
   会造成滚动锚定异常，表现为"上传数据/上传边界后无法上滑置顶"。统一在捕获阶段
   blur 掉 file input 的焦点，覆盖全部上传入口（aoi/tif/scene/clip/sclip/insar）。
   注意：只 blur 焦点，不清空 value，不影响各 handler 自己的 e.target.value="" 逻辑。 */
/* 点击隐藏 file input 的 label 时，浏览器聚焦该元素会把它滚入视图，
   造成页面突然跳到底部（表现为"上传边界后界面异常/内容挤在左边"）。
   注意：滚动发生在 focus 事件派发【之前】，故不能在 focus 里记录；
   要在点击的捕获阶段（尚未滚动）记住所在 .panel 的 scrollTop，
   change 后 blur 时再恢复，既保留文件选择流程，又不改变用户滚动位置。 */
let _fileFocusPanel = null, _fileFocusScroll = 0;
document.addEventListener("click", (e) => {
  const t = e.target;
  const lab = t && t.closest && t.closest("label.file-label, .file-label");
  if (!lab) return;
  const fi = lab.querySelector('input[type="file"]');
  const panel = lab.closest(".panel");
  if (fi && panel) { _fileFocusPanel = panel; _fileFocusScroll = panel.scrollTop; }
}, true);
/* focus 兜底：浏览器的"把 file input 滚入视图"默认行为在 focus 事件【之后】执行，
   故需异步（下一帧）恢复，覆盖"点 label 后取消选择、无 change 事件"的场景。 */
document.addEventListener("focus", (e) => {
  const t = e.target;
  if (t && t.tagName === "INPUT" && t.type === "file" && _fileFocusPanel) {
    const panel = _fileFocusPanel, st = _fileFocusScroll;
    setTimeout(() => { try { panel.scrollTop = st; } catch {} }, 0);
  }
}, true);
document.addEventListener("change", (e) => {
  const t = e.target;
  if (t && t.tagName === "INPUT" && t.type === "file") {
    // 让本次 change 的各 handler 先拿到 files，再异步释放焦点并恢复滚动位置
    setTimeout(() => {
      try { t.blur(); } catch {}
      if (_fileFocusPanel) {
        try { _fileFocusPanel.scrollTop = _fileFocusScroll; } catch {}
        _fileFocusPanel = null;
      }
    }, 0);
  }
}, true);

/* number 输入框：Chrome 物理滚轮悬停时会步进改值并阻止祖先滚动，
   导致鼠标停在预处理数字框（暗像元分位/可降水/高程/能见度/气溶胶指数等）上时
   "页面滚不动"。委托到 main（所有 .panel 的父节点，滚轮冒泡必经，避免全局
   passive:false 的性能开销）：命中 number 框时阻止默认步进，改为手动滚动面板。
   键盘 ↑↓ / 直接输入仍可正常调值，不影响业务逻辑。 */
document.querySelector("main").addEventListener("wheel", (e) => {
  if (e.defaultPrevented) return;
  const t = e.target;
  if (!t || t.tagName !== "INPUT" || t.type !== "number") return;
  const panel = t.closest(".panel");
  if (!panel || !e.deltaY) return;
  e.preventDefault();
  panel.scrollTop += e.deltaY;
}, { passive: false });

/* 可选认证令牌：后端默认不强制；若启用 RS_AUTH 可自行在控制台设置
   localStorage.setItem("rs-token", "...")。默认空，不传也能正常使用。 */
const AUTH_TOKEN = localStorage.getItem("rs-token") || "";
function apiFetch(path, opts = {}) {
  const headers = new Headers(opts.headers || {});
  if (AUTH_TOKEN) headers.set("Authorization", "Bearer " + AUTH_TOKEN);
  return fetch(path, { ...opts, headers });
}

/* HTML 转义：任何插入 innerHTML 的外部/用户数据都必须经过这里。
   扩展转义单引号，避免 `onclick='...'` 这类属性注入。 */
function escH(s) {
  return String(s ?? "").replace(/[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

/* 安全 URL：只接受 http(s) 绝对地址或站内绝对路径（/ 开头）。
   拒绝 javascript:、data:、协议相对 //、任意相对路径等危险/歧义形式。 */
function safeUrl(u) {
  if (u == null) return "";
  const s = String(u).trim();
  if (!s || s.startsWith("//")) return "";
  try {
    const url = new URL(s, location.origin);
    if (url.protocol === "http:" || url.protocol === "https:") return s;
  } catch { /* 非法 URL */ }
  return "";
}

/* 安全颜色：内联 CSS 变量只接受十六进制色值，防止 style 属性注入 */
function safeColor(c, fallback = "#888") {
  return /^#[0-9a-fA-F]{3,8}$/.test(String(c || "")) ? String(c) : fallback;
}

/* 本地依赖缺失提示；Leaflet 是全局基础，缺失时中止初始化 */
function depWarning(msg) {
  let box = $("#dep-warning");
  if (!box) {
    box = document.createElement("div");
    box.id = "dep-warning";
    box.className = "dep-error";
    box.setAttribute("role", "alert");
    document.body.prepend(box);
  }
  box.textContent = msg;
}
if (typeof L === "undefined") {
  depWarning("依赖未加载：Leaflet 缺失，请确认 frontend/vendor/leaflet.js 与 leaflet.css 存在，地图与检索功能不可用。");
  throw new Error("Leaflet 未加载");
}
if (typeof shp === "undefined") {
  depWarning("依赖未加载：shpjs 缺失，KML/SHP/GeoJSON 上传解析不可用；请确认 frontend/vendor/shp.min.js 存在。");
}

/* 统一解析响应：后端异常时返回的是纯文本（如 "Internal Server Error"），
   直接 r.json() 会抛 "Unexpected token 'I'" 这类看不懂的错误 */
async function readJson(r) {
  const txt = await r.text();
  if (!txt) return {};
  try {
    return JSON.parse(txt);
  } catch {
    throw new Error(`服务端返回 ${r.status}：${txt.trim().slice(0, 180) || r.statusText}`);
  }
}

/* 长操作统一请求：60s 超时、已用计时、阶段提示与 AbortController 取消。
   返回的 Promise 带 cancel()/isTimeout()，可挂「取消」按钮。 */
function requestWithProgress(path, opts = {}, cfg = {}) {
  const { timeout = 60000, statusEl, label = "处理中" } = cfg;
  const ctrl = new AbortController();
  const started = Date.now();
  let timedOut = false;
  const tick = setInterval(() => {
    if (statusEl) statusEl.textContent = `${label}… 已用 ${Math.round((Date.now() - started) / 1000)}s（可点「取消」）`;
  }, 1000);
  const timer = setTimeout(() => { timedOut = true; ctrl.abort(); }, timeout);
  const p = apiFetch(path, { ...opts, signal: ctrl.signal })
    .then(async (r) => {
      const d = await readJson(r);
      if (!r.ok) throw new Error(d.detail || r.statusText);
      return d;
    })
    .finally(() => { clearInterval(tick); clearTimeout(timer); });
  p.cancel = () => ctrl.abort();
  p.isTimeout = () => timedOut;
  return p;
}
function attachCancel(statusEl, promise) {
  if (!statusEl || !statusEl.parentElement) return;
  const btn = document.createElement("button");
  btn.className = "btn small ghost";
  btn.textContent = "取消";
  btn.style.marginLeft = "8px";
  btn.addEventListener("click", () => {
    btn.disabled = true;
    statusEl.textContent = "已请求取消…";
    promise.cancel();
  });
  statusEl.parentElement.appendChild(btn);
  const remove = () => btn.remove();
  promise.then(remove, remove);
}
function operationError(err, promise, fallback) {
  if (err && err.name === "AbortError")
    return promise.isTimeout() ? "操作超时（已等待 60s），请缩小范围后重试" : "已取消操作";
  return fallback + (err && err.message ? ": " + err.message : "");
}

/* ---------- 明暗主题 ---------- */
function applyTheme(t) {
  document.body.classList.toggle("light", t === "light");
  const lbl = document.querySelector("#theme-toggle .tt-label");
  if (lbl) lbl.textContent = t === "light" ? "深色模式" : "浅色模式";
}
applyTheme(localStorage.getItem("rs-theme") || "dark");
$("#theme-toggle").addEventListener("click", () => {
  const t = document.body.classList.contains("light") ? "dark" : "light";
  localStorage.setItem("rs-theme", t);
  applyTheme(t);
});

/* ---------- 标签页 ---------- */
$$(".tab").forEach((b) => {
  b.setAttribute("aria-controls", "tab-" + b.dataset.tab);
  b.addEventListener("click", () => {
    $$(".tab").forEach((x) => {
      x.classList.remove("active");
      x.setAttribute("aria-selected", "false");
    });
    $$(".panel").forEach((x) => x.classList.remove("active"));
    b.classList.add("active");
    b.setAttribute("aria-selected", "true");
    $("#tab-" + b.dataset.tab).classList.add("active");
    /* 主地图在脚本加载时初始化，此时 download 面板隐藏，Leaflet 量到的容器尺寸为 0，
       导致只渲染左上角一块瓦片（表现为"地图空白"）。切回该 tab 后必须重新测量容器。
       延迟到面板 display:block 生效后再 invalidateSize，与陆探地图 ltInitMap 同口径。 */
    if (b.dataset.tab === "download") {
      setTimeout(() => { try { map.invalidateSize(); } catch {} }, 60);
    }
    if (b.dataset.tab === "dashboard") initDashboard();
    if (b.dataset.tab === "lutan") initLutan();
    if (b.dataset.tab === "process") { loadScenes(); loadResults("UPLOADED"); }
    if (b.dataset.tab === "series") initSeries();
    if (b.dataset.tab === "mining") initMining();
    if (b.dataset.tab === "buildings") initBuildings();
    if (b.dataset.tab === "eco") initEco();
    if (b.dataset.tab === "insar") initInsar();
    if (b.dataset.tab === "schedule") loadSchedules();
    if (b.dataset.tab === "history") initHistory();
  });
});

/* ---------- 弹窗可访问性：焦点管理 + Esc 关闭 ---------- */
const modalLastFocus = new WeakMap();
function openModal(el) {
  if (!el) return;
  modalLastFocus.set(el, document.activeElement);
  el.classList.add("open");
  const target = el.querySelector("input:not([type=hidden]), button:not([disabled])");
  if (target) setTimeout(() => target.focus(), 30);
}
function closeModal(el) {
  if (!el) return;
  el.classList.remove("open");
  const prev = modalLastFocus.get(el);
  if (prev && typeof prev.focus === "function") prev.focus();
}
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  const open = $(".modal.open");
  if (open) closeModal(open);
});

/* ---------- 参数说明预览（点击 ? 弹出，复用 .modal，避免内滚/焦点坑） ----------
   文案数据在 param-docs.js（PARAM_DOCS / STATIC_DOC_TARGETS），在 app.js 之前加载。
   入口是 type=button 的「?」按钮，点击不触发所在 label 的勾选、不锚定 file input 焦点。
   采用 document 级事件委托，动态重渲染的参数（指数/生态规则）自动获得入口。 */
function docBtn(key, name) {
  return `<button type="button" class="doc-btn" data-doc="${escH(key)}" ` +
    `aria-label="查看参数说明：${escH(name)}" title="查看说明">?</button>`;
}

function openDoc(key) {
  const d = (typeof PARAM_DOCS !== "undefined" && PARAM_DOCS[key]) || {};
  const modal = $("#doc-modal");
  if (!modal) return;
  $("#doc-title").textContent = d.name || key;
  const rows = [["含义", d.meaning], ["取值", d.range], ["默认", d.default],
                ["影响", d.effect], ["建议", d.tip]]
    .filter(([, v]) => v)
    .map(([k, v]) => `<div class="doc-row"><b>${escH(k)}</b><span>${escH(v)}</span></div>`)
    .join("");
  $("#doc-body").innerHTML = rows || `<div class="hint">暂无该参数的说明</div>`;
  openModal(modal);
}

// 静态参数：自动扫描映射表注入「?」按钮，不改 50 处 HTML
function injectStaticDocButtons() {
  if (typeof STATIC_DOC_TARGETS === "undefined") return;
  Object.entries(STATIC_DOC_TARGETS).forEach(([id, key]) => {
    const el = document.getElementById(id);
    const d = (typeof PARAM_DOCS !== "undefined" && PARAM_DOCS[key]);
    if (!el || !d || el.dataset.docInjected) return;
    const lb = el.closest("label");
    if (!lb) return;
    const b = document.createElement("button");
    b.type = "button";
    b.className = "doc-btn";
    b.dataset.doc = key;
    b.textContent = "?";
    b.setAttribute("aria-label", "查看参数说明：" + d.name);
    b.title = "查看说明";
    lb.appendChild(b);
    el.dataset.docInjected = "1";
  });
}

document.addEventListener("click", (e) => {
  const b = e.target.closest && e.target.closest(".doc-btn");
  if (!b) {
    // 点击遮罩关闭（说明弹层）
    if (e.target && e.target.id === "doc-modal") closeModal($("#doc-modal"));
    return;
  }
  e.preventDefault();
  e.stopPropagation();
  openDoc(b.dataset.doc);
});

/* ---------- 地图 ---------- */
const map = L.map("map").setView([38.26, 109.49], 10);
// 国内可直连的高德底图（OSM 在国内常无法加载）
const gaodeVec = L.tileLayer(
  "https://webrd0{s}.is.autonavi.com/appmaptile?lang=zh_cn&size=1&scale=1&style=8&x={x}&y={y}&z={z}",
  { subdomains: ["1", "2", "3", "4"], attribution: "© 高德地图", maxZoom: 18 });
const gaodeSat = L.tileLayer(
  "https://webst0{s}.is.autonavi.com/appmaptile?style=6&x={x}&y={y}&z={z}",
  { subdomains: ["1", "2", "3", "4"], attribution: "© 高德影像", maxZoom: 18 });
const gaodeAnno = L.tileLayer(
  "https://webst0{s}.is.autonavi.com/appmaptile?style=8&x={x}&y={y}&z={z}",
  { subdomains: ["1", "2", "3", "4"], maxZoom: 18 });
const satGroup = L.layerGroup([gaodeSat, gaodeAnno]);
// ESRI World Imagery：原始卫星影像，WGS84 无偏移，国内可直连
const esriSat = L.tileLayer(
  "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
  { attribution: "© ESRI World Imagery", maxZoom: 18 });
// OSM（备用）
const osm = L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png",
  { attribution: "© OpenStreetMap", maxZoom: 18 });
/* 默认使用 ESRI 无偏移底图；高德为 GCJ-02，叠加 WGS84 AOI/场景会有约数百米偏移 */
const BASE_LAYERS = {
  "卫星原图 ESRI（无偏移·推荐）": esriSat,
  "高德矢量（GCJ-02 有偏移）": gaodeVec,
  "高德卫星影像（GCJ-02 有偏移）": satGroup,
  "OpenStreetMap": osm,
};
esriSat.addTo(map);
L.control.layers(BASE_LAYERS, null, { position: "topright", collapsed: true }).addTo(map);

let aoiRect = null;
const searchRects = L.layerGroup().addTo(map);   // 检索结果范围矩形（每次检索前清空）
function setAoi(b) {
  // b = [minLon, minLat, maxLon, maxLat]
  if (aoiRect) map.removeLayer(aoiRect);
  aoiRect = L.rectangle(
    [[b[1], b[0]], [b[3], b[2]]],
    { color: "#38bdf8", weight: 2, fillOpacity: 0.08 }
  ).addTo(map);
  $("#w-x1").value = b[0].toFixed(4);
  $("#w-y1").value = b[1].toFixed(4);
  $("#w-x2").value = b[2].toFixed(4);
  $("#w-y2").value = b[3].toFixed(4);
  map.fitBounds(aoiRect.getBounds(), { padding: [20, 20] });
}

/* 统一 bbox 校验：经度 -180~180、纬度 -90~90，且 min < max */
function validateBbox(b) {
  if (!Array.isArray(b) || b.length !== 4) return "请输入完整的四个坐标值（minLon/minLat/maxLon/maxLat）";
  const v = b.map(Number);
  if (v.some((n) => !Number.isFinite(n))) return "坐标必须为有效数字";
  if (v[0] < -180 || v[0] > 180 || v[2] < -180 || v[2] > 180) return "经度需在 -180° ~ 180° 之间";
  if (v[1] < -90 || v[1] > 90 || v[3] < -90 || v[3] > 90) return "纬度需在 -90° ~ 90° 之间";
  if (v[0] >= v[2] || v[1] >= v[3]) return "最小经度/纬度必须小于最大经度/纬度";
  return null;
}
function markBboxValidity(bad) {
  ["w-x1", "w-y1", "w-x2", "w-y2"].forEach((id) =>
    $("#" + id).classList.toggle("invalid", !!bad));
}

/* AOI 框选：单一 drawing 状态；重复点击先清理旧监听，Esc / 地图外释放均安全收尾 */
let aoiDrawCleanup = null;
$("#btn-rect").addEventListener("click", () => {
  const status = $("#search-status");
  status.classList.remove("err");
  if (aoiDrawCleanup) aoiDrawCleanup(true);   // 清理上一次未完成的框选
  status.textContent = "请在地图上拖拽矩形框选 AOI（按 Esc 取消）";
  map.dragging.disable();
  let start = null, done = false;
  function finish(cancelled) {
    if (done) return;
    done = true;
    map.off("mousedown", onDown);
    document.removeEventListener("pointerup", onDocUp);
    document.removeEventListener("keydown", onKey);
    map.dragging.enable();                    // finally：无论如何恢复拖拽
    aoiDrawCleanup = null;
    if (cancelled) status.textContent = "已取消框选 AOI";
  }
  function onDown(e) {
    start = e.latlng;
    map.off("mousedown", onDown);
  }
  function onDocUp(e) {
    if (!start) return;
    try {
      if (map.getContainer().contains(e.target)) {
        const end = map.mouseEventToLatLng(e);
        const b = [
          Math.min(start.lng, end.lng), Math.min(start.lat, end.lat),
          Math.max(start.lng, end.lng), Math.max(start.lat, end.lat),
        ];
        setAoi(b);
        markBboxValidity(false);
        status.textContent = "已设置 AOI";
      } else {
        status.textContent = "已取消框选 AOI（鼠标在地图外释放）";
      }
    } finally {
      finish(false);
    }
  }
  function onKey(e) {
    if (e.key === "Escape") { status.textContent = "已取消框选 AOI"; finish(true); }
  }
  map.on("mousedown", onDown);
  document.addEventListener("pointerup", onDocUp);
  document.addEventListener("keydown", onKey);
  aoiDrawCleanup = finish;
});

// 手动坐标输入同步地图
["w-x1", "w-y1", "w-x2", "w-y2"].forEach((id) =>
  $("#" + id).addEventListener("change", () => {
    const b = ["w-x1", "w-y1", "w-x2", "w-y2"].map((i) => parseFloat($("#" + i).value));
    const bad = validateBbox(b);
    markBboxValidity(bad);
    const st = $("#search-status");
    st.classList.toggle("err", !!bad);
    if (bad) { st.textContent = bad; return; }
    setAoi(b);
    st.textContent = "已设置 AOI";
  })
);

// 矢量文件上传 → GeoJSON → bbox
// KML 解析：提取所有 <coordinates> 的经纬度（XML 命名空间安全）
function parseKmlBbox(text) {
  const doc = new DOMParser().parseFromString(text, "text/xml");
  const coords = [];
  // getElementsByTagName 不受命名空间影响，兼容默认命名空间的 KML
  Array.from(doc.getElementsByTagName("coordinates")).forEach((el) => {
    (el.textContent || "").trim().split(/\s+/).forEach((pt) => {
      const [lon, lat] = pt.split(",").map(Number);
      if (!isNaN(lon) && !isNaN(lat) && Math.abs(lon) <= 180 && Math.abs(lat) <= 90)
        coords.push([lon, lat]);
    });
  });
  Array.from(doc.getElementsByTagName("gx:coords")).forEach((el) => {
    (el.textContent || "").trim().split(/\s+/).forEach((pt) => {
      const [lon, , lat] = pt.split(",").map(Number);
      if (!isNaN(lon) && !isNaN(lat)) coords.push([lon, lat]);
    });
  });
  if (!coords.length) throw new Error("KML 中未找到坐标");
  return coords;
}

/* for 循环累计，避免大坐标数组用展开运算符导致栈溢出 */
function bboxFromCoords(coords) {
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  for (const c of coords) {
    const x = Number(c[0]), y = Number(c[1]);
    if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
    if (x < minX) minX = x;
    if (y < minY) minY = y;
    if (x > maxX) maxX = x;
    if (y > maxY) maxY = y;
  }
  if (!Number.isFinite(minX)) return null;
  return [minX, minY, maxX, maxY];
}

/* 按 GeoJSON 结构遍历几何类型（不用 JSON.stringify 递归，避免深栈与误抓 bbox 字段） */
function coordsFromGeoJson(gj) {
  const out = [];
  const nodes = [gj];
  while (nodes.length) {
    const node = nodes.pop();
    if (!node || typeof node !== "object") continue;
    if (Array.isArray(node)) { for (const x of node) nodes.push(x); continue; }
    if (node.type === "FeatureCollection") { nodes.push(...(node.features || [])); continue; }
    if (node.type === "Feature") { nodes.push(node.geometry); continue; }
    if (node.type === "GeometryCollection") { nodes.push(...(node.geometries || [])); continue; }
    if (Array.isArray(node.coordinates)) {
      const stack = [node.coordinates];
      while (stack.length) {
        const c = stack.pop();
        if (!Array.isArray(c)) continue;
        if (typeof c[0] === "number" && typeof c[1] === "number") out.push(c);
        else for (const x of c) stack.push(x);
      }
    }
    if (Array.isArray(node.geometries)) nodes.push(...node.geometries);
  }
  return out;
}

$("#aoi-file").addEventListener("change", async (e) => {
  const f = e.target.files[0];
  if (!f) return;
  const status = $("#search-status");
  status.classList.remove("err");
  if (f.size > 10 * 1024 * 1024)
    status.textContent = `文件 ${(f.size / 1e6).toFixed(0)} MB 超过 10 MB，解析可能需要几秒，请稍候…`;
  try {
    const ext = f.name.toLowerCase().split(".").pop();
    let coords;
    if (ext === "kml") {
      coords = parseKmlBbox(await f.text());
    } else if (ext === "zip" || ext === "shp") {
      if (typeof shp !== "function") throw new Error("shpjs 未加载，无法解析 SHP/ZIP");
      const gj = await shp(await f.arrayBuffer());
      coords = coordsFromGeoJson(gj);
      if (!coords.length) throw new Error("矢量文件中未找到坐标");
    } else {
      coords = coordsFromGeoJson(JSON.parse(await f.text()));
      if (!coords.length) throw new Error("未找到坐标");
    }
    const b = bboxFromCoords(coords);
    if (!b) throw new Error("未找到有效坐标");
    setAoi(b);
    markBboxValidity(false);
    status.textContent = `已从 ${f.name} 提取 AOI（${coords.length} 个坐标点）`;
  } catch (err) {
    status.textContent = "矢量文件解析失败: " + err.message;
    status.classList.add("err");
  }
  e.target.value = "";
});

/* ---------- 检索 ---------- */
function getBbox() {
  const b = ["w-x1", "w-y1", "w-x2", "w-y2"].map((i) => parseFloat($("#" + i).value));
  if (b.some((v) => isNaN(v))) throw new Error("请先设置空间范围（地图框选或输入坐标）");
  const bad = validateBbox(b);
  if (bad) { markBboxValidity(true); throw new Error(bad); }
  markBboxValidity(false);
  return b;
}

let lastResults = [];
// 勾选按 lastResults 的稳定索引持久化：筛选/排序会重建表格，若只读 DOM 勾选态会丢失，
// 导致批量下载目标失效。索引基于 lastResults.indexOf(it)，与渲染顺序无关。
const selectedRows = new Set();
let sortKey = null;      // date | cloud
let sortDir = -1;        // 1 升序 / -1 降序
$("#btn-search").addEventListener("click", async () => {
  const status = $("#search-status");
  if (status.dataset.busy) return;          // 防重复点击
  status.dataset.busy = "1";
  status.classList.remove("err");
  status.textContent = "检索中…";
  try {
    const q = {
      source: document.querySelector('input[name=source]:checked').value,
      bbox: getBbox(),
      start: $("#date-start").value,
      end: $("#date-end").value,
      max_cloud: (() => {
        const v = parseFloat($("#max-cloud").value);   // 注意 0 是合法值，不能用 || 兜底
        return Number.isFinite(v) ? Math.min(100, Math.max(0, v)) : 20;
      })(),
      min_coverage: (() => {
        const v = parseFloat($("#min-coverage")?.value);  // 同上，0（不限）是合法值
        return Number.isFinite(v) ? Math.min(100, Math.max(0, v)) : 100;
      })(),
      limit: 50,
      level: ($("#product-level") || {}).value || "L2",
    };
    if (q.source === "lutan") return await runLutanAssist(q);
    if (!q.start || !q.end) throw new Error("请选择时间段的开始与结束日期");
    if (q.start > q.end) throw new Error(`开始日期（${q.start}）不能晚于结束日期（${q.end}）`);
    const r = await apiFetch("/api/search", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(q),
    });
    const data = await readJson(r);
    if (!r.ok) throw new Error(data.detail || r.statusText);
    lastResults = data;
    selectedRows.clear();     // 新一批检索结果，清空上一次的勾选
    clearPreviews();
    renderResults();
    const truncated = r.headers.get("X-Search-Truncated") === "1";
    const l1Hint = r.headers.get("X-Search-Hint") === "landsat-l1-fallback";
    if (!data.length && l1Hint) {
      // L1 走备用通道且确实无结果：公共镜像只有 Landsat 1-5 老数据，没有 L8/9 的 L1。
      // 仅空结果时才报根因；有结果时不误报，避免覆盖正常计数。
      status.textContent = "未找到 Landsat 8/9 的 L1 影像：当前未配置 USGS M2M 账号，"
        + "系统已切换到备用通道，而公共镜像（Planetary Computer）的 L1 仅覆盖 Landsat 1–5（1972–2013），"
        + "不含 Landsat 8/9。请在「设置」页填写 USGS 用户名与 M2M Token 走主通道，或将产品级别改选 L2 后重试。";
      status.classList.add("err");
    } else if (!data.length) {
      const rm = +(r.headers.get("X-Search-Removed-Coverage") || 0);
      status.textContent = `${q.start} ~ ${q.end} 内没有符合条件的场景` +
        (rm > 0 ? `（有 ${rm} 景因覆盖度低于 ${q.min_coverage}% 被剔除；可降低「最低覆盖度」或放宽其他条件）` : "") +
        `（已含起止当天；可放宽时间、提高云量阈值或检查空间范围）`;
    } else if (truncated) {
      status.textContent = `共返回 ${data.length} 景（已达单次检索上限 ${r.headers.get("X-Search-Limit") || q.limit} 条，` +
        `可能还有更早的场景：请缩短时间范围后分段检索）`;
    } else {
      status.textContent = `共找到 ${data.length} 景（${q.start} ~ ${q.end}）`
        + (l1Hint ? "（备用通道仅含 Landsat 1–5 老数据；如需 L8/9 的 L1，请在设置页配置 USGS M2M 账号）" : "");
    }
    // 绘制结果范围（先清掉上一次检索的矩形，避免叠加堆积）
    searchRects.clearLayers();
    data.forEach((it) => {
      if (it.bounds) {
        L.rectangle([[it.bounds.south, it.bounds.west], [it.bounds.north, it.bounds.east]],
          { color: "#f59e0b", weight: 1, fill: false }).addTo(searchRects);
      }
    });
  } catch (err) {
    status.textContent = "检索失败: " + err.message;
    status.classList.add("err");
  } finally {
    delete status.dataset.busy;
  }
});

/* 陆探一号检索助手：CRESDA 无在线检索 API，生成官网检索引导并一键跳转
   参数 statusEl 可指定状态条（陆探独立页用 #lt-status，旧检索页调用回退 #search-status） */
async function runLutanAssist(q, statusEl) {
  const status = statusEl || $("#search-status");
  try {
    status.classList.remove("err");
    status.textContent = "正在生成官网检索引导…";
    const r = await apiFetch("/api/lutan/assist", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ bbox: q.bbox, start: q.start, end: q.end,
        max_cloud: q.max_cloud, min_coverage: q.min_coverage }),
    });
    const d = await readJson(r);
    if (!r.ok) throw new Error(d.detail || r.statusText);
    $("#lutan-guidance").textContent = d.guidance || "";
    $("#lutan-steps").innerHTML = (d.checklist || []).map((c) =>
      `<li><b>${escH(c.label)}</b>：${escH(c.value)} <span class="hint">— ${escH(c.hint)}</span></li>`
    ).join("");
    $("#lutan-note").textContent = d.note || "";
    const u = safeUrl(d.cresda_url);
    const btn = $("#lutan-open");
    btn.onclick = u ? () => window.open(u, "_blank", "noopener,noreferrer") : null;
    btn.disabled = !u;
    openModal($("#lutan-modal"));
    status.textContent = "已生成 CRESDA 检索引导，请在弹窗中按步骤操作";
  } catch (err) {
    status.textContent = "检索助手失败: " + err.message;
    status.classList.add("err");
  }
}

/* 检索助手弹窗关闭绑定（幂等） */
(function bindLutanModal() {
  const c = $("#lutan-close"), x = $("#lutan-cancel"), m = $("#lutan-modal");
  if (c) c.addEventListener("click", () => closeModal(m));
  if (x) x.addEventListener("click", () => closeModal(m));
  if (m) m.addEventListener("click", (e) => { if (e.target === m) closeModal(m); });
})();

function visibleResults() {
  let arr = lastResults.slice();
  if (sortKey) {
    arr.sort((a, b) => {
      let x = sortKey === "date" ? (a.date || "") : sortKey === "coverage" ? (a.coverage ?? -1) : (a.cloud ?? 999);
      let y = sortKey === "date" ? (b.date || "") : sortKey === "coverage" ? (b.coverage ?? -1) : (b.cloud ?? 999);
      if (x < y) return -1 * sortDir;
      if (x > y) return 1 * sortDir;
      return 0;
    });
  }
  const kw = ($("#result-filter")?.value || "").trim().toLowerCase();
  if (kw) {
    arr = arr.filter((it) => (it.name || "").toLowerCase().includes(kw) ||
                             (it.date || "").includes(kw));
  }
  return arr;
}

$$("#results-table th.sortable").forEach((th) => {
  th.addEventListener("click", () => {
    const k = th.dataset.sort;
    if (sortKey === k) sortDir = -sortDir;
    else { sortKey = k; sortDir = -1; }  // 默认降序（最新/云量小优先看后面）
    $$("#results-table th.sortable i").forEach((i) => (i.textContent = ""));
    th.querySelector("i").textContent = sortDir === -1 ? "▼" : "▲";
    renderResults();
  });
});
$("#result-filter").addEventListener("input", renderResults);

function renderResults() {
  const tb = $("#results-table tbody");
  tb.innerHTML = "";
  const rows = visibleResults();
  $("#result-count").textContent = `(${rows.length}/${lastResults.length})`;
  rows.forEach((it) => {
    const i = lastResults.indexOf(it);
    const tr = document.createElement("tr");
    // Landsat 快视图统一走后端代理：M2M 的 landsatlook 已强制登录会裂图，
    // 代理改用 Planetary Computer 匿名预览；备用通道的 PC 直链仍可直接使用。
    const browse = it.source === "landsat" && it.name
      ? `/api/browse/landsat/${encodeURIComponent(it.name)}`
      : safeUrl(it.browse);
    // Landsat 图册缩略图走 thumb（PC 服务端缩放，加载快）；灯箱/地图点开时再取 full
    const thumbSrc = it.source === "landsat" && it.name
      ? `${browse}?size=thumb` : browse;
    const fullSrc = browse;
    const thumb = browse
      ? `<img class="browse-thumb" src="${escH(thumbSrc)}" loading="lazy" alt="快视图"
             data-full="${escH(fullSrc)}" title="点击放大">`
        + `<span class="muted browse-fallback" style="display:none">无预览</span>`
      : `<span class="muted">无</span>`;
    tr.innerHTML = `<td><input type="checkbox" class="r-sel" data-i="${i}"${selectedRows.has(i) ? " checked" : ""}></td>
      <td>${thumb}</td>
      <td>${escH(it.date)}</td><td>${escH(it.cloud ?? "-")}</td>
      <td title="${escH(it.coverage == null ? "影像无范围信息，覆盖度未知" : "影像范围对边界覆盖 " + it.coverage + "%")}">${it.coverage == null ? "未知" : escH(it.coverage)}</td>
      <td class="prod" title="${escH(it.name)}">${it.provider === "planetary-computer" ? '<span class="pc-tag" title="来自备用通道 Planetary Computer（无需 USGS 下载权限）">备用</span>' : ""}${escH(it.name)}</td>
      <td>${escH(it.size ?? "-")}</td>
      <td>
        <button class="btn small ghost" data-dl="${i}">下载</button>
        ${browse && it.bounds ? `<button class="btn small ghost" data-pv="${i}">预览</button>` : ""}
      </td>`;
    tb.appendChild(tr);
  });
  syncPreviewButtons();   // 重建行后按 Map 状态恢复按钮文字，避免失同步
}

/* 图册快视图加载失败时显示占位（error 事件不冒泡，需捕获阶段） */
$("#results-table tbody").addEventListener("error", (e) => {
  const img = e.target && e.target.classList && e.target.classList.contains("browse-thumb");
  if (!img) return;
  img.style.display = "none";
  const fb = img.nextElementSibling;
  if (fb && fb.classList.contains("browse-fallback")) fb.style.display = "inline";
}, true);

/* 事件委托：整张表只挂一个监听器，行被替换不会残留旧节点引用 */
$("#results-table tbody").addEventListener("click", (e) => {
  const dl = e.target.closest("[data-dl]");
  if (dl) { startDownload(lastResults[+dl.dataset.dl]); return; }
  const pv = e.target.closest("[data-pv]");
  if (pv) { togglePreview(pv, lastResults[+pv.dataset.pv]); return; }
  const img = e.target.closest(".browse-thumb");
  if (img) {
    const idx = +img.closest("tr").querySelector("[data-i]").dataset.i;
    showLightbox(img.dataset.full, lastResults[idx]);
  }
});

/* ---------- 地图叠加预览（快视图对齐真实范围） ---------- */
const previewLayers = new Map();   // 场景 id -> L.ImageOverlay（只存图层，不存按钮引用）
function syncPreviewButtons() {
  $$("#results-table [data-pv]").forEach((b) => {
    const it = lastResults[+b.dataset.pv];
    const on = !!(it && previewLayers.has(it.id));
    b.textContent = on ? "隐藏" : "预览";
    b.classList.toggle("primary", on);
  });
}
function togglePreview(btn, item) {
  const key = item.id;
  const old = previewLayers.get(key);
  if (old) {                              // 已在预览 -> 取消
    map.removeLayer(old);
    previewLayers.delete(key);
    syncPreviewButtons();
    return;
  }
  // Landsat 快视图统一走后端代理（M2M 的 landsatlook 会强制登录，浏览器直连裂图）；
  // 哨兵用官方 ql.jpg。两者均为真彩色整景快视。
  const raw = item.source === "landsat"
    ? (item.name ? `/api/browse/landsat/${encodeURIComponent(item.name)}` : "")
    : item.browse;
  const url = safeUrl(raw);               // 拒绝 javascript:/data: 等危险地址
  const b = item.bounds;
  if (!url || !b || ![b.south, b.west, b.north, b.east].every(Number.isFinite)) return;
  const layer = L.imageOverlay(url,
    [[b.south, b.west], [b.north, b.east]],
    { opacity: 0.9, interactive: false }).addTo(map);
  previewLayers.set(key, layer);
  syncPreviewButtons();                   // 按钮文字由 Map.has(id) 派生
  map.fitBounds([[b.south, b.west], [b.north, b.east]], { padding: [20, 20] });
}
function clearPreviews() {
  for (const layer of previewLayers.values()) map.removeLayer(layer);
  previewLayers.clear();
  syncPreviewButtons();
}
$("#btn-clear-preview").addEventListener("click", clearPreviews);

/* ---------- 快视图灯箱 ---------- */
/* 统一关闭入口：移除卷帘可能注册的 window 拖拽监听并重置 onclick，
   避免多次打开卷帘后监听叠加、Esc 绕过 cleanup 导致监听器泄漏。 */
let _lightboxCleanup = null;
function closeLightbox() {
  const box = $("#lightbox");
  if (typeof _lightboxCleanup === "function") {
    _lightboxCleanup();
    _lightboxCleanup = null;
  }
  if (box) { box.classList.remove("open"); box.innerHTML = ""; box.onclick = null; }
}
function showLightbox(src, item) {
  const url = safeUrl(src);              // 拒绝 javascript:/data: 等危险地址
  if (!url) return;
  let box = $("#lightbox");
  if (!box) {
    box = document.createElement("div");
    box.id = "lightbox";
    box.setAttribute("role", "dialog");
    box.setAttribute("aria-modal", "true");
    box.setAttribute("aria-label", "快视图预览");
    document.body.appendChild(box);
    box.addEventListener("click", () => closeLightbox());
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && box.classList.contains("open")) closeLightbox();
    });
  }
  box.innerHTML = `<div class="lightbox-card">
    <img src="${escH(url)}" alt="快视图" onerror="this.style.display='none';var f=this.nextElementSibling;if(f&&f.classList.contains('browse-fallback'))f.style.display='inline'">
    <span class="muted browse-fallback" style="display:none">无预览</span>
    <div class="lightbox-info">
      <span>${escH(item ? item.name : "")}</span>
      <span>${escH(item ? (item.text || `${item.date} · 云量 ${item.cloud ?? "-"}%`) : "点击任意处关闭")}</span>
    </div>
  </div>`;
  box.classList.add("open");
}

/* ---------- 卷帘对比（借鉴 EO Browser / leafmap 的 split view）----------
   用户先点一张结果卡的「对比」设为基准 A，再点另一张卡的「对比」打开卷帘。 */
let compareBase = null;   // {url, name}
function pickCompare(url, name) {
  const u = safeUrl(url);
  if (!u) return;
  if (!compareBase) {
    compareBase = { url: u, name };
    toast(`已设为对比基准：${name}。请再点另一张结果的「对比」`);
    return;
  }
  showCompareLightbox(compareBase.url, u, compareBase.name, name);
  compareBase = null;
}
function showCompareLightbox(urlA, urlB, nameA, nameB) {
  let box = document.getElementById("lightbox");
  if (!box) {
    box = document.createElement("div");
    box.id = "lightbox";
    box.setAttribute("role", "dialog");
    document.body.appendChild(box);
  }
  // 覆盖默认的"点击任意处关闭"：卷帘内点击拖拽不应关闭
  box.onclick = null;
  box.innerHTML = `<div class="lightbox-card compare-card">
    <div class="cmp-stage">
      <img class="cmp-img cmp-b" src="${escH(urlB)}" alt="${escH(nameB)}">
      <div class="cmp-clip"><img class="cmp-img cmp-a" src="${escH(urlA)}" alt="${escH(nameA)}"></div>
      <div class="cmp-handle" title="拖动对比"><span>⇔</span></div>
      <div class="cmp-label cmp-label-a">A · ${escH(nameA)}</div>
      <div class="cmp-label cmp-label-b">B · ${escH(nameB)}</div>
    </div>
    <div class="lightbox-info"><span>左右拖动分割线对比两期结果</span>
      <button class="btn small ghost" id="cmp-close">关闭</button></div>
  </div>`;
  box.classList.add("open");
  const stage = box.querySelector(".cmp-stage");
  const clip = box.querySelector(".cmp-clip");
  const handle = box.querySelector(".cmp-handle");
  let dragging = false;
  const setPos = (clientX) => {
    const r = stage.getBoundingClientRect();
    let pct = ((clientX - r.left) / r.width) * 100;
    pct = Math.max(0, Math.min(100, pct));
    clip.style.clipPath = `inset(0 ${100 - pct}% 0 0)`;
    handle.style.left = pct + "%";
  };
  setPos(stage.getBoundingClientRect().left + stage.getBoundingClientRect().width / 2);
  const clientX = (e) => e.touches ? e.touches[0].clientX : e.clientX;
  const down = (e) => { dragging = true; setPos(clientX(e)); e.preventDefault(); };
  const move = (e) => { if (dragging) setPos(clientX(e)); };
  const up = () => { dragging = false; };
  // 同时绑定 pointer 与 touch/mouse，兼容不同浏览器与自动化环境
  handle.addEventListener("pointerdown", down);
  handle.addEventListener("mousedown", down);
  handle.addEventListener("touchstart", down, { passive: false });
  stage.addEventListener("pointerdown", down);
  stage.addEventListener("mousedown", down);
  stage.addEventListener("touchstart", down, { passive: false });
  window.addEventListener("pointermove", move);
  window.addEventListener("mousemove", move);
  window.addEventListener("touchmove", move, { passive: false });
  window.addEventListener("pointerup", up);
  window.addEventListener("mouseup", up);
  window.addEventListener("touchend", up);
  const cleanup = () => {
    dragging = false;
    window.removeEventListener("pointermove", move);
    window.removeEventListener("mousemove", move);
    window.removeEventListener("touchmove", move);
    window.removeEventListener("pointerup", up);
    window.removeEventListener("mouseup", up);
    window.removeEventListener("touchend", up);
    _lightboxCleanup = null;
    box.classList.remove("open");
  };
  // 注册为全局关闭入口：Esc / 背景点击 / 关闭按钮统一走这里，防止监听叠加。
  _lightboxCleanup = cleanup;
  // 图片加载失败时给占位，避免卷帘两侧裂图
  box.querySelectorAll(".cmp-img").forEach((img) => {
    img.addEventListener("error", () => {
      img.style.opacity = "0.15";
      img.title = "该景暂无预览";
    });
  });
  box.querySelector("#cmp-close").addEventListener("click", (e) => { e.stopPropagation(); closeLightbox(); });
  box.onclick = (e) => { if (e.target === box) closeLightbox(); };
}

function toast(msg) {
  let t = document.getElementById("app-toast");
  if (!t) {
    t = document.createElement("div");
    t.id = "app-toast";
    document.body.appendChild(t);
  }
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(t._timer);
  t._timer = setTimeout(() => t.classList.remove("show"), 3500);
}

/* ---------- 数据处理批量导入：多选 + 文件夹自动检索 ----------
   文件夹控件用 webkitdirectory，浏览器会递归展开其中所有文件（含子目录），
   每个 File 带 webkitRelativePath；前端按后缀分类后走对应批量端点。 */
// 影像整包归档后缀：ZIP / 纯 TAR / gzip TAR（Landsat C2 官方整包为 .tar）
// 长的放前面，避免 .tar.gz 被 .tar 抢先截断匹配。
const ARCHIVE_RE = /\.(tar\.gz|tgz|tar|zip)$/i;
const DATA_EXT = {
  tif:     (f) => /\.(tif|tiff)$/i.test(f.name || ""),
  archive: (f) => ARCHIVE_RE.test(f.name || ""),
  zip:     (f) => ARCHIVE_RE.test(f.name || ""),  // 兼容旧引用：现涵盖全部归档格式
  insar:   (f) => /\.(zip|tar\.gz|tgz|tar)$/i.test(f.name || ""),
};
function filesOf(input) { return input && input.files ? Array.from(input.files) : []; }
function filesToForm(files, field) {
  const fd = new FormData();
  files.forEach((f) => fd.append(field, f));
  return fd;
}
// 汇总 batch 端点 {ok, failed, total} 的结果文案
function summarizeBatch(d, noun) {
  const okN = (d.ok || []).length, failN = (d.failed || []).length;
  let msg = `成功导入 ${okN} 个${noun}`;
  if (failN) msg += `，失败 ${failN} 个（${(d.failed || []).map((x) => x.filename).join("、")}）`;
  return { msg, hasFail: failN > 0 };
}

/* 勾选状态写入 Set：事件委托，行被替换也不丢状态 */
$("#results-table tbody").addEventListener("change", (e) => {
  const c = e.target;
  if (c && c.classList && c.classList.contains("r-sel")) {
    const i = +c.dataset.i;
    if (c.checked) selectedRows.add(i);
    else selectedRows.delete(i);
  }
});
$("#sel-all").addEventListener("change", (e) =>
  $$(".r-sel").forEach((c) => {
    c.checked = e.target.checked;
    const i = +c.dataset.i;
    if (e.target.checked) selectedRows.add(i);
    else selectedRows.delete(i);
  })
);

/* ---------- 下载格式与保存路径 ---------- */
let storage = { formats: {}, defaults: {}, download_root: "", results_root: "" };

const FORMAT_HINT = {
  sentinel: {
    bands: "仅下载 B02/B03/B04/B08/B11/B12 + SCL，约 0.3–0.5 GB；支持断点续传，处理速度最快。",
    tif: "下载所需波段后另存为 GeoTIFF（保留坐标系与 NoData），ArcGIS/QGIS 可直接叠加使用。",
    full: "下载官方整包 ZIP（约 0.8–1.2 GB，含全部波段与元数据）；该源不支持断点续传，中断需重新下载。",
  },
  landsat: {
    bands: "解压后仅保留 SR_B2–B7 / ST_B10 / QA_PIXEL 与元数据，删除其余波段及压缩包，最省空间。",
    full: "保留官方压缩包与产品内全部文件（约 1 GB/景），便于外部软件做其他波段分析。",
  },
};

const gb = (n) => (n >= 1e9 ? (n / 1e9).toFixed(1) + " GB" : (n / 1e6).toFixed(0) + " MB");
const curSource = () => document.querySelector("input[name=source]:checked").value;

function syncFormatOptions() {
  const src = curSource();
  const opts = (storage.formats && storage.formats[src]) || {};
  const def = (storage.defaults || {})[src];
  const sel = $("#dl-format");
  const prev = sel.value || def;
  sel.innerHTML = Object.entries(opts)
    .map(([v, label]) => `<option value="${escH(v)}">${escH(label)}</option>`).join("");
  sel.value = opts[prev] ? prev : (def || Object.keys(opts)[0] || "");
  updateFormatHint();
}

function updateFormatHint() {
  const src = curSource();
  const fmt = $("#dl-format").value;
  $("#fmt-hint").textContent = (FORMAT_HINT[src] || {})[fmt] || "";
}

async function loadStorage() {
  try {
    const r = await apiFetch("/api/storage");
    const d = await readJson(r);
    if (!r.ok) return;
    storage = d;
    if (d.download_root) $("#dl-path").value = d.download_root;
    if (d.results_root && !$("#res-path").value) $("#res-path").value = d.results_root;
    syncFormatOptions();
    syncSourceFields();
    $("#disk-info").textContent = `磁盘可用 ${gb(d.free)} / 共 ${gb(d.total)}` +
      (d.writable ? "" : " · ⚠ 目录不可写");
    const rd = d.results_disk || {};
    $("#res-disk-info").textContent = rd.free != null
      ? `磁盘可用 ${gb(rd.free)} / 共 ${gb(rd.total)}` +
        (d.results_writable ? "" : " · ⚠ 目录不可写")
      : "";
    renderStructHint(d.results_root);
  } catch (e) { /* 离线时静默 */ }
}

function renderStructHint(root) {
  const base = escH((root || "data/results").replace(/[\\/]+$/, ""));
  $("#res-struct-hint").innerHTML =
    `输出结构：<code>${base}\\&lt;场景&gt;\\&lt;指数&gt;\\</code>` +
    `，内含 GeoTIFF、着色预览、分级图与 stats.json；` +
    `每次批处理还会在该目录生成 <code>summary_时间.csv</code> 汇总表。` +
    `切换目录后，结果区只显示新目录下的结果（旧结果仍留在原目录，不会自动搬移）。`;
}

document.querySelectorAll("input[name=source]").forEach((r) =>
  r.addEventListener("change", () => { syncFormatOptions(); syncSourceFields(); }));

/* 数据源切换：检索下载页现仅含光学源（哨兵/Landsat）。
   产品级别与最大云量始终可用；陆探 SAR 已独立到「陆探检索」页。 */
function syncSourceFields() {
  const cloud = $("#max-cloud"), level = $("#product-level");
  if (cloud) { cloud.disabled = false; cloud.title = ""; }
  if (level) { level.disabled = false; }
}

$("#dl-format").addEventListener("change", async () => {
  updateFormatHint();
  const src = curSource();
  const body = src === "sentinel"
    ? { sentinel_format: $("#dl-format").value }
    : { landsat_format: $("#dl-format").value };
  try {
    await apiFetch("/api/storage", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    storage.defaults = storage.defaults || {};
    storage.defaults[src] = $("#dl-format").value;
  } catch (e) { /* 默认格式保存失败不影响本次下载 */ }
});

async function saveDownloadRoot(p) {
  const r = await apiFetch("/api/storage", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ download_root: p }),
  });
  const d = await readJson(r);
  if (!r.ok) throw new Error(d.detail || r.statusText);
  await loadStorage();
}

$("#dl-path").addEventListener("change", async () => {
  try {
    await saveDownloadRoot($("#dl-path").value);
    $("#search-status").textContent = "保存目录已更新";
  } catch (e) {
    $("#search-status").textContent = "保存目录不可用: " + e.message;
    $("#search-status").classList.add("err");
    loadStorage();
  }
});

/* ---------- 指数结果输出目录 ---------- */
async function saveResultsRoot(p) {
  const r = await apiFetch("/api/storage", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ results_root: p }),
  });
  const d = await readJson(r);
  if (!r.ok) throw new Error(d.detail || r.statusText);
  storage.results_root = d.results_root;
  $("#res-path").value = d.results_root;
  await loadStorage();
  if (selScenes.size) loadResults([...selScenes]);
  return d.results_root;
}

$("#res-path").addEventListener("change", async () => {
  const st = $("#process-status");
  st.classList.remove("err");
  try {
    await saveResultsRoot($("#res-path").value);
    st.textContent = "结果输出目录已更新";
  } catch (e) {
    st.textContent = "目录不可用: " + e.message;
    st.classList.add("err");
    $("#res-path").value = storage.results_root || "";
    loadStorage();
  }
});

$("#btn-open-res").addEventListener("click", async () => {
  const st = $("#process-status");
  st.classList.remove("err");
  try {
    const r = await apiFetch("/api/reveal", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: $("#res-path").value || "", kind: "results" }),
    });
    const d = await readJson(r);
    if (!r.ok) throw new Error(d.detail || r.statusText);
    st.textContent = "已在资源管理器中打开：" + d.path;
  } catch (e) {
    st.textContent = "打开失败: " + e.message;
    st.classList.add("err");
  }
});

/* ---------- 目录浏览弹窗（下载目录 / 结果目录共用） ---------- */
let dirCur = "", dirParent = "", dirTarget = "download";

const DIR_MODAL_TEXT = {
  download: { title: "选择下载保存目录", done: "下载目录", status: "#search-status" },
  results: { title: "选择指数结果输出目录", done: "结果输出目录", status: "#process-status" },
};

function renderDirs(d) {
  dirCur = d.path;
  dirParent = d.parent;
  $("#dir-path-input").value = d.path;
  $("#dir-up").disabled = d.path === d.parent;
  const list = $("#dir-list");
  list.innerHTML = "";
  if (!d.dirs.length) {
    list.innerHTML = `<span class="hint">该目录下没有子文件夹</span>`;
  } else {
    d.dirs.forEach((x) => {
      const el = document.createElement("div");
      el.className = "dir-item";
      el.textContent = "📁 " + x.name;
      el.title = x.path;
      el.addEventListener("click", () => listDir(x.path));
      list.appendChild(el);
    });
  }
  const dr = $("#dir-drives");
  dr.innerHTML = "";
  (d.drives || []).forEach((p) => {
    const b = document.createElement("button");
    b.className = "btn small ghost";
    b.textContent = p;
    b.addEventListener("click", () => listDir(p));
    dr.appendChild(b);
  });
  $("#dir-free").textContent = `当前目录可用 ${gb(d.free)}` +
    (d.writable ? "" : " · ⚠ 不可写");
}

async function listDir(p) {
  try {
    const r = await apiFetch("/api/fs/list?path=" + encodeURIComponent(p || ""));
    const d = await readJson(r);
    if (!r.ok) throw new Error(d.detail || r.statusText);
    renderDirs(d);
  } catch (e) {
    $("#dir-free").textContent = "读取失败: " + e.message;
  }
}

function openDirBrowser(target = "download") {
  dirTarget = target;
  const t = DIR_MODAL_TEXT[target] || DIR_MODAL_TEXT.download;
  document.querySelector("#dir-modal .modal-head b").textContent = t.title;
  $("#dir-ok").textContent = "选择此目录";
  openModal($("#dir-modal"));
  const start = target === "results"
    ? ($("#res-path").value || storage.results_root || "")
    : ($("#dl-path").value || storage.download_root || "");
  listDir(start);
}
function closeDirBrowser() { closeModal($("#dir-modal")); }

$("#btn-browse").addEventListener("click", () => openDirBrowser("download"));
$("#btn-browse-res").addEventListener("click", () => openDirBrowser("results"));
$("#dir-close").addEventListener("click", closeDirBrowser);
$("#dir-cancel").addEventListener("click", closeDirBrowser);
$("#dir-modal").addEventListener("click", (e) => {
  if (e.target.id === "dir-modal") closeDirBrowser();
});
$("#dir-up").addEventListener("click", () => listDir(dirParent));
$("#dir-go").addEventListener("click", () => listDir($("#dir-path-input").value));
$("#dir-path-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter") listDir(e.target.value);
});
$("#dir-mkdir").addEventListener("click", async () => {
  const name = $("#dir-new-name").value.trim();
  if (!name) { $("#dir-free").textContent = "请输入文件夹名称"; return; }
  try {
    const r = await apiFetch("/api/fs/mkdir", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ parent: dirCur, name }),
    });
    const d = await readJson(r);
    if (!r.ok) throw new Error(d.detail || r.statusText);
    $("#dir-new-name").value = "";
    listDir(d.path);
  } catch (e) {
    $("#dir-free").textContent = "新建失败: " + e.message;
  }
});
$("#dir-ok").addEventListener("click", async () => {
  const lbl = (DIR_MODAL_TEXT[dirTarget] || DIR_MODAL_TEXT.download).done;
  try {
    if (dirTarget === "results") await saveResultsRoot(dirCur);
    else await saveDownloadRoot(dirCur);
    closeDirBrowser();
    const st = $((DIR_MODAL_TEXT[dirTarget] || {}).status || "#search-status");
    st.classList.remove("err");
    st.textContent = `${lbl}已设为 ${dirCur}`;
  } catch (e) {
    $("#dir-free").textContent = "该目录不可用: " + e.message;
  }
});

/* ---------- 下载 ---------- */
/* 返回是否成功，供单景下载与批量下载共用 */
async function submitDownload(item) {
  const body = {
    source: item.source,
    product_id: item.id,
    format: $("#dl-format").value || null,
    dest: ($("#dl-path").value || "").trim() || null,
    name: item.name || null,      // 仅用于历史记录展示
    date: item.date || null,
  };
  const r = await apiFetch("/api/download", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const d = await readJson(r);
  if (!r.ok) throw new Error(d.detail || r.statusText);
  return d;
}
async function startDownload(item) {
  const st = $("#search-status");
  if (st.dataset.busy) return;              // 防重复点击
  st.dataset.busy = "1";
  st.classList.remove("err");
  try {
    const d = await submitDownload(item);
    st.textContent = `下载任务已启动（格式 ${d.format} → ${d.dest}）· 可在「历史记录」查看与重跑`;
  } catch (err) {
    st.textContent = "启动下载失败: " + err.message;
    st.classList.add("err");
  } finally {
    delete st.dataset.busy;
  }
}

/* 结果表复选框：批量下载勾选行 */
async function downloadSelected() {
  const st = $("#search-status");
  if (st.dataset.busy) return;
  // 从 Set 取勾选目标：即使筛选把行隐藏，勾选仍然保留
  const items = [...selectedRows].map((i) => lastResults[i]).filter(Boolean);
  if (!items.length) {
    st.textContent = "请先勾选要下载的场景";
    st.classList.add("err");
    return;
  }
  st.dataset.busy = "1";
  st.classList.remove("err");
  let ok = 0;
  const failed = [];
  for (const it of items) {
    try {
      await submitDownload(it);
      ok++;
    } catch (e) {
      failed.push(`${String(it.name || it.id || "?").slice(0, 24)}: ${e.message}`);
    }
  }
  st.textContent = `批量下载：成功提交 ${ok}/${items.length} 个任务`
    + (failed.length ? `；失败 ${failed.length} 个（${failed.slice(0, 2).join("；")}）` : "")
    + " · 可在「历史记录」查看与重跑";
  st.classList.toggle("err", failed.length > 0);
  delete st.dataset.busy;
}
$("#btn-download-sel")?.addEventListener?.("click", downloadSelected);

/* ---------- 任务轮询 ---------- */
const taskEls = new Map();
const taskData = new Map();   // task_id -> 最近一次任务快照（供行点击筛选）
const finalized = new Set();   // 已完成副作用只处理一次
const actionInFlight = new Set();  // 正在提交的重试任务 id：防连点重复建任务（同一任务并发只放行一次）
let taskSel = null;            // 当前选中查看结果的任务行

function taskTitle(t) {
  const p = t.payload || {};   // 后端新增/缺省字段容错
  if (t.kind === "process") {
    const ids = p.scene_ids || (p.scene_id ? [p.scene_id] : []);
    const suffix = ids.length > 1 ? ` · ${ids.length} 景` : "";
    return "计算 " + (p.indices || []).join("+") + suffix;
  }
  if (t.kind === "download") return "下载 " + String(p.product_id || "").slice(0, 42) +
    (p.format ? " · " + p.format : "");
  if (t.kind === "insar")
    return `DInSAR ${sceneLabelById(p.master).slice(0, 26)} × ${sceneLabelById(p.slave).slice(0, 26)}`;
  if (t.kind === "insar_sbas")
    return `SBAS 时序 · ${(p.scene_ids || []).length} 景`;
  if (t.kind === "insar_download")
    return "LT-1 下载 " + String(p.url || "").slice(0, 46);
  return (t.kind || "未知") + " 任务";
}

function renderTask(t) {
  let el = taskEls.get(t.task_id);
  if (!el) {
    el = document.createElement("div");
    el.className = "task";
    el.innerHTML = `<div class="t-head"><b class="t-name"></b><span class="t-pct"></span></div>
      <div class="bar"><i style="width:0%"></i></div>
      <div class="t-msg"></div>
      <div class="t-actions"></div>`;
    el.dataset.for = t.task_id;
    const box = t.kind === "process" ? $("#process-tasks")
      : (t.kind === "insar" || t.kind === "insar_sbas" || t.kind === "insar_download") ? $("#insar-tasks")
      : $("#task-list");
    box.appendChild(el);
    taskEls.set(t.task_id, el);
    // 点击任务行 → 下方结果区只显示该任务的结果
    el.querySelector(".t-head").style.cursor = "pointer";
    el.querySelector(".t-head").title = "点击查看该任务的处理结果";
    el.querySelector(".t-head").addEventListener("click", () => onTaskRowClick(t.task_id));
  }
  taskData.set(t.task_id, t);
  const statusText = { running: "进行中", cancelling: "取消中…", done: "完成",
                       failed: "失败", cancelled: "已取消",
                       interrupted: "已中断（服务重启）" }[t.status] || t.status;
  const setName = (sel, v) => {
    const n = el.querySelector(sel);
    if (n.textContent !== String(v)) n.textContent = v;
  };
  setName(".t-name", taskTitle(t) + " · " + statusText);
  setName(".t-pct", Math.round(t.progress * 100) + "%");
  const bar = el.querySelector(".bar i");
  const width = Math.max(0, Math.min(100, t.progress * 100)) + "%";
  if (bar.style.width !== width) bar.style.width = width;
  setName(".t-msg", t.error || t.message || "");
  el.classList.toggle("err", t.status === "failed" || t.status === "cancelled"
                             || t.status === "interrupted");
  el.classList.toggle("done", t.status === "done");

  // 操作按钮只在状态变化时重建，避免每 2s 无谓 DOM 重建
  const statusChanged = el.dataset.status !== String(t.status);
  if (statusChanged) {
    el.dataset.status = String(t.status);
    const acts = el.querySelector(".t-actions");
    acts.innerHTML = "";
    if (t.status === "running") {
      const b = document.createElement("button");
      b.className = "btn small ghost";
      b.textContent = "取消";
      b.addEventListener("click", () => taskAction(t.task_id, "cancel"));
      acts.appendChild(b);
    } else if (t.status === "failed" || t.status === "cancelled"
               || t.status === "interrupted") {
      const b = document.createElement("button");
      b.className = "btn small";
      b.textContent = "重试";
      b.addEventListener("click", (e) => onTaskActionClick(e, t.task_id, "retry"));
      acts.appendChild(b);
      // 指数处理任务额外提供「整景重试」：整景计算→按边界裁剪→无像元兜底
      if (t.kind === "process") {
        const fs = document.createElement("button");
        fs.className = "btn small ghost";
        fs.textContent = "整景重试";
        fs.title = "整景计算后按原边界裁剪输出；边界内无有效像元时自动关闭云掩膜兜底，仍无则给出确诊提示";
        fs.addEventListener("click", (e) => onTaskActionClick(e, t.task_id, "retry-full-scene"));
        acts.appendChild(fs);
      }
    }
  }

  if (t.status === "done" && !finalized.has(t.task_id)) {
    finalized.add(t.task_id);
    loadScenes();                       // 下载/计算完成 → 场景列表自动刷新
    if (t.kind === "process") {
      const ids = (t.payload || {}).scene_ids || ((t.payload || {}).scene_id ? [(t.payload || {}).scene_id] : []);
      loadResults(ids, { indices: (t.payload || {}).indices, note: taskTitle(t) });
      loadSummary();
      const errs = (t.result || []).filter((r) => r.error).length;
      const ok = (t.result || []).filter((r) => r.tif).length;
      $("#process-status").textContent =
        `完成：${ok} 个结果` + (errs ? `，${errs} 项未执行（见结果区提示）` : "");
    }
    if (t.kind === "download") $("#search-status").textContent = "下载完成：" + taskTitle(t);
    if (t.kind === "insar_download") {
      loadInsarScenes();
      $("#insar-status").textContent = "LT-1 产品下载注册完成：" + taskTitle(t);
    }
    if (t.kind === "insar") {
      if (t.result && t.result.pair_id) {
        renderInsarReport(t.result);
        $("#insar-run-status").classList.remove("err");
        $("#insar-run-status").textContent = "DInSAR 处理完成";
      }
      loadInsarScenes();
    }
    if (t.kind === "insar_sbas") {
      if (t.result && t.result.run_id) {
        renderSbasReport(t.result);
        $("#sbas-run-status") && ($("#sbas-run-status").classList.remove("err"),
          $("#sbas-run-status").textContent = "SBAS 处理完成");
      }
    }
  }
}

/* 点击任务行：下方结果区只显示该任务的结果；再次点击取消筛选 */
function onTaskRowClick(taskId) {
  const t = taskData.get(taskId);
  if (!t || t.kind !== "process" || t.status !== "done") return;
  if (taskSel === taskId) {              // 再次点击 → 恢复全部
    taskSel = null;
    taskEls.get(taskId)?.classList.remove("sel");
    loadResults("UPLOADED");
    $("#process-status").textContent = "";
    return;
  }
  taskSel = taskId;
  taskEls.forEach((el, id) => el.classList.toggle("sel", id === taskId));
  const ids = t.payload.scene_ids || (t.payload.scene_id ? [t.payload.scene_id] : []);
  loadResults(ids, { indices: t.payload.indices, note: taskTitle(t) });
  $("#result-gallery").scrollIntoView({ behavior: "smooth", block: "nearest" });
}

/* 重试/整景重试点击入口：带 in-flight 去重 + 按钮禁用，防连点与竞态。
   注意：绝不在这里删 taskEls 映射或 DOM 节点——旧失败任务仍在后端 /api/tasks 列表里，
   删映射后下次 pollTasks 会因 renderTask 判新而重新 append 一个节点，旧节点又从未 remove，
   导致同一 task_id 出现两个卡片（重试重复 Bug）。保持映射，让 renderTask 原地更新即可。 */
function onTaskActionClick(ev, id, action) {
  const isRetry = action === "retry" || action === "retry-full-scene";
  if (isRetry && actionInFlight.has(id)) return;   // 同一任务重复点击直接忽略
  const btn = ev.currentTarget;
  const originalText = btn ? btn.textContent : "";
  if (btn) { btn.disabled = true; btn.textContent = "提交中…"; }
  if (isRetry) actionInFlight.add(id);
  taskAction(id, action).catch(() => {}).finally(() => {
    if (isRetry) actionInFlight.delete(id);
    // 状态会在下次 poll 由 renderTask 重建按钮；这里不手动恢复，避免 failed 状态未变时按钮卡在"提交中"。
    // 若请求失败状态仍是 failed，pollTasks 在 statusChanged 未触发时保留禁用态——主动恢复原文本：
    if (btn && btn.isConnected && isRetry) { btn.disabled = false; btn.textContent = originalText; }
  });
}

async function taskAction(id, action) {
  try {
    const r = await apiFetch(`/api/tasks/${id}/${action}`, { method: "POST" });
    const d = await readJson(r);
    if (!r.ok) throw new Error(d.detail || r.statusText);
    // retry 成功不删映射：renderTask 会在下次 poll 原地更新旧任务节点，新任务另行渲染。
  } catch (err) {
    const verb = action === "cancel" ? "取消失败: "
      : action === "retry-full-scene" ? "整景重试失败: " : "重试失败: ";
    alert(verb + err.message);
    throw err;   // 让 onTaskActionClick 的 finally 恢复按钮态
  }
}

/* 任务轮询：有 running 任务时 2s；空闲退避到 10s；后台标签页进一步降频。
   同时清理已滑出窗口的完成任务节点，保留 finalized 避免重复触发副作用。 */
let pollTimer = null;
let pollDelay = 2000;
let pollFailCount = 0;
function schedulePoll() {
  clearTimeout(pollTimer);
  pollTimer = setTimeout(pollTasks, pollDelay);
}
function pruneTaskNodes(activeIds) {
  taskEls.forEach((el, id) => {
    if (activeIds.has(id)) return;
    el.remove();
    taskEls.delete(id);
    taskData.delete(id);
    if (taskSel === id) taskSel = null;
  });
}
async function pollTasks() {
  const hidden = document.visibilityState === "hidden";
  try {
    const r = await apiFetch("/api/tasks");
    if (!r.ok) throw new Error(r.statusText);
    const ts = await readJson(r);
    const list = Array.isArray(ts) ? ts : [];
    const activeIds = new Set(list.map((t) => t.task_id));
    list.slice(-30).forEach(renderTask);
    pruneTaskNodes(activeIds);
    const hasActive = list.some((t) => t.status === "running" || t.status === "cancelling");
    pollDelay = hasActive ? (hidden ? 8000 : 2000) : (hidden ? 15000 : 10000);
    if (pollFailCount) {
      pollFailCount = 0;
      $("#task-poll-status").textContent = "";
    }
  } catch (e) {
    pollFailCount++;
    pollDelay = hidden ? 15000 : 10000;
    $("#task-poll-status").textContent = `任务状态刷新失败（${escH(e.message)}），将稍后重试`;
  }
  schedulePoll();
}
document.addEventListener("visibilitychange", () => { schedulePoll(); });
schedulePoll();

/* ---------- 场景列表（支持多选批量处理） ---------- */
let scenes = [];
let selScene = null;
const selScenes = new Set();
const sceneIndex = new Map();

/* 展示名：优先产品名（与检索结果一致），回退内部场景号 */
function sceneLabel(s) {
  if (!s) return "";
  return s.name || s.scene_id || "";
}
function sceneLabelById(id) {
  const s = sceneIndex.get(id);
  return s ? sceneLabel(s) : (id || "");
}

function updateSceneCount() {
  $("#scene-count").textContent = selScenes.size ? `已选 ${selScenes.size} 景` : "";
}

async function loadScenes() {
  const r = await apiFetch("/api/scenes");
  const d = await readJson(r);
  if (!r.ok || !Array.isArray(d)) {
    const msg = (d && d.detail) || r.statusText || "接口返回非列表";
    if (typeof toast === "function") toast(`场景列表加载失败：${msg}`);
    return scenes; // 保留上次成功结果，避免各处 forEach 连锁抛错
  }
  scenes = d;
  sceneIndex.clear();
  scenes.forEach((s) => sceneIndex.set(s.scene_id, s));
  [...selScenes].forEach((id) => { if (!sceneIndex.has(id)) selScenes.delete(id); });
  renderSceneList();
  updateSceneCount();
  updatePpHint();
  return scenes;
}

/* 光学场景统一出口：列表、全选、计数、提交前校验共用，避免把 SAR 场景带进指数处理 */
function visibleScenes() {
  return scenes.filter((s) => s.kind !== "sar");
}

function renderSceneList() {
  const box = $("#scene-list");
  box.innerHTML = "";
  const optical = visibleScenes();   // SAR 场景只出现在 InSAR 页
  if (!optical.length) {
    box.innerHTML = `<span class="hint">暂无场景。请先在「检索下载」页下载，或上传影像 ZIP。</span>`;
    return;
  }
  optical.forEach((s) => {
    const on = selScenes.has(s.scene_id);
    const rec = s.pp_recommend;
    const ppTag = rec
      ? `<span class="pp-rec" title="${escH(rec.reason || "")}">建议 ${escH(PP_MODE_CN[rec.mode] || rec.mode || "")} · ${escH(PP_METHOD_CN[rec.method] || rec.method || "")}</span>`
      : "";
    const el = document.createElement("div");
    el.className = "scene-item" + (on ? " sel" : "");
    el.innerHTML = `<div class="s-head">
        <input type="checkbox" class="s-pick" ${on ? "checked" : ""} title="勾选参与批量计算">
        <div class="s-name" title="${escH(s.scene_id)}">${escH(sceneLabel(s))}</div>
        <button class="s-del" title="删除该场景（含已计算结果）">×</button>
      </div>
      <div class="s-meta">${escH(s.source)} · ${escH(s.date || "?")} · ${s.level === "L1" ? '<b class="s-lvl1">L1 TOA</b>' : "L2 SR"} · ${s.has_thermal ? "含温度波段 ✓" : "无温度波段"}
        ${ppTag}
        ${s.provider === "planetary-computer" ? '<span class="pc-tag" title="该场景经备用通道 Planetary Computer 下载">备用通道</span>' : ""}
        ${s.valid === false ? '<b class="s-bad">⚠ 文件缺失</b>' : ""}</div>`;
    const pick = el.querySelector(".s-pick");
    const toggle = (flag) => {
      if (flag) selScenes.add(s.scene_id); else selScenes.delete(s.scene_id);
      el.classList.toggle("sel", flag);
      pick.checked = flag;
      selScene = s.scene_id;
      updateSceneCount();
      updatePpHint();
    };
    pick.addEventListener("click", (e) => { e.stopPropagation(); toggle(pick.checked); });
    el.addEventListener("click", (e) => {
      if (e.target.closest(".s-del")) return;
      toggle(!selScenes.has(s.scene_id));
    });
    el.querySelector(".s-del").addEventListener("click", async (e) => {
      e.stopPropagation();
      if (!confirm(`删除场景 ${sceneLabel(s).slice(0, 44)}？\n将同时删除已下载波段与计算结果，不可恢复。`)) return;
      await apiFetch("/api/scenes/" + encodeURIComponent(s.scene_id), { method: "DELETE" });
      selScenes.delete(s.scene_id);
      if (selScene === s.scene_id) selScene = null;
      await loadScenes();
      loadResults("UPLOADED");
    });
    box.appendChild(el);
  });
}

$("#btn-sel-all").addEventListener("click", () => {
  visibleScenes().forEach((s) => selScenes.add(s.scene_id));
  renderSceneList();
  updateSceneCount();
  updatePpHint();
});
$("#btn-sel-none").addEventListener("click", () => {
  selScenes.clear();
  renderSceneList();
  updateSceneCount();
  updatePpHint();
});

/* ---------- 指数清单与算法参数（由后端 /api/indices 驱动） ---------- */
let idxMeta = null;

async function loadIndexMeta() {
  try {
    const r = await apiFetch("/api/indices");
    idxMeta = await readJson(r);
    renderIndexGrid();
    renderParams();
  } catch (e) {
    $("#idx-grid").innerHTML = `<span class="hint">指数元数据加载失败：${escH(e.message)}</span>`;
  }
}

/* 结果预览 URL：加版本参数，避免重跑后浏览器复用上一次（不同掩膜）的旧图 */
function bustPreview(u) {
  if (!u) return u;
  return u + (u.includes("?") ? "&" : "?") + "t=" + Date.now();
}
function previewUrl(sid, it) {
  return bustPreview(it.preview);
}

function renderIndexGrid() {
  const box = $("#idx-grid");
  if (!idxMeta) return;
  box.innerHTML = idxMeta.order.map((name) => {
    const s = idxMeta.specs[name];
    const warn = s.thermal ? '<small class="warn">需Landsat</small>' : "";
    const cn = s.label.startsWith(name) ? s.label.slice(name.length).trim() : s.label;
    const on = ["NDVI", "FVC"].includes(name) ? "checked" : "";
    return `<label title="${escH(`${s.label}｜${s.formula}｜${s.desc}`)}">
      <input type="checkbox" value="${escH(name)}" ${on}> ${escH(name)} <span class="idx-cn">${escH(cn)}</span> ${warn}</label>`;
  }).join("");
  $$("#idx-grid input").forEach((c) => c.addEventListener("change", renderParams));
}

function paramCtrl(idx, key, spec) {
  const v = spec.default;
  const attrs = `data-idx="${escH(idx)}" data-key="${escH(key)}"`;
  const docKey = (idx ? `idx.${idx}.${key}` : `global.${key}`);
  const btn = docBtn(docKey, spec.label);
  if (spec.type === "select") {
    const opts = Object.entries(spec.options || {}).map(([val, lab]) =>
      `<option value="${escH(val)}" ${val === v ? "selected" : ""}>${escH(lab)}</option>`).join("");
    return `<label><span>${escH(spec.label)}</span>${btn}<select ${attrs}>${opts}</select></label>`;
  }
  if (spec.type === "number") {
    return `<label><span>${escH(spec.label)}</span>${btn}<input type="number" ${attrs} value="${escH(v)}"
      min="${escH(spec.min)}" max="${escH(spec.max)}" step="${escH(spec.step || 1)}"></label>`;
  }
  if (spec.type === "json") {
    // 结构化参数（固定区间/固定干湿边）：按 JSON 文本录入，留空则用默认逐景模式
    const cur = v == null ? "" : (typeof v === "string" ? v : JSON.stringify(v));
    return `<label><span>${escH(spec.label)}</span>${btn}<textarea ${attrs} rows="2"
      spellcheck="false" placeholder="${escH(spec.placeholder || "")}">${escH(cur)}</textarea></label>`;
  }
  return `<label class="chk"><input type="checkbox" ${attrs} ${v ? "checked" : ""}> ${escH(spec.label)}${btn}</label>`;
}

function renderParams() {
  if (!idxMeta) return;
  // hidden 的全局项（预处理流程/大气校正方法等）在「2. 预处理」区块单独渲染
  $("#pg-global").innerHTML = Object.entries(idxMeta.global)
    .filter(([, s]) => !s.hidden)
    .map(([k, s]) =>
      paramCtrl("", k, s) + (s.hint ? `<div class="hint tight">${escH(s.hint)}</div>` : ""))
    .join("");
  const chosen = [...$$("#idx-grid input:checked")].map((c) => c.value);
  $("#idx-params").innerHTML = chosen.map((name) => {
    const s = idxMeta.specs[name];
    const items = Object.entries(s.params || {});
    const body = items.length
      ? items.map(([k, p]) => paramCtrl(name, k, p)).join("")
      : `<div class="hint tight">该指数无需额外参数</div>`;
    return `<details class="pg" open>
      <summary>${escH(name)}<span class="hint inline">${escH(s.label.replace(name, "").trim())}</span></summary>
      <div class="pg-body">${body}</div>
      <div class="hint tight formula">${escH(s.formula)}</div>
    </details>`;
  }).join("");
}

function readOptions() {
  const options = { params: {} };
  const ppAuto = $("#pp-auto");
  if (ppAuto) options.pp_auto = ppAuto.checked ? "1" : "0";
  $$("[data-idx][data-key]").forEach((el) => {
    const idx = el.dataset.idx;
    const key = el.dataset.key;
    let v = el.type === "checkbox" ? el.checked : el.value;
    if (el.type === "number") {
      // 空输入不读成 0（否则阈值被静默归零）：留空则省略该键，交给后端默认值
      if (v === "" || v === null || v === undefined) return;
      v = Number(v);
      if (!Number.isFinite(v)) return;
    }
    if (!idx) options[key] = v;
    else (options.params[idx] = options.params[idx] || {})[key] = v;
  });
  return options;
}


/* ---------- 预处理（辐射定标 / 大气校正） ---------- */
function ppSceneId() {
  return [...selScenes][0] || selScene || null;
}

function ppControlsState() {
  const auto = !!$("#pp-auto") && $("#pp-auto").checked;
  const mode = $("#pp-mode").value;
  const at = mode === "atcorr";
  const method = $("#pp-method").value;
  const s6 = at && method === "6s";
  const rt = at && method === "rt";
  // 自动模式下所有手工项只读；取消勾选后按当前推荐值继续编辑
  $("#pp-mode").disabled = auto;
  $("#pp-method").disabled = auto || !at;
  $("#pp-pct").disabled = auto || !at;
  $("#pp-alpha").disabled = auto || !at || method !== "dos_swir";
  [["#pp-aod", s6], ["#pp-wv", s6], ["#pp-vis", rt],
   ["#pp-elev", at], ["#pp-atmo", s6 || rt], ["#pp-aerosol", s6 || rt]]
    .forEach(([sel, on]) => {
      const el = $(sel);
      if (el) el.disabled = auto || !on;
    });
  $$(".pp-rt").forEach((el) => el.classList.toggle("dim", auto || !rt));
  $$(".pp-6s").forEach((el) => el.classList.toggle("dim", auto || !s6));
}

const PP_MODE_CN = { product: "沿用产品反射率", calib: "仅辐射定标",
                     atcorr: "定标 + 大气校正" };
const PP_METHOD_CN = { "6s": "6S", rt: "RT", dos: "DOS", dos_swir: "SWIR-DOS" };

function ppFallbackRecommend(s) {
  const lvl = s.level || "L2";
  const sixsOn = s.sixs_available !== false;
  if (lvl === "L1") {
    const method = sixsOn ? "6s" : "rt";
    return { level: lvl, mode: "atcorr", method,
             mode_label: PP_MODE_CN.atcorr, method_label: PP_METHOD_CN[method],
             reason: "L1 为 TOA 反射率，需大气校正后计算地表指数。",
             basis: "前端兜底推荐" };
  }
  return { level: lvl, mode: "product", method: "6s",
           mode_label: PP_MODE_CN.product, method_label: PP_METHOD_CN["6s"],
           reason: "L2 已含官方定标与大气校正，默认沿用产品反射率。",
           basis: "前端兜底推荐" };
}

function updatePpHint() {
  const sid = ppSceneId();
  const s = sid ? sceneIndex.get(sid) : null;
  const tag = $("#pp-level");
  const info = $("#pp-info");
  const autoBox = $("#pp-auto");
  if (!s) {
    tag.textContent = "";
    info.textContent = "勾选场景后显示产品级别与预处理建议";
    ppControlsState();
    return;
  }
  const lvl = s.level || "L2";
  const rec = s.pp_recommend || ppFallbackRecommend(s);
  if (autoBox && autoBox.checked) {
    $("#pp-mode").value = rec.mode || "product";
    $("#pp-method").value = rec.method || "6s";
  }
  ppControlsState();
  const extra = selScenes.size > 1
    ? `　（已选 ${selScenes.size} 景，预览按第一景；计算时逐景自动匹配）` : "";
  tag.innerHTML = `<span class="r-tag ${lvl === "L1" ? "clip" : ""}">${
    lvl === "L1" ? "L1 TOA 反射率" : "L2 地表反射率"}</span>`;
  const recText = `${escH(rec.mode_label || PP_MODE_CN[rec.mode] || rec.mode)} · ${escH(rec.method_label || PP_METHOD_CN[rec.method] || rec.method)}`;
  const autoOn = autoBox && autoBox.checked;
  const chosen = autoOn
    ? `<b>自动匹配：</b>${recText}`
    : `<b>手动选择：</b>${escH(PP_MODE_CN[$("#pp-mode").value] || $("#pp-mode").value)} · ${escH(PP_METHOD_CN[$("#pp-method").value] || $("#pp-method").value)}`;
  const why = autoOn
    ? `${escH(rec.reason || "")}（依据：${escH(rec.basis || "-")}）`
    : `系统建议为 ${recText}：${escH(rec.reason || "")}（依据：${escH(rec.basis || "-")}）。当前以手动选择为准。`;
  info.innerHTML = `${chosen}<div class="hint tight">${why}</div>${extra}`;
}

function fmtPp(v, digits = 4) {
  if (v == null || Number.isNaN(Number(v))) return "-";
  const n = Number(v);
  if (n !== 0 && Math.abs(n) < 1e-3) return n.toExponential(2);
  return n.toFixed(digits);
}

const PP_BAND_CN = { blue: "蓝", green: "绿", red: "红", nir: "近红外",
                     swir1: "短波红外1", swir2: "短波红外2" };

/* 光谱曲线校验图：实线=校正后，虚线=校正前（对齐 ENVI / Sen2Cor 的检查方式） */
function spectraSvg(sp) {
  if (!sp || !sp.bands || !sp.bands.length) return "";
  const keys = sp.bands;
  const n = keys.length;
  const W = 500, H = 210, padL = 38, padR = 12, padT = 14, padB = 30;
  const series = [
    { k: "vegetation", label: "植被", color: "#22c55e" },
    { k: "water", label: "水体", color: "#38bdf8" },
    { k: "bright", label: "亮地表", color: "#f59e0b" },
  ].filter((s) => sp[s.k]);
  let max = 0.05;
  series.forEach((s) => {
    [...(sp[s.k].before || []), ...(sp[s.k].after || [])].forEach((v) => {
      if (v != null && isFinite(v)) max = Math.max(max, v);
    });
  });
  max = Math.max(0.1, Math.ceil(max * 5) / 5);
  const xAt = (i) => padL + (W - padL - padR) * (n === 1 ? 0.5 : i / (n - 1));
  const yAt = (v) => padT + (H - padT - padB) * (1 - Math.min(Math.max(v, 0), max) / max);
  const pts = (vals) => (vals || []).map((v, i) =>
    (v == null || !isFinite(v)) ? null : `${xAt(i).toFixed(1)},${yAt(v).toFixed(1)}`)
    .filter(Boolean).join(" ");
  const grid = [0, 0.25, 0.5, 0.75, 1].map((f) => {
    const v = max * f, y = yAt(v);
    return `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}"
      stroke="currentColor" stroke-opacity="0.14" stroke-width="1"/>
      <text x="${padL - 6}" y="${y + 3}" text-anchor="end" font-size="9"
        fill="currentColor" fill-opacity="0.55">${v.toFixed(2)}</text>`;
  }).join("");
  const xlab = keys.map((k, i) => `<text x="${xAt(i)}" y="${H - 10}" text-anchor="middle"
      font-size="9" fill="currentColor" fill-opacity="0.6">${escH(PP_BAND_CN[k] || k)}</text>`).join("");
  const lines = series.map((s) => `
    <polyline points="${pts(sp[s.k].before)}" fill="none" stroke="${s.color}"
      stroke-opacity="0.45" stroke-width="1.4" stroke-dasharray="4 3"/>
    <polyline points="${pts(sp[s.k].after)}" fill="none" stroke="${s.color}"
      stroke-width="2"/>
    <circle cx="${xAt(n - 1)}" cy="${yAt((sp[s.k].after || [])[n - 1] ?? 0)}" r="2.6"
      fill="${s.color}"/>`).join("");
  const legend = series.map((s, i) => `<g transform="translate(${padL + i * 74},${padT + 2})">
      <line x1="0" y1="0" x2="16" y2="0" stroke="${s.color}" stroke-width="2"/>
      <text x="20" y="3.5" font-size="9.5" fill="currentColor">${s.label}</text></g>`).join("");
  return `<svg viewBox="0 0 ${W} ${H}" class="pp-spectra-svg" role="img"
      aria-label="校正前后光谱曲线">
    ${grid}${xlab}
    <line x1="${padL}" y1="${H - padB}" x2="${W - padR}" y2="${H - padB}"
      stroke="currentColor" stroke-opacity="0.35" stroke-width="1"/>
    ${lines}${legend}
  </svg>`;
}

/* 6S 辐射传输报告：反演过程 + 系数表 + 大气参数 */
const PP_6S_AERO = { rural: "Continental 大陆", urban: "Urban 城市",
                     maritime: "Maritime 海洋", desert: "Desert 沙尘" };

function pp6sBlock(rep) {
  const s6 = rep.sixs && !rep.sixs.error ? rep.sixs : null;
  const dg = rep.sixs_diagnostic && !rep.sixs_diagnostic.error
    ? rep.sixs_diagnostic : null;
  const err = (rep.sixs && rep.sixs.error)
    || (rep.sixs_diagnostic && rep.sixs_diagnostic.error);
  if (!s6 && !dg) return err ? `<div class="r-warn">⚠ 6S 未运行：${escH(err)}</div>` : "";
  const src = s6 || dg;
  const eng = src.engine || rep.sixs_engine || {};
  const applied = !!s6;
  const aod = applied ? s6.aod : dg.aod550;
  const ar = (applied && s6.aod_rec) || {};
  const bands = (applied ? s6.bands : dg.bands) || {};
  const geom = src.geom || {};
  const atmo = src.atmo || {};
  const dark = ar.dark_reference || (s6 && s6.dark_reference) || null;
  const iter = ar.iterations || [];
  let aodLine;
  if (applied) {
    const how = ar.fixed ? "手动指定" : (ar.ok ? "暗像元自反演" : "默认值");
    aodLine = `AOD<sub>550</sub> = <b>${fmtPp(aod, 3)}</b>（${how}`
      + `${iter.length ? ` · 迭代 ${escH(iter.join(" → "))}` : ""}）`;
    if (dark && dark.basis) aodLine += ` · 暗端元：${escH(dark.basis)}`;
    const per = Object.entries(ar.bands || {});
    if (per.length) {
      aodLine += `<div class="hint tight">各波段反演：${per
        .map(([k, v]) => `${escH(PP_BAND_CN[k] || k)} ${fmtPp(v, 2)}`).join("　")}</div>`;
    }
    if (ar.note) aodLine += `<div class="hint tight">${escH(ar.note)}</div>`;
  } else {
    aodLine = `L2 产品不做反演：下表是 6S 在 AOD<sub>550</sub>=${fmtPp(aod, 2)} 下的`
      + "<b>大气影响量级</b>（数值未改动）";
  }
  const rows = Object.entries(bands).map(([k, v]) => {
    const rt = v.rt || v;
    const gas = v.gas || {};
    const path = rt.path != null ? rt.path : v.path_reflectance;
    const tdown = rt.t_down != null ? rt.t_down : v.t_down;
    const tup = rt.t_up != null ? rt.t_up : v.t_up;
    const tgas = v.t_gas != null ? v.t_gas
      : (gas.global ? gas.global.total : null);
    const alb = rt.spherical_albedo != null ? rt.spherical_albedo : v.spherical_albedo;
    return `<tr>
      <td>${escH(PP_BAND_CN[k] || k)}</td>
      <td>${applied ? fmtPp(v.xa, 5) : "-"}</td>
      <td>${applied ? fmtPp(v.xb, 5) : "-"}</td>
      <td>${applied ? fmtPp(v.xc, 4) : "-"}</td>
      <td>${fmtPp(path, 4)}</td>
      <td>${fmtPp(tdown, 3)} / ${fmtPp(tup, 3)}</td>
      <td>${fmtPp(tgas, 3)}</td>
      <td>${fmtPp(alb, 4)}</td></tr>`;
  }).join("");
  const aero = (src.aerosol && PP_6S_AERO[src.aerosol.model]) || "气溶胶";
  return `<div class="pp-6s-box">
    <div class="pp-6s-head"><b>6SV ${escH(eng.version || "1.1")} 辐射传输</b>
      <span class="r-tag ${applied ? "clip" : ""}">${applied ? "逐像元反演" : "诊断"}</span>
      <span class="hint inline">太阳天顶角 ${fmtPp(geom.sza, 1)}° · 水汽 ${fmtPp(atmo.wv, 2)} g/cm²
        · 臭氧 ${fmtPp(atmo.o3, 2)} atm-cm · ${escH(aero)} · 高程 ${fmtPp(src.elev, 1)} km</span>
    </div>
    <div class="hint tight">${aodLine}</div>
    <table class="pp-table"><thead><tr>
      <th>波段</th><th>x<sub>a</sub></th><th>x<sub>b</sub></th><th>x<sub>c</sub></th>
      <th>路径辐射</th><th>T↓ / T↑</th><th>气体透过率</th><th>球反照率</th>
      </tr></thead><tbody>${rows}</tbody></table>
    <div class="hint tight">ρ<sub>地表</sub> = y/(1+x<sub>c</sub>·y)，y = x<sub>a</sub>·L − x<sub>b</sub>；
      x<sub>c</sub> 为大气球反照率（含多次散射），系数由 6S 按传感器实测光谱响应逐 2.5 nm 积分气体吸收得到</div>
  </div>`;
}

function renderPpReport(rep) {
  const box = $("#pp-preview");
  if (!rep) { box.innerHTML = ""; return; }
  const ppPreview = safeUrl(rep.preview);
  const hasRad = (rep.bands || []).some((b) => b.radiance_mean != null);
  const rows = (rep.bands || []).map((b) => `<tr>
      <td>${escH(PP_BAND_CN[b.band] || b.band)}</td>
      <td>${fmtPp(b.before && b.before.mean)}</td>
      <td>${fmtPp(b.after && b.after.mean)}</td>
      <td>${b.subtract == null ? "-" : fmtPp(b.subtract)}</td>
      <td>${b.neg_pct == null ? "-" : Number(b.neg_pct).toFixed(1)}</td>
      ${hasRad ? `<td>${b.radiance_mean == null ? "-" : Number(b.radiance_mean).toFixed(1)}</td>` : ""}
      <td>${b.gain == null ? "-" : Number(b.gain).toExponential(2)}</td>
      <td>${b.bias == null ? "-" : fmtPp(b.bias)}</td>
    </tr>`).join("");
  const warns = (rep.warnings || [])
    .map((w) => `<div class="r-warn">⚠ ${escH(w)}</div>`).join("");
  const used = rep.method_used && rep.method !== rep.method_used
    ? ` → 实际 ${rep.method_used}` : "";
  const tail = rep.method === "6s"
    ? (rep.aod != null ? ` · AOD ${fmtPp(rep.aod, 3)}` : " · 6S 诊断")
    : (rep.method === "rt" ? "" : ` · 暗像元 ${escH(rep.pct)}%`);
  const modeText = escH((rep.mode_label || "")
    + (rep.mode === "atcorr"
      ? `（${rep.method_label || rep.method}${used}${tail}）`
      : ""));
  const rt = rep.rt;
  const rtInfo = rt ? `<div class="pp-rt-info">
      <b>大气参数</b> 能见度 ${fmtPp(rt.vis, 0)} km · 大气模型 ${escH(rep.atmo_label || rt.atmo || "")}
      · 气溶胶 ${escH(rep.aerosol_label || rt.aerosol_model || "")} · 高程 ${fmtPp(rt.elev, 1)} km
      · 太阳天顶角 ${fmtPp(rt.sun_zenith, 1)}°
      <div class="hint tight">τ = Rayleigh ${escH(rt.rayleigh)} + 气溶胶 ${escH(rt.aerosol)} + 臭氧 ${escH(rt.ozone)}
        = ${escH(rt.tau)}　路径反射率 ${escH(rt.path)}　T↓ ${escH(rt.t_down)} / T↑ ${escH(rt.t_up)}</div>
    </div>` : "";
  const sp = rep.spectra;
  const diag = rep.diagnostics || {};
  box.innerHTML = `
    <div class="pp-head">
      <b>${rep.level === "L1" ? "L1 产品" : "L2 地表反射率"}</b>
      · ${escH(rep.product || "")} · 元数据 ${escH(rep.meta_source || "-")}
      ${rep.sun_elevation ? `· 太阳高度角 ${Number(rep.sun_elevation).toFixed(1)}°` : ""}
      ${rep.scene_lat != null ? `· 中心纬度 ${Number(rep.scene_lat).toFixed(2)}°` : ""}
      <div class="hint tight">${modeText}</div>
      ${rep.selection_note ? `<div class="hint tight">${escH(rep.selection_note)}</div>` : ""}
    </div>
    ${rtInfo}
    ${pp6sBlock(rep)}
    ${ppPreview ? `<figure class="pp-imgs">
      <img src="${escH(ppPreview + (ppPreview.includes("?") ? "&" : "?") + "t=" + Date.now())}" alt="预处理前后对比">
      <figcaption>左：定标后（未做大气校正）　右：预处理结果</figcaption>
    </figure>` : ""}
    <table class="pp-table"><thead><tr>
      <th>波段</th><th>均值(前)</th><th>均值(后)</th><th>路径辐射</th><th>负值%</th>
      ${hasRad ? "<th>辐亮度</th>" : ""}<th>增益</th><th>偏移</th></tr></thead>
      <tbody>${rows}</tbody></table>
    ${sp ? `<figure class="pp-spectra">
      ${spectraSvg(sp)}
      <figcaption>光谱曲线校验：实线=校正后，虚线=校正前（按 NDVI 取植被/水体端元）</figcaption>
    </figure>` : ""}
    ${diag.neg_pct_max != null
      ? `<div class="hint tight">负反射率像元 ${escH(diag.neg_pct_max)}%
         ${diag.blue_over_green ? "· 植被蓝光仍高于绿光（散射未扣净）" : "· 植被光谱形态正常"}</div>`
      : ""}
    ${warns}
    <div class="hint tight">生成时间 ${escH(rep.generated || "-")}${rep.max_px ? ` · 预览降采样至 ${(rep.max_px / 1e4).toFixed(0)} 万像元` : ""}</div>`;
}

function markPpManual() {
  const autoBox = $("#pp-auto");
  if (autoBox && autoBox.checked) autoBox.checked = false;
  ppControlsState();
  updatePpHint();
}
$("#pp-auto").addEventListener("change", () => {
  ppControlsState();
  updatePpHint();
});
$("#pp-mode").addEventListener("change", markPpManual);
$("#pp-method").addEventListener("change", markPpManual);
ppControlsState();

$("#btn-pp-preview").addEventListener("click", async () => {
  const st = $("#pp-status");
  st.classList.remove("err");
  const sid = ppSceneId();
  if (!sid) {
    st.textContent = "请先在左侧勾选一个场景";
    st.classList.add("err");
    return;
  }
  if (st.dataset.busy) return;
  st.dataset.busy = "1";
  st.textContent = "预处理中：读取波段 → 辐射定标 → 大气校正…";
  const body = { scene_id: sid, options: readOptions() };
  if ($("#clip-aoi").checked) {
    try { body.bbox = getBbox(); } catch (e) { /* 未框选则按整景 */ }
  }
  let active = null;
  try {
    active = requestWithProgress("/api/preprocess", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }, { statusEl: st, label: "预处理：读取波段 → 辐射定标 → 大气校正" });
    attachCancel(st, active);
    const d = await active;
    renderPpReport(d);
    st.textContent = `预处理完成：${d.mode_label || ""}`
      + (d.mode === "atcorr" ? `（${d.method}，暗像元 ${d.pct}%）` : "");
  } catch (err) {
    st.textContent = operationError(err, active || {}, "预处理失败");
    st.classList.add("err");
  } finally {
    delete st.dataset.busy;
  }
});

$("#btn-pp-report").addEventListener("click", async () => {
  const st = $("#pp-status");
  st.classList.remove("err");
  const sid = ppSceneId();
  if (!sid) { st.textContent = "请先勾选场景"; st.classList.add("err"); return; }
  try {
    const r = await apiFetch("/api/preprocess/" + encodeURIComponent(sid));
    const d = await readJson(r);
    if (!r.ok) throw new Error(d.detail || r.statusText);
    if (!d.report) {
      st.textContent = "该场景还没有预处理报告，点「预处理预览」跑一次即可";
      return;
    }
    renderPpReport(d.report);
    st.textContent = `已载入 ${d.report.generated || ""} 的报告`;
  } catch (err) {
    st.textContent = "读取报告失败: " + err.message;
    st.classList.add("err");
  }
});


// 上传已处理好的 TIF → 预览 + 统计（支持多选）
async function uploadTifFiles(files) {
  if (!files.length) return;
  const st = $("#process-status");
  st.classList.remove("err");
  st.textContent = `上传 ${files.length} 个 TIF 中…`;
  try {
    const r = await apiFetch("/api/upload-tif", { method: "POST", body: filesToForm(files, "files") });
    const d = await readJson(r);
    if (!r.ok) throw new Error(d.detail || r.statusText);
    st.textContent = `已导入 ${d.length} 个 TIF 结果`;
    loadResults("UPLOADED");
  } catch (err) {
    st.textContent = "TIF 上传失败: " + err.message;
    st.classList.add("err");
  }
}
$("#tif-file").addEventListener("change", async (e) => {
  await uploadTifFiles(filesOf(e.target));
  e.target.value = "";
});

// 上传影像 ZIP 场景包（支持多选 + 批量端点，部分失败隔离）
async function uploadSceneFiles(files) {
  if (!files.length) return;
  const st = $("#process-status");
  st.classList.remove("err");
  st.textContent = `上传 ${files.length} 个影像包中…`;
  try {
    const r = await apiFetch("/api/upload/batch", { method: "POST", body: filesToForm(files, "files") });
    const d = await readJson(r);
    if (!r.ok) throw new Error(d.detail || r.statusText);
    const ids = (d.ok || []).map((x) => x.scene_id).filter(Boolean);
    ids.forEach((id) => selScenes.add(id));   // 加入处理选中集
    if (ids.length) selScene = ids[0];
    const { msg, hasFail } = summarizeBatch(d, "场景");
    st.textContent = msg + (ids.length ? "（已勾选，可直接开始处理）" : "");
    if (hasFail) st.classList.add("err");
    await loadScenes();
  } catch (err) {
    st.textContent = "上传失败: " + err.message;
    st.classList.add("err");
  }
}
$("#scene-file").addEventListener("change", async (e) => {
  await uploadSceneFiles(filesOf(e.target));
  e.target.value = "";
});

// 文件夹自动检索：递归收集其中所有文件，按后缀分类导入
$("#scene-folder").addEventListener("change", async (e) => {
  const all = filesOf(e.target);
  e.target.value = "";
  if (!all.length) return;
  const zips = all.filter(DATA_EXT.archive);
  const tifs = all.filter(DATA_EXT.tif);
  const skipped = all.length - zips.length - tifs.length;
  if (!zips.length && !tifs.length) {
    toast("文件夹中未发现支持的影像包（.zip/.tar/.tar.gz/.tgz）或 TIF 文件");
    $("#process-status").textContent = "文件夹中未发现支持的影像包（.zip/.tar/.tar.gz/.tgz）或 TIF 文件";
    $("#process-status").classList.add("err");
    return;
  }
  toast(`检索到 ${zips.length} 个影像包、${tifs.length} 个 TIF，跳过 ${skipped} 个其他文件`);
  if (zips.length) await uploadSceneFiles(zips);
  if (tifs.length) await uploadTifFiles(tifs);
});

/* ---------- 边界裁剪（可选） ---------- */
/* 边界只临时用：后端仅内存缓存，不落盘、不进历史；离开页面即释放 */
let clipAoi = null;           // {id, name, area_km2, vertices, parts, bbox, preview}
let clipModalMap = null;
let clipModalLayer = null;

function releaseAoi(aoi) {
  if (!aoi || !aoi.id) return;
  try {
    apiFetch("/api/aoi/" + aoi.id, { method: "DELETE", keepalive: true }).catch(() => {});
  } catch {}
}

function setClipState() {
  const has = !!clipAoi;
  $("#btn-clip-preview").disabled = !has;
  $("#btn-clip-clear").disabled = !has;
  const el = $("#clip-info");
  el.classList.remove("err");
  if (!has) {
    el.textContent = "未选择边界文件；不勾选则处理整个影像";
    return;
  }
  el.innerHTML = `已加载 <b>${escH(clipAoi.name)}</b> · 面积 ${escH(clipAoi.area_km2)} km²`
    + ` · ${escH(clipAoi.vertices)} 个顶点`
    + (clipAoi.parts > 1 ? ` · ${escH(clipAoi.parts)} 个面` : "")
    + ` · ${$("#clip-kml").checked ? "已启用" : "未启用（勾选上方选项后生效）"}`
    + ` · <span class="tmp-tag">临时边界，不保存</span>`;
}

async function uploadClipFile(f) {
  const ext = f.name.toLowerCase().split(".").pop();
  const fd = new FormData();
  if (ext === "shp" || ext === "zip") {
    // SHP 由浏览器转 GeoJSON（后端只解析 KML/KMZ/GeoJSON）
    const gj = await shp(await f.arrayBuffer());
    const fc = Array.isArray(gj)
      ? { type: "FeatureCollection", features: gj.flatMap((g) => g.features || []) }
      : gj;
    fd.append("file",
      new Blob([JSON.stringify(fc)], { type: "application/geo+json" }),
      f.name.replace(/\.(shp|zip)$/i, "") + ".geojson");
  } else {
    fd.append("file", f);
  }
  const r = await apiFetch("/api/aoi", { method: "POST", body: fd });
  const d = await readJson(r);
  if (!r.ok) throw new Error(d.detail || r.statusText);
  return d;
}

$("#clip-file").addEventListener("change", async (e) => {
  const f = e.target.files[0];
  if (!f) return;
  const el = $("#clip-info");
  const oldAoi = clipAoi;               // 暂存旧边界，成功后再释放（失败时保留）
  el.classList.remove("err");
  el.textContent = "解析边界中…";
  try {
    const aoi = await uploadClipFile(f);
    if (oldAoi) releaseAoi(oldAoi);     // 仅在成功后释放旧边界
    clipAoi = aoi;
    $("#clip-kml").checked = true;        // 上传即启用，可随时取消勾选
  } catch (err) {
    if (oldAoi) clipAoi = oldAoi;
    el.textContent = "边界解析失败: " + (err && err.message ? err.message : err);
    el.classList.add("err");
    e.target.value = "";
    return;                              // 不调用 setState，保留错误提示
  }
  setClipState();
  e.target.value = "";
});

$("#clip-kml").addEventListener("change", () => {
  if (clipAoi) setClipState();
});

$("#btn-clip-clear").addEventListener("click", () => {
  releaseAoi(clipAoi);                    // 立即释放后端内存中的临时边界
  clipAoi = null;
  $("#clip-kml").checked = false;
  setClipState();
});

function showClipPreview(aoi) {
  const a = (aoi && aoi.preview && aoi.bbox) ? aoi : clipAoi;   // 防止事件对象误传
  if (!a || !a.preview) return;
  const modal = $("#clip-modal");
  openModal(modal);
  if (!clipModalMap) {
    clipModalMap = L.map("clip-map", { zoomControl: true })
      .setView([a.bbox[1], a.bbox[0]], 12);
    const vec = L.tileLayer(
      "https://webrd0{s}.is.autonavi.com/appmaptile?lang=zh_cn&size=1&scale=1&style=8&x={x}&y={y}&z={z}",
      { subdomains: ["1", "2", "3", "4"], maxZoom: 18 });
    const img = L.tileLayer(
      "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
      { maxZoom: 18, attribution: "© ESRI" });
    img.addTo(clipModalMap);   // 边界预览同样默认无偏移底图
    L.control.layers({ "影像（ESRI 无偏移）": img, "矢量（高德 GCJ-02 有偏移）": vec }, null,
      { position: "topright", collapsed: true }).addTo(clipModalMap);
  }
  if (clipModalLayer) clipModalMap.removeLayer(clipModalLayer);
  clipModalLayer = L.geoJSON(a.preview, {
    style: { color: "#22d3ee", weight: 2, fillColor: "#38bdf8", fillOpacity: 0.15 },
  }).addTo(clipModalMap);
  const b = clipModalLayer.getBounds();
  if (b.isValid()) clipModalMap.fitBounds(b, { padding: [16, 16] });
  $("#clip-modal-title").textContent = "边界预览 · " + a.name;
  $("#clip-modal-info").textContent =
    `${a.area_km2} km² · ${a.vertices} 个顶点 · 外包框 `
    + a.bbox.map((v) => v.toFixed(4)).join(", ");
  setTimeout(() => clipModalMap.invalidateSize(), 80);
}

$("#btn-clip-preview").addEventListener("click", () => showClipPreview());
["clip-modal-close", "clip-modal-ok"].forEach((id) =>
  $("#" + id).addEventListener("click", () => closeModal($("#clip-modal"))));
$("#clip-modal").addEventListener("click", (e) => {
  if (e.target.id === "clip-modal") closeModal($("#clip-modal"));
});

/* ---------- 指数处理 ---------- */
$("#btn-process").addEventListener("click", async () => {
  const st = $("#process-status");
  if (st.dataset.busy) return;              // 防重复点击
  st.classList.remove("err");
  const ids = [...selScenes];
  if (!ids.length) {
    st.textContent = "请先勾选场景（点击场景行或多选框，可多选批量计算）";
    st.classList.add("err");
    return;
  }
  const sarIds = ids.filter((id) => {
    const s = sceneIndex.get(id);
    return s && s.kind === "sar";
  });
  if (sarIds.length) {
    st.textContent = `所选 ${sarIds.length} 景为 SAR 场景，请到「InSAR 形变」页处理；已跳过`;
    sarIds.forEach((id) => selScenes.delete(id));
    st.classList.add("err");
    renderSceneList();
    updateSceneCount();
  }
  const finalIds = ids.filter((id) => selScenes.has(id));
  if (!finalIds.length) return;
  const indices = [...$$("#idx-grid input:checked")].map((c) => c.value);
  if (!indices.length) { st.textContent = "请至少勾选一个指数"; st.classList.add("err"); return; }
  const body = { scene_ids: finalIds, indices, options: readOptions() };
  if ($("#clip-aoi").checked) {
    try { body.bbox = getBbox(); }
    catch (e) { st.textContent = e.message; st.classList.add("err"); return; }
  }
  if ($("#clip-kml").checked) {
    if (!clipAoi) {
      st.textContent = "已勾选「按边界文件精确裁剪」，请先上传边界文件（KML / KMZ / GeoJSON / SHP）";
      st.classList.add("err");
      return;
    }
    body.clip = { aoi_id: clipAoi.id };
  }
  let active = null;
  try {
    st.dataset.busy = "1";
    active = requestWithProgress("/api/process", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    }, { statusEl: st, label: "正在启动批处理" });
    attachCancel(st, active);
    await active;
    const opt = readOptions();
    const mp = parseInt(opt.max_px || "0", 10);
    const out = ($("#res-path").value || "").trim();
    st.textContent = `已启动：${finalIds.length} 景 × ${indices.length} 个指数`
      + `（预处理 ${ppLabel(opt.preprocess, opt.pp_method)}`
      + `，云掩膜 ${opt.mask === "none" ? "关闭" : opt.mask === "strict" ? "严格" : "常规"}`
      + `，膨胀 ${opt.dilate}px`
      + (mp ? `，降采样上限 ${(mp / 1e4).toFixed(0)} 万像元` : "")
      + (body.clip ? `，按边界「${clipAoi.name}」精确裁剪（${clipAoi.area_km2} km²）` : "")
      + `）` + (out ? ` · 输出到 ${out}` : "") + " · 可在「历史记录」重跑";
  } catch (err) {
    st.textContent = operationError(err, active || {}, "启动失败");
    st.classList.add("err");
  } finally {
    delete st.dataset.busy;
  }
});

function ppLabel(mode, method) {
  if (mode === "calib") return "仅辐射定标";
  if (mode === "atcorr") return "定标+大气校正" + (method === "dos_swir" ? "(SWIR)" : "");
  return "产品自带";
}

const HIST_COLORS = {
  NDVI: "#22c55e", FVC: "#22c55e", SAVI: "#22c55e", EVI: "#22c55e",
  NDWI: "#3b82f6", BSI: "#d97706", LST: "#f97316", TVDI: "#ef4444",
  RSEI: "#10b981",
};

function histSvg(hist, color) {
  const counts = (hist && hist.counts) || [];
  if (!counts.length) return "";
  const max = Math.max(1, ...counts);
  const n = counts.length;
  const w = 100 / n;
  const bars = counts.map((c, i) => {
    const h = (c / max) * 28;
    return `<rect x="${(i * w).toFixed(2)}" y="${(28 - h).toFixed(2)}" `
      + `width="${(w * 0.8).toFixed(2)}" height="${h.toFixed(2)}" fill="${color}"/>`;
  }).join("");
  return `<svg class="hist" viewBox="0 0 100 28" preserveAspectRatio="none">${bars}</svg>`;
}

function ppTitle(pp) {
  if (!pp) return "";
  let t = `预处理：${pp.mode_label || pp.mode}`;
  if (pp.mode === "atcorr") t += `（${pp.method} · 暗像元 ${pp.pct}%）`;
  if (pp.level) t += ` · ${pp.level === "L1" ? "L1 TOA" : "L2 SR"}`;
  if (pp.meta_source) t += ` · 系数 ${pp.meta_source}`;
  return t;
}

function resultCard(sid, it) {
  const card = document.createElement("div");
  if (it.error && !it.preview) {
    card.className = "result-card err-card";
    card.innerHTML = `<div class="r-body"><div class="r-title">${escH(it.index || "计算失败")}</div>
      <div class="r-stats">${escH(it.error)}</div>
      <div class="r-actions"><button class="btn small ghost r-full-retry" title="整景计算后按原边界裁剪输出，边界内无像元时自动关云掩膜兜底">整景重试</button></div></div>`;
    const fsBtn = card.querySelector(".r-full-retry");
    if (fsBtn) fsBtn.addEventListener("click", () => fullSceneRetryFromCard(sid, it));
    return card;
  }
  const s = it.stats || {};
  const preview = safeUrl(previewUrl(sid, it));
  const clsPreview = safeUrl(bustPreview(it.class_preview));
  const unit = it.unit ? ` ${escH(it.unit)}` : "";
  const area = s.area_km2 != null ? ` · 有效面积 ${escH(s.area_km2)} km²` : "";
  const color = HIST_COLORS[it.index] || "#64748b";
  const cls = it.classes || [];
  const clsHtml = cls.length
    ? `<div class="r-classes">${cls.map((c, i) =>
        `<span class="chip" style="--c:${safeColor((it.class_colors || [])[i])}">
          <em></em>${escH(c.label)}<b>${escH(c.pct)}%</b>${
          c.area_km2 != null ? `<i>${escH(c.area_km2)}km²</i>` : ""}</span>`).join("")}</div>`
    : "";
  const warns = (it.quality && it.quality.warnings) || [];
  const warnHtml = warns.length
    ? `<div class="r-warn" title="结果可信度提示">⚠ ${escH(warns.join("；"))}</div>` : "";
  const lines = [];
  if (it.clip) {
    lines.push(escH(`边界裁剪 ${it.clip.name}`
      + (it.clip.area_km2 != null ? `（几何 ${it.clip.area_km2} km²`
        + (it.clip.raster_area_km2 != null ? ` / 栅格 ${it.clip.raster_area_km2} km²` : "")
        + "）" : "")));
  }
  if (it.ndvi_soil != null) lines.push(escH(`端元 裸土 ${it.ndvi_soil} / 植被 ${it.ndvi_veg}`));
  if (it.dry_edge) lines.push(escH(it.dry_edge));
  if (it.wet_edge) lines.push(escH(it.wet_edge));
  if (it.pca_variance_pct != null) lines.push(escH(`PC1 方差占比 ${it.pca_variance_pct}%`));
  if (it.loadings) {
    lines.push(escH("载荷 " + Object.entries(it.loadings).map(([k, v]) => `${k} ${v}`).join(" · ")));
  }
  if (it.preprocess && it.preprocess.applied) lines.push(escH(ppTitle(it.preprocess)));
  if (it.note) lines.push(escH(it.note));
  const infoHtml = lines.length
    ? `<div class="r-info">${lines.map((l) => `<div>${l}</div>`).join("")}</div>` : "";
  const params = it.params && Object.keys(it.params).length
    ? escH(Object.entries(it.params).map(([k, v]) => `${k}=${v}`).join(" · ")) : "";

  card.className = "result-card";
  card.innerHTML = `
    ${preview ? `<img src="${escH(preview)}" alt="${escH(it.index)}" loading="lazy">` : ""}
    <div class="r-body">
      <div class="r-title">${escH(it.index)}
        ${it.mask_strategy === "none" ? `<span class="r-tag" title="云掩膜已关闭；剩余空值均为填充/饱和等无效像元。注意：从历史记录重跑会沿用当时的掩膜设置">无掩膜</span>` : ""}
        ${it.cloud_mask_pct != null ? `<span class="r-tag" title="云掩膜剔除比例">云 ${escH(it.cloud_mask_pct)}%</span>` : ""}
        ${it.max_px ? `<span class="r-tag" title="按 ${escH(it.max_px)} 像元上限降采样计算，像元尺寸已变粗">降采样</span>` : ""}
        ${it.clip ? `<span class="r-tag clip" title="按边界多边形裁剪，边界外为 NoData">边界裁剪</span>` : ""}
        ${it.full_scene_retry ? `<span class="r-tag" title="整景计算后按边界裁剪输出，避免边界内样本不足">整景重试</span>` : ""}
        ${it.fallback_no_mask ? `<span class="r-tag" title="边界内无有效像元，已自动关闭云掩膜兜底，结果可能含云">无掩膜兜底</span>` : ""}
        ${it.preprocess && it.preprocess.applied
          ? `<span class="r-tag clip" title="${escH(ppTitle(it.preprocess))}">预处理</span>` : ""}
        ${it.normalization && it.normalization.applied ? `<span class="r-tag clip" title="${escH(it.normalization.note || "")}">辐射归一化</span>` : ""}
      </div>
      <div class="r-stats">min ${escH(s.min ?? "-")} · mean ${escH(s.mean ?? "-")} · max ${escH(s.max ?? "-")}${unit}
        <br>P50 ${escH(s.p50 ?? "-")} · 有效像元 ${escH(s.valid_pct ?? "-")}%${area}</div>
      ${histSvg(it.hist, color)}
      <div class="r-histlab"><span>${escH(s.min ?? "")}</span><span>${escH(s.max ?? "")}</span></div>
      ${warnHtml}
      ${clsHtml}
      ${infoHtml}
      ${params ? `<div class="r-param">${params}</div>` : ""}
      <div class="r-actions">
        <a class="btn small primary" href="${escH(`/api/download-result/${encodeURIComponent(sid)}/${encodeURIComponent(it.index)}`)}" download>下载 GeoTIFF</a>
        ${clsPreview ? `<a class="btn small ghost" href="${escH(clsPreview)}" target="_blank" rel="noopener noreferrer">分级图</a>` : ""}
        ${symBtns(sid, it.index, it.symbology)}
        <button class="btn small ghost r-zoom">放大</button>
        ${preview ? `<button class="btn small ghost r-compare" title="与另一张结果做卷帘对比">⇔ 对比</button>` : ""}
        ${it.out_dir ? `<button class="btn small ghost r-dir" title="${escH(it.out_dir)}">📂 目录</button>` : ""}
      </div>
    </div>`;
  card.querySelector(".r-zoom").addEventListener("click", () => {
    if (preview && typeof showLightbox === "function") {
      showLightbox(preview, { name: `${it.index} · ${sid}`, text: "点击任意处关闭" });
    } else if (preview) {
      window.open(preview, "_blank", "noopener,noreferrer");
    }
  });
  const cb = card.querySelector(".r-compare");
  if (cb) cb.addEventListener("click", () => pickCompare(preview, `${it.index} · ${sid}`));
  const db = card.querySelector(".r-dir");
  if (db) db.addEventListener("click", () => revealDir(it.out_dir));
  return card;
}

/* 失败结果卡片「整景重试」：优先复用内存里匹配的失败 process 任务（原参数、
   边界几何完整），走任务级端点；找不到则回退用当前界面参数重新投递。 */
async function fullSceneRetryFromCard(sid, it) {
  const idx = String(it.index || "").toUpperCase();
  // 1) 在已知失败/取消/中断的 process 任务里，找场景+指数都匹配的最近一个
  let hit = null;
  taskData.forEach((t) => {
    if (hit || t.kind !== "process") return;
    if (!["failed", "cancelled", "interrupted"].includes(t.status)) return;
    const p = t.payload || {};
    const scenes = p.scene_ids || (p.scene_id ? [p.scene_id] : []);
    if (!scenes.includes(sid)) return;
    if (idx && !(p.indices || []).some((x) => String(x).toUpperCase() === idx)) return;
    hit = t;
  });
  if (hit) {
    if (actionInFlight.has(hit.task_id)) return;   // 该任务已有重试在途，忽略重复提交
    actionInFlight.add(hit.task_id);
    try {
      await taskAction(hit.task_id, "retry-full-scene");
    } catch (_) { /* 错误已由 taskAction 提示 */ }
    finally { actionInFlight.delete(hit.task_id); }
    return;
  }
  // 2) 回退：用当前界面参数构造一次整景重试（场景至少含该失败场景）
  try {
    const body = {
      scene_ids: [sid], indices: idx ? [idx] : [...$$("#idx-grid input:checked")].map((c) => c.value),
      options: readOptions(), full_scene_retry: true,
    };
    if (!body.indices.length) throw new Error("请先在指数处理页勾选要重试的指数");
    if ($("#clip-kml") && $("#clip-kml").checked && clipAoi) body.clip = { aoi_id: clipAoi.id };
    else if ($("#clip-aoi") && $("#clip-aoi").checked) body.bbox = getBbox();
    const r = await apiFetch("/api/process", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const d = await readJson(r);
    if (!r.ok) throw new Error(d.detail || r.statusText);
    const st = $("#process-status");
    if (st) st.textContent = "已启动整景重试，请到任务列表查看进度";
  } catch (err) {
    alert("整景重试失败: " + err.message);
  }
}

function symBtns(sid, index, sym) {
  if (!sym) return "";
  const link = (u, label, title) => {
    const url = safeUrl(u);
    return url ? `<a class="btn small ghost" href="${escH(url)}" download title="${title}">${label}</a>` : "";
  };
  const items = [
    link(sym.lyrx, ".lyrx", "ArcGIS Pro 分级渲染（与预览一致）"),
    link(sym.clr, ".clr", "ESRI 调色板：ArcMap 中「唯一值 → 导入调色板」"),
    link(sym.qml, ".qml", "QGIS 分级渲染"),
    link(sym.class_tif, "分类TIF", "带内嵌配色的分类栅格，ArcGIS/QGIS 打开即配色"),
  ].filter(Boolean).join("");
  if (!items) return "";
  return `<span class="sym-btns" title="ArcGIS 符号化文件：ArcMap 生成 .lyr 请用 tools/make_lyr.py（arcpy 环境）；配色断点见 ${escH(index)}_symbology.json">${items}</span>`;
}

async function revealDir(path) {
  const st = $("#process-status");
  st.classList.remove("err");
  try {
    const r = await apiFetch("/api/reveal", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path, kind: "results" }),
    });
    const d = await readJson(r);
    if (!r.ok) throw new Error(d.detail || r.statusText);
  } catch (e) {
    st.textContent = "打开目录失败: " + e.message;
    st.classList.add("err");
  }
}

async function loadSummary() {
  const a = $("#summary-link");
  try {
    const r = await apiFetch("/api/summary/latest");
    const d = await readJson(r);
    if (d.exists) {
      a.href = safeUrl(d.url) || "#";   // 拒绝 javascript: 等危险链接
      a.textContent = d.count > 1 ? `📊 汇总表（${d.count} 份）` : "📊 汇总表";
      a.title = "最近一次批处理汇总：" + String(d.name || "");   // 用属性赋值，不走 innerHTML
      a.style.display = "";
    } else {
      a.style.display = "none";
    }
  } catch {
    a.style.display = "none";
  }
}

/* 并发上限执行器：用 allSettled 保证单景失败不影响其余场景 */
async function mapLimitSettled(items, limit, fn) {
  const out = new Array(items.length);
  let cursor = 0;
  const workers = Array.from({ length: Math.min(limit, items.length) }, async () => {
    for (;;) {
      const idx = cursor++;
      if (idx >= items.length) break;
      try { out[idx] = { status: "fulfilled", value: await fn(items[idx], idx) }; }
      catch (e) { out[idx] = { status: "rejected", reason: e }; }
    }
  });
  await Promise.allSettled(workers);
  return out;
}

let lastResultLoad = null;   // 供「重试」使用
let _resultLoadGen = 0;      // 请求代数：切任务/连点重试时，只渲染最新一次响应
async function loadResults(sceneIds, opts = {}) {
  const gen = ++_resultLoadGen;
  const ids = (Array.isArray(sceneIds) ? sceneIds : [sceneIds]).filter(Boolean);
  const wantIdx = (opts.indices || []).map((x) => String(x).toUpperCase()).filter(Boolean);
  const gal = $("#result-gallery");
  gal.innerHTML = "";
  $("#result-scene-label").textContent = opts.note || "";
  lastResultLoad = [sceneIds, opts];
  if (!ids.length) return;
  const settled = await mapLimitSettled(ids, 6, async (sid) => {
    const r = await apiFetch(`/api/results/${encodeURIComponent(sid)}`);
    if (r.status === 404) return { sid, items: [], missing: true };
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    let items = await readJson(r);
    if (!Array.isArray(items)) throw new Error("返回格式异常");
    if (wantIdx.length) items = items.filter((it) => wantIdx.includes(String(it.index || "").toUpperCase()));
    return { sid, items };
  });
  if (gen !== _resultLoadGen) return;   // 已有更新的加载请求，丢弃本次过期响应
  const groups = [];
  const missing = [], failed = [];
  settled.forEach((res, i) => {
    const sid = ids[i];
    if (res.status === "fulfilled" && res.value && !res.value.missing) groups.push(res.value);
    else if (res.status === "fulfilled" && res.value && res.value.missing) missing.push(sid);
    else failed.push({ sid, reason: res.reason });
  });
  const showLoadErrors = () => {
    if (!missing.length && !failed.length) return;
    const box = document.createElement("div");
    box.className = "result-load-fail";
    const parts = [];
    if (missing.length) parts.push(`${missing.length} 景无结果（404）`);
    if (failed.length) parts.push(`${failed.length} 景读取失败（${escH(String(failed[0].reason?.message || "网络异常"))}）`);
    box.innerHTML = `<span class="hint">${parts.join("；")}。</span>
      <button class="btn small ghost" data-retry-results>重试</button>`;
    gal.appendChild(box);
  };
  if (!groups.some((g) => g.items.length)) {
    gal.innerHTML = `<span class="hint">该任务暂无处理结果${wantIdx.length ? `（${escH(wantIdx.join("/"))}）` : ""}</span>`;
    showLoadErrors();
    return;
  }
  if (ids.length === 1) {
    const meta = sceneIndex.get(ids[0]) || {};
    $("#result-scene-label").textContent =
      (opts.note ? opts.note + " ｜ " : "") +
      `${meta.date || "?"} · ${sceneLabel(meta) || ids[0].slice(0, 40)}`;
  } else {
    $("#result-scene-label").textContent =
      (opts.note ? opts.note + " ｜ " : "") + `${groups.length} 景`;
  }
  groups.forEach(({ sid, items }) => {
    if (ids.length > 1) {
      const meta = sceneIndex.get(sid) || {};
      const h = document.createElement("div");
      h.className = "gallery-sep";
      h.textContent = `${meta.date || "?"} · ${sceneLabel(meta) || sid}`;
      gal.appendChild(h);
    }
    if (!items.length) {
      const e = document.createElement("div");
      e.className = "hint";
      e.textContent = "该场景暂无计算结果";
      gal.appendChild(e);
    }
    items.forEach((it) => gal.appendChild(resultCard(sid, it)));
  });
  showLoadErrors();
}

/* 结果区重试按钮（事件委托） */
$("#result-gallery").addEventListener("click", (e) => {
  if (e.target.closest("[data-retry-results]") && lastResultLoad) {
    loadResults(...lastResultLoad);
  }
});

/* ---------- 设置 ---------- */
/* 密码/令牌只在后端留存掩码，前端不回填任何真实值；用布尔标志表示是否已设置 */
let hasSentinelPass = false, hasLandsatToken = false;
async function loadSettings() {
  const st = $("#settings-status");
  try {
    const r = await apiFetch("/api/settings");
    const d = await readJson(r);
    if (!r.ok) throw new Error(d.detail || r.statusText);
    $("#s-user").value = d.sentinel_username || "";
    $("#l-user").value = d.landsat_username || "";
    $("#s-pass").value = "";
    $("#l-token").value = "";
    hasSentinelPass = !!d.sentinel_password_set;
    hasLandsatToken = !!d.landsat_token_set;
    const envHint = (k, base) => d[k] ? "已由环境变量覆盖（此处修改无效）" : (base ? "已设置（留空保持不变）" : "未设置");
    $("#s-user").placeholder = envHint("sentinel_username_env", !!d.sentinel_username);
    $("#l-user").placeholder = envHint("landsat_username_env", !!d.landsat_username);
    $("#s-pass").placeholder = envHint("sentinel_password_env", hasSentinelPass);
    $("#l-token").placeholder = envHint("landsat_token_env", hasLandsatToken);
    $("#s-user").readOnly = !!d.sentinel_username_env;
    $("#l-user").readOnly = !!d.landsat_username_env;
    $("#s-pass").readOnly = !!d.sentinel_password_env;
    $("#l-token").readOnly = !!d.landsat_token_env;
  } catch (e) {
    st.textContent = "读取设置失败: " + e.message;
    st.classList.add("err");
  }
}
$("#btn-save-settings").addEventListener("click", async () => {
  const st = $("#settings-status");
  st.classList.remove("err");
  const body = {};
  if ($("#s-user").value) body.sentinel_username = $("#s-user").value;
  if ($("#s-pass").value) body.sentinel_password = $("#s-pass").value;
  if ($("#l-user").value) body.landsat_username = $("#l-user").value;
  if ($("#l-token").value) body.landsat_token = $("#l-token").value;
  try {
    st.textContent = "保存中…";
    const r = await apiFetch("/api/settings", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    const d = await readJson(r);
    if (!r.ok) throw new Error(d.detail || r.statusText);
    const ignored = d.ignored_env_fields || [];
    st.textContent = ignored.length
      ? `已保存 ✓，但以下字段由环境变量覆盖、未生效：${ignored.join("、")}`
      : "已保存 ✓（留空的凭据保持不变）";
    await loadSettings();
  } catch (e) {
    st.textContent = "保存失败: " + e.message;
    st.classList.add("err");
  }
});

/* ---------- 时序分析 ---------- */
let seriesClipAoi = null;     // 时序/差值共用边界，与指数处理页逻辑一致

function setSeriesClipState() {
  const has = !!seriesClipAoi;
  $("#btn-sclip-preview").disabled = !has;
  $("#btn-sclip-clear").disabled = !has;
  const el = $("#sclip-info");
  el.classList.remove("err");
  if (!has) {
    el.textContent = "未选择边界文件；不勾选则按场景/检索框范围计算";
    return;
  }
  el.innerHTML = `已加载 <b>${escH(seriesClipAoi.name)}</b> · 面积 ${escH(seriesClipAoi.area_km2)} km²`
    + ` · ${escH(seriesClipAoi.vertices)} 个顶点`
    + (seriesClipAoi.parts > 1 ? ` · ${escH(seriesClipAoi.parts)} 个面` : "")
    + ` · ${$("#sclip-kml").checked ? "已启用" : "未启用（勾选上方选项后生效）"}`
    + ` · <span class="tmp-tag">临时边界，不保存</span>`;
}

function seriesClipPayload() {
  if (seriesClipAoi && $("#sclip-kml").checked) return { aoi_id: seriesClipAoi.id };
  return null;
}

$("#sclip-file").addEventListener("change", async (e) => {
  const f = e.target.files[0];
  if (!f) return;
  const el = $("#sclip-info");
  const oldAoi = seriesClipAoi;         // 暂存旧边界，成功后再释放（失败时保留）
  el.classList.remove("err");
  el.textContent = "解析边界中…";
  try {
    const aoi = await uploadClipFile(f);
    if (oldAoi) releaseAoi(oldAoi);     // 仅在成功后释放旧边界
    seriesClipAoi = aoi;
    $("#sclip-kml").checked = true;        // 上传即启用，可随时取消勾选
  } catch (err) {
    if (oldAoi) seriesClipAoi = oldAoi;
    el.textContent = "边界解析失败: " + (err && err.message ? err.message : err);
    el.classList.add("err");
    e.target.value = "";
    return;                              // 不调用 setState，保留错误提示
  }
  setSeriesClipState();
  e.target.value = "";
});

$("#sclip-kml").addEventListener("change", () => {
  if (seriesClipAoi) setSeriesClipState();
});

$("#btn-sclip-clear").addEventListener("click", () => {
  releaseAoi(seriesClipAoi);
  seriesClipAoi = null;
  $("#sclip-kml").checked = false;
  setSeriesClipState();
});

$("#btn-sclip-preview").addEventListener("click", () => showClipPreview(seriesClipAoi));

/* 离开页面时释放临时边界（后端只做内存缓存，不留下任何文件） */
window.addEventListener("pagehide", () => {
  releaseAoi(clipAoi);
  releaseAoi(seriesClipAoi);
  releaseAoi(miningClipAoi);
  if (typeof ecoClipAoi !== "undefined") releaseAoi(ecoClipAoi);
});

let seriesInit = false;
async function initSeries() {
  await loadScenes();
  const box = $("#series-scenes");
  const optical = visibleScenes();
  if (!optical.length) {
    box.innerHTML = `<span class="hint">暂无已下载场景，请先在检索下载页下载或上传影像</span>`;
    return;
  }
  // 切回页签会重建列表：先记住已勾选场景与差值选择，重建后恢复，
  // 避免用户勾选的时序场景被静默清空。
  const prevChecked = new Set([...$$("#series-scenes .ser-pick:checked")].map((el) => el.value));
  const prevA = $("#diff-a").value, prevB = $("#diff-b").value;
  const sorted = optical.slice().sort((a, b) => (a.date || "").localeCompare(b.date || ""));
  const ids = new Set(sorted.map((s) => s.scene_id));
  box.innerHTML = sorted.map((s) => `
    <label class="scene-pick"><input type="checkbox" class="ser-pick" value="${escH(s.scene_id)}"${prevChecked.has(s.scene_id) ? " checked" : ""}>
      <span title="${escH(sceneLabel(s))}">${escH(s.date || "?")} · ${escH(s.source)}${s.has_thermal ? " · 温度" : ""}</span>
    </label>`).join("");
  const opts = sorted.map((s) =>
    `<option value="${escH(s.scene_id)}">${escH(s.date || "?")} · ${escH(sceneLabel(s).slice(0, 40))}</option>`).join("");
  $("#diff-a").innerHTML = opts;
  $("#diff-b").innerHTML = opts;
  if (sorted.length > 1) {
    $("#diff-a").value = ids.has(prevA) ? prevA : sorted[0].scene_id;
    $("#diff-b").value = ids.has(prevB) ? prevB : sorted[sorted.length - 1].scene_id;
  }
  seriesInit = true;
}

/* 时序/差值取检索页 AOI：未设置或非法时自动取消勾选并按整景计算，并给出提示 */
function seriesBbox(statusEl) {
  if (!$("#series-clip").checked) return null;
  const b = ["w-x1", "w-y1", "w-x2", "w-y2"].map((i) => parseFloat($("#" + i).value));
  const bad = validateBbox(b);
  if (bad) {
    $("#series-clip").checked = false;
    markBboxValidity(true);
    if (statusEl) {
      statusEl.classList.remove("err");
      statusEl.textContent = "检索页未设置有效 AOI（" + bad + "），已取消勾选「使用检索页 AOI」，将按整景计算";
    }
    return null;
  }
  markBboxValidity(false);
  return b;
}

/* 场景搜索过滤（日期 / 来源 / 场景号） */
$("#series-q").addEventListener("input", () => {
  const q = $("#series-q").value.trim().toLowerCase();
  $$("#series-scenes .scene-pick").forEach((lb) => {
    lb.style.display = (!q || lb.textContent.toLowerCase().includes(q)) ? "" : "none";
  });
});

$("#btn-series").addEventListener("click", async () => {
  const st = $("#series-status");
  st.classList.remove("err");
  const ids = [...$$(".ser-pick:checked")].map((c) => c.value);
  if (ids.length < 2) { st.textContent = "请至少勾选 2 景场景"; st.classList.add("err"); return; }
  if (st.dataset.busy) return;              // 防重复点击
  st.dataset.busy = "1";
  const bbox = seriesBbox(st);              // 无有效 AOI 时自动取消勾选并按整景
  const norm = $("#series-norm").checked ? "pif" : "none";
  const clip = seriesClipPayload();
  let active = null;
  try {
    active = requestWithProgress("/api/timeseries", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ scene_ids: ids, index: $("#series-index").value, bbox, norm, clip }),
    }, { statusEl: st, label: `正在计算 ${ids.length} 景时序` + (!bbox ? "（按整景）" : "") });
    attachCancel(st, active);
    const d = await active;
    if (!Array.isArray(d)) throw new Error("服务端返回格式异常");
    const ok = d.filter((x) => x.stats && !x.error);
    st.textContent = `完成：${ok.length} 景有效` + (d.length > ok.length ? `，${d.length - ok.length} 景失败` : "")
      + (norm !== "none" ? " · 已相对辐射归一化" : "")
      + (clip ? " · 已按边界裁剪" : "");
    const idxName = $("#series-index").value;
    const an = analyzeSeries(ok);
    const normalized = norm !== "none" && idxName !== "LST";
    drawSeriesChart(ok, idxName, normalized, an);
    $("#series-analysis").innerHTML =
      seriesConclusionHtml(an, idxName, ok, normalized)
      || `<span class="hint">有效期数不足，无法给出分析结论</span>`;
  } catch (err) {
    st.textContent = operationError(err, active || {}, "时序计算失败");
    st.classList.add("err");
  } finally {
    delete st.dataset.busy;
  }
});

function drawSeriesChart(points, indexName, normalized, an) {
  const box = $("#series-chart");
  if (!points.length) { box.innerHTML = `<span class="hint">无有效结果</span>`; return; }
  const W = 720, H = 320, pad = { l: 56, r: 16, t: 24, b: 46 };
  const means = points.map((p) => p.stats.mean);
  const hasP = (i) => typeof points[i].stats.p2 === "number"
    && typeof points[i].stats.p98 === "number";
  const allBand = points.every((_, i) => hasP(i));   // 所有点都有分位才画整带
  const anyBand = points.some((_, i) => hasP(i));
  const bandLo = points.map((p, i) => (hasP(i) ? p.stats.p2 : p.stats.min));
  const bandHi = points.map((p, i) => (hasP(i) ? p.stats.p98 : p.stats.max));
  const meds = points.map((p) => (typeof p.stats.p50 === "number" ? p.stats.p50 : p.stats.mean));
  const pool = means.concat(bandLo.filter(isFinite), bandHi.filter(isFinite));
  let lo = Math.min(...pool), hi = Math.max(...pool);
  if (hi - lo < 1e-6) { lo -= 0.05; hi += 0.05; }
  const span = hi - lo;
  lo -= span * 0.08; hi += span * 0.08;
  const x = (i) => pad.l + (points.length === 1 ? (W - pad.l - pad.r) / 2
    : (i * (W - pad.l - pad.r)) / (points.length - 1));
  const y = (v) => pad.t + (1 - (v - lo) / (hi - lo)) * (H - pad.t - pad.b);

  const gridLines = 5;
  let g = "";
  for (let k = 0; k <= gridLines; k++) {
    const v = lo + ((hi - lo) * k) / gridLines;
    const yy = y(v);
    g += `<line x1="${pad.l}" y1="${yy}" x2="${W - pad.r}" y2="${yy}" stroke="var(--chart-grid)"/>
          <text x="${pad.l - 8}" y="${yy + 4}" text-anchor="end" class="ax">${v.toFixed(3)}</text>`;
  }

  /* p2–p98 分布带：全部分位齐全画整带；否则只画相邻都有分位的分段，并标注缺口 */
  let bandSvg = "";
  if (allBand && points.length > 1) {
    const pts = [];
    points.forEach((p, i) => pts.push(`${x(i)},${y(bandHi[i])}`));
    for (let i = points.length - 1; i >= 0; i--) pts.push(`${x(i)},${y(bandLo[i])}`);
    bandSvg = `<polygon points="${pts.join(" ")}" fill="var(--chart-band)"
      stroke="var(--chart-band-edge)" stroke-width="1"/>`;
  } else if (anyBand) {
    for (let i = 0; i < points.length - 1; i++) {
      if (!hasP(i) || !hasP(i + 1)) continue;
      const poly = `${x(i)},${y(bandHi[i])} ${x(i + 1)},${y(bandHi[i + 1])} `
        + `${x(i + 1)},${y(bandLo[i + 1])} ${x(i)},${y(bandLo[i])}`;
      bandSvg += `<polygon points="${poly}" fill="var(--chart-band)"
        stroke="var(--chart-band-edge)" stroke-width="1"/>`;
    }
    points.forEach((p, i) => {
      if (!hasP(i)) return;
      if ((i === 0 || !hasP(i - 1)) && (i === points.length - 1 || !hasP(i + 1))) {
        bandSvg += `<line x1="${x(i)}" y1="${y(bandLo[i])}" x2="${x(i)}" y2="${y(bandHi[i])}"
          stroke="var(--chart-band-edge)" stroke-width="3" opacity=".8"/>`;
      }
    });
    if (bandSvg)
      bandSvg += `<text x="${W - pad.r}" y="${pad.t + 12}" text-anchor="end" class="ax"
        fill="var(--muted)">部分期缺少分位，仅绘制可用段</text>`;
  }

  const path = points.map((p, i) => `${i ? "L" : "M"}${x(i)},${y(p.stats.mean)}`).join(" ");
  const area = `${path} L${x(points.length - 1)},${H - pad.b} L${x(0)},${H - pad.b} Z`;
  const medPath = points.map((p, i) => `${i ? "L" : "M"}${x(i)},${y(meds[i])}`).join(" ");
  const dots = points.map((p, i) =>
    `<circle cx="${x(i)}" cy="${y(p.stats.mean)}" r="4" fill="var(--c-mean)" stroke="var(--bg)" stroke-width="1.5">
       <title>${escH(p.date)} · 均值 ${escH(p.stats.mean)}${typeof p.stats.p50 === "number" ? ` · 中位数 ${escH(p.stats.p50)}` : ""}${typeof p.stats.p2 === "number" ? ` · p2–p98 ${escH(p.stats.p2)}~${escH(p.stats.p98)}` : ""}</title></circle>
     <text x="${x(i)}" y="${H - pad.b + 18}" text-anchor="middle" class="ax">${escH((p.date || "").slice(2))}</text>`).join("");
  let trendSvg = "";
  if (an && points.length >= 3 && Array.isArray(an.fitted) && an.fitted.length === points.length) {
    trendSvg = `<line x1="${x(0)}" y1="${y(an.fitted[0])}" x2="${x(points.length - 1)}"
        y2="${y(an.fitted[points.length - 1])}" stroke="var(--c-trend)" stroke-width="2"
        stroke-dasharray="6 4" opacity=".85"/>`;
  }
  box.innerHTML = `<svg viewBox="0 0 ${W} ${H}" class="line-chart">
    ${g}
    ${bandSvg}
    <path d="${area}" fill="var(--accent-dim)"/>
    <path d="${path}" fill="none" stroke="var(--c-mean)" stroke-width="2.5" stroke-linejoin="round"/>
    <path d="${medPath}" fill="none" stroke="var(--c-median)" stroke-width="1.5" stroke-dasharray="4 3" opacity=".9"/>
    ${trendSvg}
    ${dots}
    <text x="${pad.l}" y="16" class="ax-title">${escH(indexName)} 均值时序（AOI 内，已云掩膜${normalized ? "，已相对辐射归一化" : ""}）</text>
  </svg>
  <div class="chart-legend">
    <span><i style="background:var(--c-mean)"></i>均值</span>
    <span><i style="background:var(--c-median)"></i>中位数</span>
    ${bandSvg ? `<span><i class="band"></i>p2–p98 分布带${allBand ? "" : "（部分期）"}</span>` : ""}
    ${trendSvg ? `<span><i class="dash" style="background:var(--c-trend)"></i>线性趋势</span>` : ""}
  </div>`;
}

/* ---------- 时序数据分析 ---------- */
function _erf(x) {
  const s = Math.sign(x); x = Math.abs(x);
  const t = 1 / (1 + 0.3275911 * x);
  const y = 1 - ((((1.061405429 * t - 1.453152027) * t + 1.421413741) * t
    - 0.284496736) * t + 0.254829592) * t * Math.exp(-x * x);
  return s * y;
}
const _normCdf = (z) => 0.5 * (1 + _erf(z / Math.SQRT2));

function mannKendall(v) {
  const n = v.length;
  let s = 0;
  for (let i = 0; i < n - 1; i++)
    for (let j = i + 1; j < n; j++) s += Math.sign(v[j] - v[i]);
  const cnt = {};
  v.forEach((x) => { cnt[x] = (cnt[x] || 0) + 1; });
  let tie = 0;
  Object.values(cnt).forEach((c) => { if (c > 1) tie += c * (c - 1) * (2 * c + 5); });
  const varS = (n * (n - 1) * (2 * n + 5) - tie) / 18;
  const z = s > 0 ? (s - 1) / Math.sqrt(varS) : s < 0 ? (s + 1) / Math.sqrt(varS) : 0;
  return { z, p: 2 * (1 - _normCdf(Math.abs(z))) };
}

function pettitt(v) {
  const n = v.length;
  let K = 0, idx = -1;
  for (let t = 0; t < n - 1; t++) {
    let U = 0;
    for (let i = 0; i <= t; i++)
      for (let j = t + 1; j < n; j++) U += Math.sign(v[i] - v[j]);
    if (Math.abs(U) > Math.abs(K)) { K = U; idx = t; }
  }
  const p = n < 3 ? 1 : Math.min(1, 2 * Math.exp((-6 * K * K) / (n * n * n + n * n)));
  return { idx, p, K };
}

function analyzeSeries(points) {
  const means = points.map((p) => p.stats.mean);
  const n = means.length;
  if (n < 2) return null;
  const years = points.map((p) => {
    const d = p.date || "";
    return (+d.slice(0, 4) || 2000) + ((+d.slice(5, 7) || 1) - 0.5) / 12;
  });
  const mx = years.reduce((a, b) => a + b, 0) / n;
  const my = means.reduce((a, b) => a + b, 0) / n;
  let sxy = 0, sxx = 0;
  for (let i = 0; i < n; i++) { sxy += (years[i] - mx) * (means[i] - my); sxx += (years[i] - mx) ** 2; }
  const slope = sxx > 0 ? sxy / sxx : 0;
  const fitted = years.map((yy) => my + slope * (yy - mx));
  const sd = Math.sqrt(means.reduce((a, b) => a + (b - my) ** 2, 0) / (n - 1));
  const cv = my !== 0 ? sd / Math.abs(my) : 0;
  let maxI = 0, minI = 0;
  means.forEach((v, i) => { if (v > means[maxI]) maxI = i; if (v < means[minI]) minI = i; });
  const cp = pettitt(means);
  const first = means[0], last = means[n - 1];

  /* —— 拟合质量：R² 与斜率标准误 —— */
  const ssTot = means.reduce((a, v) => a + (v - my) ** 2, 0);
  const ssRes = means.reduce((a, v, i) => a + (v - fitted[i]) ** 2, 0);
  const r2 = ssTot > 1e-12 ? Math.max(0, 1 - ssRes / ssTot) : 0;
  const seSlope = (n > 2 && sxx > 0) ? Math.sqrt(ssRes / (n - 2) / sxx) : null;

  /* —— 变化节奏：逐期环比 —— */
  const steps = [];
  for (let i = 1; i < n; i++) {
    const delta = means[i] - means[i - 1];
    steps.push({
      i, from: points[i - 1].date, to: points[i].date,
      fromV: means[i - 1], toV: means[i], delta,
      pct: Math.abs(means[i - 1]) > 1e-9 ? (delta / Math.abs(means[i - 1])) * 100 : null,
      dir: Math.abs(delta) < 1e-6 ? 0 : Math.sign(delta),
    });
  }
  const up = steps.filter((s) => s.dir > 0).length;
  const down = steps.filter((s) => s.dir < 0).length;
  let maxUp = null, maxDown = null;
  steps.forEach((s) => {
    if (!maxUp || s.delta > maxUp.delta) maxUp = s;
    if (!maxDown || s.delta < maxDown.delta) maxDown = s;
  });
  const avgStep = steps.length ? steps.reduce((a, s) => a + s.delta, 0) / steps.length : 0;
  const half = Math.floor(steps.length / 2);
  const firstAvg = half ? steps.slice(0, half).reduce((a, s) => a + s.delta, 0) / half : 0;
  const restN = steps.length - half;
  const secondAvg = restN ? steps.slice(half).reduce((a, s) => a + s.delta, 0) / restN : 0;
  const accel = steps.length >= 4 ? secondAvg - firstAvg : null;
  const totalPct = Math.abs(first) > 1e-9 ? ((last - first) / Math.abs(first)) * 100 : null;

  /* —— 内部差异：p2–p98 值域宽度与中位数偏移 —— */
  const bands = points.map((p) => {
    const s = p.stats || {};
    const lo = typeof s.p2 === "number" ? s.p2 : s.min;
    const hi = typeof s.p98 === "number" ? s.p98 : s.max;
    const med = typeof s.p50 === "number" ? s.p50 : s.mean;
    return { lo, hi, med, width: hi - lo };
  });
  const widths = bands.map((b) => b.width).filter((v) => isFinite(v));
  const avgWidth = widths.length ? widths.reduce((a, b) => a + b, 0) / widths.length : 0;
  let widest = { i: 0, width: -1 };
  bands.forEach((b, i) => { if (b.width > widest.width) widest = { i, width: b.width }; });
  const medShift = bands.reduce((a, b, i) => a + (b.med - means[i]), 0) / n;

  return { slope, fitted, mk: mannKendall(means), cv, my, sd, r2, seSlope,
    max: { i: maxI, v: means[maxI], date: points[maxI].date },
    min: { i: minI, v: means[minI], date: points[minI].date },
    cp, cpDate: cp.idx >= 0 ? points[cp.idx + 1]?.date || points[cp.idx].date : null,
    cpBefore: cp.idx >= 0 ? means.slice(0, cp.idx + 1).reduce((a, b) => a + b, 0) / (cp.idx + 1) : null,
    cpAfter: cp.idx >= 0 ? means.slice(cp.idx + 1).reduce((a, b) => a + b, 0) / (n - cp.idx - 1) : null,
    first, last, yearsSpan: (years[n - 1] - years[0]) || 1,
    steps, up, down, flat: steps.length - up - down, maxUp, maxDown,
    avgStep, accel, totalPct, bands, avgWidth, widest, medShift };
}

const SERIES_IDX_CN = {
  NDVI: "归一化植被指数", FVC: "植被覆盖度", SAVI: "土壤调节植被指数",
  EVI: "增强型植被指数", NDWI: "水体指数", BSI: "裸土指数",
  LST: "地表温度", TVDI: "温度植被干旱指数", RSEI: "遥感生态指数",
};

function seriesAdvice(an, indexName, points, normalized) {
  const out = [];
  const sig = an.mk.p < 0.05;
  const dir = Math.abs(an.slope) < 1e-4 ? 0 : Math.sign(an.slope);
  const veg = ["NDVI", "FVC", "SAVI", "EVI", "RSEI"].includes(indexName);
  const stepScale = Math.abs(an.avgStep) || Math.abs(an.my) * 0.02 || 1e-6;
  const stepDir = Math.sign(an.avgStep) || 0;
  const accelSame = an.accel != null && Math.sign(an.accel) === stepDir
    && Math.abs(an.accel) > stepScale * 0.3;
  const accelDown = accelSame && dir < 0;
  const accelUp = accelSame && dir > 0;
  const wide = Math.abs(an.my) > 1e-9 && an.avgWidth > Math.abs(an.my) * 1.2;

  if (sig && dir < 0) {
    if (veg) out.push("植被指标显著下降，建议结合两期差值图定位退化集中区，对退化面积最大的地块安排现场核查（放牧、采掘、工程扰动、病虫害等）。");
    else if (indexName === "NDWI") out.push("水体指数显著下降，提示水域收缩；建议核查上游来水、取水与蒸发渗漏情况。");
    else if (indexName === "BSI") out.push("裸土指数显著下降，裸露地表减少、地表覆被改善；建议保持现有管控强度并复核是否由植被恢复驱动。");
    else if (indexName === "LST") out.push("地表温度显著下降，热环境改善；建议对照同期 NDVI/BSI 判断是否由植被恢复或土壤水分增加驱动。");
    else if (indexName === "TVDI") out.push("温度植被干旱指数显著下降，干旱胁迫缓解；建议结合降水与土壤水分数据确认持续性。");
    else out.push("指标呈显著下降趋势，建议核查驱动因素并纳入持续监测。");
  } else if (sig && dir > 0) {
    if (veg) out.push("植被指标显著上升，生态状况改善；建议核实是否由降水年际波动贡献，并结合 RSEI 判断改善的稳定性。");
    else if (indexName === "BSI") out.push("裸土指数显著上升，裸露地表扩张；建议优先排查新增扰动源、排土场与施工道路范围。");
    else if (indexName === "LST") out.push("地表温度显著上升，建议关注裸土扩张与水分减少的叠加效应，必要时开展热环境专项分析。");
    else if (indexName === "NDWI") out.push("水体指数显著上升，水域扩张；建议核查是否与排水、积水或丰水期有关。");
    else if (indexName === "TVDI") out.push("干旱胁迫指数显著上升，建议提前部署抗旱与水分管理措施。");
    else out.push("指标呈显著上升趋势，建议持续跟踪其可持续性。");
  } else if (dir !== 0) {
    out.push("趋势未达 0.05 显著水平，观测期内的变化可能以季相与年际波动为主；建议补充同季相影像（如每年 7—8 月）剔除物候干扰后再判定趋势。");
  } else {
    out.push("序列基本平稳，暂无明显退化或改善迹象；若关注细微变化，建议缩短重访间隔或改用更高分辨率数据。");
  }
  if (accelDown) out.push("近半段下降速率高于前半段（退化在加速），建议以最近一期为重点核查时点并提高监测频次。");
  if (accelUp) out.push("近半段改善速率高于前半段，治理措施可能正在显效，建议维持并推广至相邻地块。");
  if (an.cp && an.cp.idx >= 0 && an.cp.p < 0.05) {
    out.push(`存在显著突变点（${escH(an.cpDate)}），建议以突变点前后分段统计，避免整体均值掩盖阶段性差异。`);
  }
  if (wide) {
    out.push(`区域内部分化明显（p2–p98 值域约为均值的 ${(an.avgWidth / Math.abs(an.my)).toFixed(1)} 倍），建议按分区管理，不宜直接以整体均值决策。`);
  }
  if (points.length < 5) out.push(`仅 ${points.length} 期观测，统计功效有限；建议补充至 6 期以上再用于管理决策。`);
  if (normalized) out.push("各期已做相对辐射归一化，跨期比较结果更接近真实地表变化。");
  return out;
}

function seriesConclusionHtml(an, indexName, points, normalized) {
  if (!an) return "";
  const isLST = indexName === "LST";
  const unit = isLST ? "℃" : "";
  const fv = (v) => (isLST ? v.toFixed(2) : v.toFixed(4));
  const sg = (v) => (v >= 0 ? "+" : "");
  const dir = Math.abs(an.slope) < 1e-4 ? 0 : Math.sign(an.slope);
  const sig = an.mk.p < 0.05;
  const secs = [];
  const sec = (title, items) => {
    if (!items.length) return;
    secs.push(`<div class="an-sec"><div class="an-sec-h">${title}</div>`
      + items.map((t) => `<div class="an-item">${t}</div>`).join("") + `</div>`);
  };

  /* 1. 趋势与幅度 */
  const t1 = [];
  if (dir === 0) {
    t1.push("线性趋势：<b>基本稳定</b>（观测期内斜率接近 0）");
  } else {
    t1.push(`线性趋势：<b>${sig ? "显著" : ""}${dir > 0 ? "上升" : "下降"}</b>，平均变化 `
      + `<b>${sg(an.slope)}${an.slope.toFixed(4)}${unit}/年</b>`
      + `（Mann-Kendall p=${an.mk.p.toFixed(3)}${sig ? "，达 0.05 显著水平" : "，未达 0.05 显著水平"}）`);
  }
  const chg = an.last - an.first;
  const chgTxt = isLST ? `${sg(chg)}${chg.toFixed(2)} ℃`
    : `${sg(chg)}${chg.toFixed(4)}${an.totalPct == null ? "" : `（累计 ${sg(an.totalPct)}${an.totalPct.toFixed(1)}%）`}`;
  t1.push(`净变化：${escH(points[0].date)} → ${escH(points[points.length - 1].date)}，均值 `
    + `${fv(an.first)} → ${fv(an.last)}，净变化 <b>${chgTxt}</b>`);
  t1.push(`拟合质量：R²=${an.r2.toFixed(2)}`
    + `${an.seSlope != null ? `，斜率标准误 ±${an.seSlope.toFixed(4)}${unit}/年` : ""}`
    + `${an.r2 >= 0.5 ? "，线性趋势解释力较强" : "，线性趋势解释力有限，序列更可能受阶段性事件影响"}`);
  sec("① 趋势与幅度", t1);

  /* 2. 变化节奏 */
  const t2 = [];
  const stepN = an.steps.length;
  if (stepN) {
    const dom = an.down > an.up ? "下降" : an.up > an.down ? "上升" : "升降相当";
    t2.push(`方向构成：${stepN} 个相邻期间隔中，上升 ${an.up} 期、下降 ${an.down} 期`
      + `${an.flat ? `、持平 ${an.flat} 期` : ""}，变化以 <b>${dom}</b> 为主`);
    t2.push(`平均节奏：每期平均变化 <b>${sg(an.avgStep)}${fv(an.avgStep)}</b>`
      + `${isLST ? "" : `（约 ${sg(an.avgStep / Math.abs(an.my || 1) * 100)}${(an.avgStep / Math.abs(an.my || 1) * 100).toFixed(1)}%）`}`);
    if (an.maxDown && an.maxDown.delta < 0) {
      t2.push(`最大单期跌幅：${escH(an.maxDown.from)} → ${escH(an.maxDown.to)}，`
        + `<b class="bad">${fv(an.maxDown.delta)}</b>${an.maxDown.pct != null && !isLST ? `（${an.maxDown.pct.toFixed(1)}%）` : ""}`);
    }
    if (an.maxUp && an.maxUp.delta > 0) {
      t2.push(`最大单期涨幅：${escH(an.maxUp.from)} → ${escH(an.maxUp.to)}，`
        + `<b class="good">+${fv(an.maxUp.delta)}</b>${an.maxUp.pct != null && !isLST ? `（+${an.maxUp.pct.toFixed(1)}%）` : ""}`);
    }
    if (an.accel != null) {
      const scale = Math.abs(an.avgStep) || 1e-6;
      const stepDir = Math.sign(an.avgStep) || 0;
      const sameDir = Math.sign(an.accel) === stepDir;
      const word = stepDir < 0 ? "下降" : "上升";
      if (Math.abs(an.accel) <= scale * 0.3) {
        t2.push("节奏变化：前后两段速率接近，变化节奏相对<b>匀速</b>");
      } else if (sameDir) {
        t2.push(`节奏变化：<b>${word}在加速</b>——后半段平均每期变化 ${sg(an.accel)}${fv(an.accel)}，幅度大于前半段`);
      } else {
        t2.push(`节奏变化：<b>${word}在趋缓</b>——后半段平均每期变化 ${sg(an.accel)}${fv(an.accel)}，幅度小于前半段`);
      }
    }
  }
  sec("② 变化节奏", t2);

  /* 3. 波动与稳定性 */
  const t3 = [];
  const cvTxt = an.cv < 0.05 ? "波动很小，序列平稳" : an.cv < 0.15 ? "存在中等程度波动" : "波动明显，需关注异常期";
  t3.push(`离散程度：变异系数 CV=<b>${(an.cv * 100).toFixed(1)}%</b>，标准差 ${fv(an.sd)}，${cvTxt}`);
  t3.push(`极值：最高 ${fv(an.max.v)}（${escH(an.max.date || "?")}），最低 ${fv(an.min.v)}（${escH(an.min.date || "?")}），`
    + `极差 ${fv(an.max.v - an.min.v)}`);
  sec("③ 波动与稳定性", t3);

  /* 4. 突变与异常 */
  const t4 = [];
  if (points.length >= 5 && an.cp.idx >= 0 && an.cp.p < 0.05 && an.cpBefore != null && an.cpAfter != null) {
    const jump = an.cpAfter - an.cpBefore;
    t4.push(`水平突变：Pettitt 检验提示 <b>${escH(an.cpDate)}</b> 前后发生显著突变`
      + `（p=${an.cp.p.toFixed(3)}，突变前均值 ${fv(an.cpBefore)} → 突变后 ${fv(an.cpAfter)}，差 ${sg(jump)}${fv(jump)}）`);
  } else if (points.length >= 5) {
    t4.push("水平突变：Pettitt 检验未发现显著突变，序列以渐变为主");
  } else {
    t4.push(`水平突变：期数不足（${points.length} 期），暂不判定突变`);
  }
  if (an.maxDown && an.maxDown.delta < 0 && stepN >= 4) {
    const scale = Math.abs(an.avgStep);
    if (scale > 1e-6 && Math.abs(an.maxDown.delta) > scale * 2.5) {
      t4.push(`单期异动：${escH(an.maxDown.from)} → ${escH(an.maxDown.to)} 的单期跌幅达平均节奏的 `
        + `<b>${(Math.abs(an.maxDown.delta) / scale).toFixed(1)} 倍</b>，需排查云污染、阴影或突发扰动`);
    }
  }
  sec("④ 突变与异常", t4);

  /* 5. 内部差异 */
  const t5 = [];
  if (isFinite(an.avgWidth) && an.avgWidth > 0) {
    const ratio = Math.abs(an.my) > 1e-9 ? an.avgWidth / Math.abs(an.my) : null;
    t5.push(`内部分化：各期 p2–p98 值域平均宽度 ${fv(an.avgWidth)}`
      + `${ratio != null ? `，约为均值的 ${ratio.toFixed(2)} 倍` : ""}`
      + `${ratio != null && ratio > 1.2 ? "，区域内高低值并存，空间分异明显" : "，区域内取值相对集中"}`);
    if (an.widest && an.widest.width > 0) {
      t5.push(`分化最剧烈的一期：<b>${escH(points[an.widest.i].date || "?")}</b>（p2–p98 宽度 ${fv(an.widest.width)}）`);
    }
    const shift = an.medShift;
    if (Math.abs(shift) > Math.abs(an.sd) * 0.25) {
      t5.push(`分布形态：中位数${shift > 0 ? "高于" : "低于"}均值 ${fv(Math.abs(shift))}，`
        + (shift > 0
          ? "说明存在低值拖尾——局部退化斑块拉低了均值"
          : "说明存在高值拖尾——局部优质地块抬高了均值"));
    }
  } else {
    t5.push("本次结果未包含 p2/p98 分位统计，无法评估内部分异；重新运行指数处理即可获得完整分位数据");
  }
  sec("⑤ 内部分异", t5);

  /* 6. 建议 */
  sec("⑥ 建议", seriesAdvice(an, indexName, points, normalized));

  /* 明细表 */
  const rows = an.steps.map((s) => {
    const amp = isLST
      ? `${sg(s.delta)}${s.delta.toFixed(2)} ℃`
      : (s.pct == null ? "—" : `${sg(s.pct)}${s.pct.toFixed(1)}%`);
    return `<tr><td>${escH(s.to || "?")}</td><td>${fv(s.toV)}</td>`
      + `<td>${sg(s.delta)}${fv(s.delta)}</td><td>${amp}</td></tr>`;
  }).join("");
  const table = an.steps.length
    ? `<details class="an-detail"><summary>逐期变化明细（${an.steps.length} 个间隔）</summary>
        <table class="an-table"><thead><tr><th>日期</th><th>均值</th>
        <th>环比变化</th><th>${isLST ? "幅度" : "环比幅度"}</th></tr></thead>
        <tbody>${rows}</tbody></table></details>`
    : "";

  return `<div class="an-title">📊 时序分析结论${SERIES_IDX_CN[indexName] ? ` · ${escH(indexName)} ${SERIES_IDX_CN[indexName]}` : ""}</div>`
    + secs.join("") + table;
}

/* 差值阈值：后端 change.threshold 优先；缺失时按指数回退，保证图例与结论一致 */
function diffThreshold(d) {
  const t = Number(d && d.change && d.change.threshold);
  if (Number.isFinite(t)) return t;
  return ({ LST: 1, FVC: 0.05, TVDI: 0.05 })[String((d && d.index) || "").toUpperCase()] ?? 0.02;
}
function diffLegendHtml(d) {
  const th = diffThreshold(d);
  const unit = d.index === "LST" ? "℃" : "";
  const lg = d.legend || {};
  const rawLo = Number(lg.vmin), rawHi = Number(lg.vmax);
  const lo = Number.isFinite(rawLo) ? rawLo : -th * 2;
  const hi = Number.isFinite(rawHi) ? rawHi : th * 2;
  const pos = (v) => Math.max(0, Math.min(100, ((v - lo) / (hi - lo || 1)) * 100));
  const pNeg = pos(-th), pZero = pos(0), pPos = pos(th);
  const num = (v) => {
    const n = Number(v);
    return Number.isFinite(n) ? (Math.abs(n) >= 100 ? n.toFixed(0) : String(Number(n.toFixed(4)))) : "-";
  };
  const ramp = `linear-gradient(90deg,#b2182b 0%,#f4a582 ${pNeg}%,#ffffff ${pZero}%,`
    + `#92c5de ${pPos}%,#2166ac 100%)`;
  return `<div class="legend-scale" title="色带刻度按后端阈值与预览色带范围生成">
    <div class="legend-ramp" style="background:${ramp}">
      <i class="legend-tick" style="left:${pNeg}%"></i>
      <i class="legend-tick" style="left:${pPos}%"></i>
    </div>
    <div class="legend-ticks"><span>−${num(th)}${unit}</span><span>0</span><span>+${num(th)}${unit}</span></div>
  </div>`;
}

function diffConclusionHtml(d) {
  const c = d.change;
  if (!c) return "";
  const th = diffThreshold(d);
  const lines = [];
  const unit = d.index === "LST" ? "℃" : "";
  lines.push(`按阈值 ±${escH(th)}${unit} 判定：区域内 <b class="good">${escH(c.improved_pct)}%</b> 像元变好（约 ${escH(c.improved_km2)} km²），`
    + `<b class="bad">${escH(c.degraded_pct)}%</b> 变差（约 ${escH(c.degraded_km2)} km²），其余 <b>${escH(c.stable_pct)}%</b> 基本稳定`);
  if (c.improved_pct > c.degraded_pct * 1.5 && c.improved_pct > 5) {
    lines.push(`总体结论：该时段内以<b>改善/恢复</b>为主，变好区域明显多于变差区域`);
  } else if (c.degraded_pct > c.improved_pct * 1.5 && c.degraded_pct > 5) {
    lines.push(`总体结论：该时段内以<b>退化/损失</b>为主，变差区域明显占优，建议核查原因（物候差异、云影残留或真实退化）`);
  } else if (c.improved_pct + c.degraded_pct < 5) {
    lines.push(`总体结论：两期整体变化不大，差异以噪声级波动为主`);
  } else {
    lines.push(`总体结论：变好与变差并存，空间分异明显，建议结合差值图定位变化集中区`);
  }
  const s = d.stats || {};
  if (s.mean != null) {
    const m = s.mean;
    lines.push(`区域平均差值 ${m >= 0 ? "+" : ""}${escH(m)}（${m > th ? "整体偏高" : m < -th ? "整体偏低" : "整体接近零"}）`);
  }
  if (d.normalization && d.normalization.applied) {
    lines.push(`已做相对辐射归一化，上述差异更接近真实地表变化而非大气/传感器偏移`);
  }
  return `<div class="an-title">📊 分析结论</div>` + lines.map((t) => `<div class="an-item">${t}</div>`).join("");
}

$("#btn-diff").addEventListener("click", async () => {
  const st = $("#diff-status");
  st.classList.remove("err");
  const a = $("#diff-a").value, b = $("#diff-b").value;
  if (!a || !b) { st.textContent = "请选择前后两期场景"; st.classList.add("err"); return; }
  if (a === b) { st.textContent = "两期不能是同一景"; st.classList.add("err"); return; }
  const norm = $("#diff-norm").value || "none";
  if (st.dataset.busy) return;              // 防重复点击
  st.dataset.busy = "1";
  const bbox = seriesBbox(st);              // 无有效 AOI 时自动取消勾选并按整景
  st.textContent = (norm === "none" ? "正在计算差值…" : "正在拟合归一化系数并计算差值…")
    + (!bbox ? "（按整景）" : "");
  const clip = seriesClipPayload();
  let active = null;
  try {
    active = requestWithProgress("/api/diff", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ scene_a: a, scene_b: b, index: $("#series-index").value, bbox, norm, clip }),
    }, { statusEl: st, label: norm === "none" ? "正在计算差值" : "正在拟合归一化系数并计算差值" });
    attachCancel(st, active);
    const d = await active;
    st.textContent = "差值计算完成";
    const s = d.stats || {};
    const n = d.normalization || {};
    const applied = !!n.applied;
    const diffPreview = safeUrl(d.preview);
    const bands = Object.entries(n.bands || {});
    let normHtml = "";
    if (norm === "none") {
      normHtml = `<div class="r-warn">未做归一化：两期大气/传感器差异会残留为整体偏移</div>`;
    } else if (applied) {
      normHtml = `<div class="norm-box">
          <div class="norm-title">✓ ${n.mode === "pif" ? "伪不变特征" : "直方图匹配"}归一化
            <span class="hint">参考期 ${escH(d.scene_a_date || "前期")}</span></div>
          <div class="norm-bands">${bands.map(([k, v]) => `<span class="norm-chip"
            title="增益 ${escH(v.gain)} · 偏移 ${escH(v.bias)} · R² ${escH(v.r2)} · PIF ${escH(v.pif_pct)}% · 中位偏差 ${escH(v.abs_diff_before)} → ${escH(v.abs_diff_after)}">
            ${escH(k)} ×${Number(v.gain).toFixed(3)} ${v.bias >= 0 ? "+" : ""}${Number(v.bias).toFixed(4)}</span>`).join("")}
          </div>
          ${n.strong ? `<div class="r-warn">增益/偏移偏大，两期辐射条件差异明显，建议核对结果</div>` : ""}
        </div>`;
    } else {
      normHtml = `<div class="r-warn">${escH(n.note || "未能归一化，已按原值相减")}</div>`;
    }
    $("#diff-result").innerHTML = `
      <div class="diff-card">
        ${diffPreview ? `<img src="${escH(diffPreview + (diffPreview.includes("?") ? "&" : "?") + "t=" + Date.now())}" alt="差值图">` : ""}
        <div class="diff-meta">
          <div class="r-title">${escH(d.index)}（${escH(d.scene_a_date || "?")} → ${escH(d.scene_b_date || "?")}）
            ${applied ? `<span class="r-tag clip">归一化</span>` : ""}
            ${d.clip ? `<span class="r-tag clip" title="按边界多边形裁剪，边界外为 NoData">边界裁剪</span>` : ""}</div>
          <div class="r-stats">min ${escH(s.min)} · mean ${escH(s.mean)} · max ${escH(s.max)} · 有效像元 ${escH(s.valid_pct)}%</div>
          ${diffLegendHtml(d)}
          ${diffConclusionHtml(d)}
          ${normHtml}
          <a class="btn small primary" href="${escH(`/api/download-result/DIFF/${encodeURIComponent(d.index || "DIFF")}`)}" download>下载差值 GeoTIFF</a>
        </div>
      </div>`;
  } catch (err) {
    st.textContent = operationError(err, active || {}, "差值计算失败");
    st.classList.add("err");
  } finally {
    delete st.dataset.busy;
  }
});

/* ---------- 自动任务 ---------- */
const INTERVAL_TEXT = { 24: "每天", 72: "每3天", 168: "每周" };
const SCH_KIND_TEXT = { optical: "光学检索", lutan: "陆探一号", insar: "InSAR 形变" };

function schApplyKind() {
  const kind = $("#sch-kind").value;
  $("#sch-optical").style.display = kind === "optical" ? "contents" : "none";
  $("#sch-optical-opts").style.display = kind === "optical" ? "" : "none";
  $("#sch-idx-row").style.display = kind === "optical" ? "" : "none";
  $("#sch-watch-block").style.display = kind === "lutan" || kind === "insar" ? "" : "none";
  $("#sch-master-block").style.display = kind === "insar" ? "" : "none";
  if (kind === "insar") fillSchMaster();
}

async function fillSchMaster() {
  const sel = $("#sch-master");
  try {
    const r = await apiFetch("/api/insar/scenes");
    if (!r.ok) return;
    const d = await readJson(r);
    const scenes = d.scenes || [];
    const cur = sel.value;
    sel.innerHTML = `<option value="">自动（最早一景）</option>` +
      scenes.map((s) =>
        `<option value="${escH(s.scene_id)}">${escH(s.name)}（${escH(s.date || "?")}）</option>`
      ).join("");
    if ([...sel.options].some((o) => o.value === cur)) sel.value = cur;
  } catch { /* 场景列表不可用时保留默认项 */ }
}

$("#sch-kind").addEventListener("change", schApplyKind);

function schMeta(it) {
  const iv = INTERVAL_TEXT[it.interval_hours] || escH(it.interval_hours) + "小时";
  const kind = it.kind || "optical";
  if (kind === "lutan") {
    return `陆探一号目录监控 · ${it.watch_dir ? escH(it.watch_dir) : "未配置目录"} · ${iv}`;
  }
  if (kind === "insar") {
    const m = it.master_id ? "主影像 " + escH(String(it.master_id).slice(0, 24)) + "…" : "主影像自动";
    return `InSAR 形变 · ${m} · ${it.watch_dir ? "监控 " + escH(it.watch_dir) + " · " : ""}${iv}`;
  }
  return `${it.source === "sentinel" ? "哨兵-2" : "Landsat"} ·
          回看 ${escH(it.days)} 天 · 云量≤${escH(it.max_cloud)}% · ${iv} ·
          ${it.auto_download ? "自动下载" : "仅检索"}${it.auto_indices?.length ? " · 自动计算 " + escH(it.auto_indices.join("+")) : ""}`;
}

async function loadSchedules() {
  const r = await apiFetch("/api/schedules");
  const items = await readJson(r);
  const box = $("#sch-list");
  if (!items.length) {
    box.innerHTML = `<span class="hint">暂无定时任务</span>`;
    return;
  }
  box.innerHTML = "";
  items.forEach((it) => {
    const el = document.createElement("div");
    el.className = "sch-card" + (it.enabled ? "" : " off");
    el.innerHTML = `<div class="sch-main">
        <b>${escH(it.name)}</b>
        <span class="sch-meta">${schMeta(it)}</span>
        <span class="sch-run">上次：${escH(it.last_run || "未运行")}　${escH(it.last_result || "")}</span>
      </div>
      <div class="sch-acts">
        <button class="btn small ghost" data-tog="${escH(it.id)}">${it.enabled ? "停用" : "启用"}</button>
        <button class="btn small ghost" data-del="${escH(it.id)}">删除</button>
      </div>`;
    box.appendChild(el);
  });
  box.querySelectorAll("[data-tog]").forEach((b) =>
    b.addEventListener("click", async () => {
      const it = items.find((x) => x.id === b.dataset.tog);
      await apiFetch(`/api/schedules/${it.id}`, {
        method: "PATCH", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: !it.enabled }),
      });
      loadSchedules();
    })
  );
  box.querySelectorAll("[data-del]").forEach((b) =>
    b.addEventListener("click", async () => {
      if (!confirm("确定删除该定时任务？")) return;
      await apiFetch(`/api/schedules/${b.dataset.del}`, { method: "DELETE" });
      loadSchedules();
    })
  );
}

$("#btn-add-sch").addEventListener("click", async () => {
  const st = $("#sch-status");
  st.classList.remove("err");
  const kind = $("#sch-kind").value;
  const body = {
    name: $("#sch-name").value || "定时任务",
    kind,
    interval_hours: +$("#sch-interval").value,
    enabled: true,
  };
  if (kind === "optical") {
    let bbox;
    try { bbox = getBbox(); }
    catch (e) {
      st.textContent = "请先在「检索下载」页设置 AOI 空间范围（地图框选或输入坐标）";
      st.classList.add("err");
      return;
    }
    Object.assign(body, {
      source: $("#sch-source").value,
      bbox,
      days: +$("#sch-days").value,
      max_cloud: +$("#sch-cloud").value,
      min_coverage: (() => {
        const v = parseFloat($("#sch-coverage")?.value);
        return Number.isFinite(v) ? Math.min(100, Math.max(0, v)) : 100;
      })(),
      limit: +$("#sch-limit").value,
      auto_download: $("#sch-dl").checked,
      auto_indices: [...$$(".sch-idx:checked")].map((c) => c.value),
    });
  } else {
    body.watch_dir = $("#sch-watch").value.trim() || null;
    if (!body.watch_dir && kind === "lutan") {
      st.textContent = "请填写陆探一号监控目录";
      st.classList.add("err");
      return;
    }
    if (kind === "insar") body.master_id = $("#sch-master").value || null;
  }
  try {
    const r = await apiFetch("/api/schedules", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const d = await readJson(r);
    if (!r.ok) throw new Error(d.detail || r.statusText);
    st.textContent = "任务已添加，1 分钟后首次执行";
    loadSchedules();
  } catch (err) {
    st.textContent = "添加失败: " + err.message;
    st.classList.add("err");
  }
});

/* ---------- 历史记录（下载 / 指数处理） ---------- */
const KIND_CN = { download: "下载", process: "指数处理" };
const STATUS_CN = { running: "进行中", done: "已完成", failed: "失败",
                    cancelled: "已取消", interrupted: "已中断" };
const STATUS_CLS = { running: "run", done: "ok", failed: "bad",
                     cancelled: "bad", interrupted: "warn" };
let histItems = [];
let histTimer = null;

function fmtBytes(n) {
  n = Number(n) || 0;
  if (n < 1024) return n + " B";
  const u = ["KB", "MB", "GB", "TB"];
  let i = -1;
  do { n /= 1024; i++; } while (n >= 1024 && i < u.length - 1);
  return n.toFixed(n >= 100 ? 0 : 1) + " " + u[i];
}

function fmtDur(s) {
  if (s == null) return "";
  if (s < 60) return s.toFixed(1) + "s";
  const m = Math.floor(s / 60);
  return m + "m" + Math.round(s - m * 60) + "s";
}

function histKind() {
  const el = document.querySelector('input[name="hist-kind"]:checked');
  return el ? el.value : "all";
}

async function initHistory() {
  bindHist();
  await loadHistory();
}

let histBound = false;
function bindHist() {
  if (histBound) return;
  histBound = true;
  $$('input[name="hist-kind"]').forEach((el) =>
    el.addEventListener("change", () => loadHistory()));
  let tid = null;
  $("#hist-q").addEventListener("input", () => {
    clearTimeout(tid);
    tid = setTimeout(loadHistory, 280);
  });
  $("#hist-only-fail").addEventListener("change", renderHistory);
  $("#btn-hist-refresh").addEventListener("click", () => loadHistory());
  $("#btn-hist-rerun").addEventListener("click", () => histBatchRerun());
  $("#btn-hist-del").addEventListener("click", () => histBatchDelete());
  $("#btn-hist-clear").addEventListener("click", histClear);
  $("#btn-hist-all").addEventListener("change", (e) => {
    $$(".hist-check").forEach((c) => { c.checked = e.target.checked; });
    histSelCount();
  });
  $("#hist-list").addEventListener("click", onHistClick);
}

async function loadHistory() {
  const kind = histKind();
  const q = $("#hist-q").value.trim();
  const url = "/api/history?limit=120"
    + (kind && kind !== "all" ? `&kind=${encodeURIComponent(kind)}` : "")
    + (q ? `&q=${encodeURIComponent(q)}` : "");
  try {
    const r = await apiFetch(url);
    const d = await readJson(r);
    if (!r.ok) throw new Error(d.detail || r.statusText);
    histItems = d.items || [];
    renderHistory(d.stats);
  } catch (e) {
    $("#hist-list").innerHTML = `<div class="hint err">加载历史失败：${escH(e.message)}</div>`;
  }
}

function histMeta(e) {
  const res = e.result || {};
  const bits = [];
  if (e.kind === "process") {
    if (res.count != null) bits.push(`<b>${res.count}</b> 个结果`);
    if (res.failed) bits.push(`<i class="bad">${res.failed} 个失败</i>`);
    if (res.indices?.length) bits.push(res.indices.join("/"));
  } else if (res.size) {
    bits.push(fmtBytes(res.size));
  }
  if (res.size && e.kind === "process") bits.push(fmtBytes(res.size));
  if (res.bands) bits.push(`${res.bands} 个波段`);
  if (e.scene_ids?.length && e.kind === "process") bits.push(`${e.scene_ids.length} 景`);
  return bits.join(" · ");
}

function histCard(e) {
  const st = e.status || "done";
  const cls = STATUS_CLS[st] || "ok";
  const res = e.result || {};
  const auto = e.auto ? `<span class="hist-tag auto">定时 · ${escH(e.auto)}</span>` : "";
  const rerun = e.rerun_of ? `<span class="hist-tag">重跑</span>` : "";
  const meta = histMeta(e);
  const prog = st === "running" || st === "cancelled"
    ? `<div class="hist-progress"><i style="width:${Math.round((e.progress || 0) * 100)}%"></i>
         <span>${Math.round((e.progress || 0) * 100)}% · ${escH(e.message || "")}</span></div>`
    : "";
  const err = e.error && st !== "running"
    ? `<div class="hist-err">${escH(e.error)}</div>` : "";
  const acts = [];
  if (st === "running") acts.push(`<button class="btn small ghost" data-act="cancel">取消</button>`);
  acts.push(`<button class="btn small ${st === "failed" || st === "interrupted" ? "primary" : "ghost"}"
      data-act="rerun">${e.kind === "download" ? "↻ 重新下载" : "↻ 重新处理"}</button>`);
  if (e.kind === "download" && res.scene_id && st === "done")
    acts.push(`<button class="btn small ghost" data-act="process">→ 指数处理</button>`);
  acts.push(`<button class="btn small ghost" data-act="detail">详情</button>`);
  acts.push(`<button class="btn small ghost" data-act="del">删除</button>`);

  const arts = (e.artifacts || []).map((a, i) => a.kind === "dir"
    ? `<button class="hist-art" data-reveal="${escH(a.path)}"
         data-rkind="${e.kind === "download" ? "download" : "results"}">📂 ${escH(a.label)}</button>`
    : `<a class="hist-art" href="/api/history/${encodeURIComponent(e.id)}/file?i=${i}" download>⬇ ${escH(a.label)}${a.size ? ` · ${fmtBytes(a.size)}` : ""}</a>`
  ).join("");

  const errs = (res.errors || []).map((x) =>
    `<div class="hist-err-line">${escH(x.index || "")} ${escH(sceneLabelById(x.scene_id).slice(0, 40))}：${escH(x.error || "")}</div>`).join("");
  const detail = `<div class="hist-detail" hidden>
      <div class="hist-detail-col"><div class="hist-detail-h">产物 ${e.artifacts?.length ? `(${e.artifacts.length})` : ""}</div>
        <div class="hist-arts">${arts || '<span class="hint">暂无产物</span>'}</div>
        ${errs ? `<div class="hist-detail-h">失败明细</div>${errs}` : ""}
      </div>
    </div>`;

  return `<div class="hist-card st-${escH(cls)}" data-id="${escH(e.id)}">
    <label class="hist-pick"><input type="checkbox" class="hist-check" value="${escH(e.id)}"></label>
    <div class="hist-main">
      <div class="hist-head">
        <span class="hist-kind k-${escH(e.kind)}">${escH(KIND_CN[e.kind] || e.kind)}</span>
        <b class="hist-title" title="${escH(e.title)}">${escH(e.title)}</b>
        <span class="hist-status s-${escH(cls)}">${escH(STATUS_CN[st] || st)}</span>
        ${auto}${rerun}
        <span class="hist-when">${escH((e.created_at || "").slice(5, 16))}${e.duration_s != null ? " · " + fmtDur(e.duration_s) : ""}</span>
      </div>
      <div class="hist-sub">${escH(e.subtitle || "")}</div>
      ${meta ? `<div class="hist-meta">${meta}</div>` : ""}
      ${prog}${err}
      <div class="hist-acts">${acts.join("")}</div>
      ${detail}
    </div>
  </div>`;
}

function renderHistory(stats) {
  const box = $("#hist-list");
  const scrollTop = box.scrollTop;   // 全量重绘会丢失滚动位置，先保存
  const onlyFail = $("#hist-only-fail").checked;
  let items = histItems;
  if (onlyFail) items = items.filter((e) => ["failed", "interrupted", "cancelled"].includes(e.status));
  if (stats) {
    $("#hist-stats").textContent = `共 ${stats.total} 条 · 下载 ${stats.download} · 处理 ${stats.process}`
      + (stats.failed ? ` · 失败 ${stats.failed}` : "")
      + (stats.bytes ? ` · 累计 ${fmtBytes(stats.bytes)}` : "");
  }
  if (!items.length) {
    box.innerHTML = `<div class="hint">${histItems.length ? "没有符合筛选条件的记录" : "还没有历史记录。完成一次下载或指数处理后会出现在这里。"}</div>`;
    histSelCount();
    return;
  }
  /* 按 id 差量更新：保留复选框勾选、详情展开态与滚动位置 */
  const old = new Map();
  [...box.children].forEach((el) => { if (el.dataset && el.dataset.id) old.set(el.dataset.id, el); });
  const seen = new Set();
  const frag = document.createDocumentFragment();
  const build = (id, html) => {
    const wrap = document.createElement("div");
    wrap.innerHTML = html;
    return wrap.firstElementChild;
  };
  items.forEach((e) => {
    const id = String(e.id);
    let el = old.get(id);
    let fresh = build(id, histCard(e));
    if (el) {
      const checked = !!el.querySelector(".hist-check")?.checked;
      const detail = el.querySelector(".hist-detail");
      const expanded = detail && !detail.hidden;
      const fchk = fresh.querySelector(".hist-check");
      if (fchk && checked) fchk.checked = true;
      const fdetail = fresh.querySelector(".hist-detail");
      if (fdetail && expanded) fdetail.hidden = false;
      el.replaceWith(fresh);
    }
    seen.add(id);
    frag.appendChild(fresh);
  });
  old.forEach((el, id) => { if (!seen.has(id)) el.remove(); });
  box.appendChild(frag);
  box.scrollTop = scrollTop;
  histSelCount();
  clearTimeout(histTimer);
  if (histItems.some((e) => e.status === "running")) {
    histTimer = setTimeout(() => {
      if ($("#tab-history").classList.contains("active")) loadHistory();
    }, 3000);
  }
}

function histSelCount() {
  const n = $$(".hist-check:checked").length;
  $("#btn-hist-rerun").disabled = !n;
  $("#btn-hist-del").disabled = !n;
  $("#btn-hist-rerun").textContent = n ? `重跑所选 (${n})` : "重跑所选";
}

async function onHistClick(ev) {
  const card = ev.target.closest(".hist-card");
  if (!card) return;
  const id = card.dataset.id;
  const e = histItems.find((x) => x.id === id);
  if (!e) return;
  const rev = ev.target.closest("[data-reveal]");
  if (rev) {
    ev.preventDefault();
    try {
      const r = await apiFetch("/api/reveal", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: rev.dataset.reveal, kind: rev.dataset.rkind || "results" }),
      });
      const d = await readJson(r);
      if (!r.ok) throw new Error(d.detail || r.statusText);
    } catch (err) {
      alert("打开目录失败：" + err.message);
    }
    return;
  }
  const act = ev.target.closest("[data-act]")?.dataset.act;
  if (!act) return;
  if (act === "detail") {
    const box = card.querySelector(".hist-detail");
    box.hidden = !box.hidden;
    return;
  }
  if (act === "del") {
    if (!confirm("删除这条历史记录？（不会删除已下载影像与已生成结果）")) return;
    await apiFetch("/api/history/" + id, { method: "DELETE" });
    return loadHistory();
  }
  if (act === "cancel") {
    if (!e.task_id) return;
    await apiFetch("/api/tasks/" + e.task_id + "/cancel", { method: "POST" });
    return setTimeout(loadHistory, 800);
  }
  if (act === "process") {
    return gotoProcessWithScene(e.result?.scene_id);
  }
  if (act === "rerun") {
    await histRerun([id]);
  }
}

async function histRerun(ids) {
  try {
    const r = await apiFetch("/api/history/rerun", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ids }),
    });
    const d = await readJson(r);
    if (!r.ok) throw new Error(d.detail || r.statusText);
    const bad = (d.items || []).filter((x) => !x.ok);
    if (bad.length) {
      alert("部分记录无法重跑：\n" + bad.map((x) => "· " + x.error).join("\n"));
    }
    const notes = (d.items || []).filter((x) => x.ok && x.note).map((x) => x.note);
    if (notes.length) alert(notes.join("\n"));
    await loadHistory();
  } catch (e) {
    alert("重跑失败：" + e.message);
  }
}

async function histBatchRerun() {
  const ids = [...$$(".hist-check:checked")].map((c) => c.value);
  if (!ids.length) return;
  if (ids.length > 3 && !confirm(`重跑 ${ids.length} 条记录？将同时启动多个后台任务。`)) return;
  await histRerun(ids);
}

async function histBatchDelete() {
  const ids = [...$$(".hist-check:checked")].map((c) => c.value);
  if (!ids.length) return;
  if (!confirm(`删除选中的 ${ids.length} 条历史记录？（不影响影像与结果文件）`)) return;
  for (const id of ids) await apiFetch("/api/history/" + id, { method: "DELETE" });
  await loadHistory();
}

async function histClear() {
  const kind = histKind();
  const label = kind === "all" ? "全部" : KIND_CN[kind];
  if (!confirm(`清空${label}历史记录？（不影响影像与结果文件）`)) return;
  await apiFetch("/api/history/clear", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ kind: kind === "all" ? null : kind }),
  });
  await loadHistory();
}

async function gotoProcessWithScene(sid) {
  if (!sid) return;
  $$(".tab").forEach((x) => x.classList.remove("active"));
  $$(".panel").forEach((x) => x.classList.remove("active"));
  const tab = document.querySelector('.tab[data-tab="process"]');
  tab.classList.add("active");
  $("#tab-process").classList.add("active");
  selScenes.clear();
  selScenes.add(sid);
  await loadScenes();
  loadResults("UPLOADED");
}

/* ---------- 初始化 ---------- */
/* 日期一律按本地时区取（不能用 toISOString：UTC 下北京时间 0–8 点会算成前一天） */
function ymdLocal(d) {
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}
const dsEl = $("#date-start"), deEl = $("#date-end");
dsEl.value = ymdLocal(new Date(Date.now() - 90 * 86400e3));
deEl.value = ymdLocal(new Date());
/* 注意：不要给日期框设置 min/max 或在 change 里动态联动 ——
   Chromium 在键盘输入过程中一旦发现当前段超出 min/max（或脚本改写属性），
   会直接打断/重置正在输入的日段，表现为“输到 30 号就被清掉”。
   先后顺序改为：输完提示 + 检索时强校验，绝不改用户输入的值。 */
function dateOrderHint() {
  const el = $("#date-hint");
  if (!el) return;
  const s = dsEl.value, e = deEl.value;
  el.textContent = (s && e && s > e)
    ? `⚠ 开始日期（${s}）晚于结束日期（${e}），请调整后再检索`
    : "";
  el.classList.toggle("err", !!(s && e && s > e));
}
dsEl.addEventListener("change", dateOrderHint);
deEl.addEventListener("change", dateOrderHint);
loadStorage();
loadIndexMeta();
loadScenes();
loadSettings();
loadSummary();

/* ================= InSAR 形变（陆探一号 LT-1） ================= */
let insarScenes = [];
let insarPairs = [];
let insarInit = false;

async function initInsar() {
  if (insarInit) { loadInsarScenes(); return; }
  insarInit = true;
  $("#btn-insar-import").addEventListener("click", insarImportPath);
  $("#insar-file").addEventListener("change", insarUploadZip);
  $("#btn-insar-run").addEventListener("click", insarRun);
  $("#btn-sbas-run").addEventListener("click", sbasRun);
  $$('input[name="insar-route"]').forEach((el) =>
    el.addEventListener("change", switchInsarRoute));
  await loadInsarScenes();
}

function switchInsarRoute() {
  const route = ($('input[name="insar-route"]:checked') || {}).value || "dinsar";
  const isSbas = route === "sbas";
  const d = $("#dinsar-panel"), s = $("#sbas-panel");
  if (d) d.style.display = isSbas ? "none" : "";
  if (s) s.style.display = isSbas ? "" : "none";
  const rIn = $("#insar-report"), sIn = $("#sbas-report");
  if (rIn) rIn.style.display = isSbas ? "none" : "";
  if (sIn) sIn.style.display = isSbas ? "" : "none";
}

function insarStatus(msg, isErr) {
  const el = $("#insar-status");
  el.textContent = msg || "";
  el.classList.toggle("err", !!isErr);
}

async function loadInsarScenes() {
  let d;
  try {
    const r = await apiFetch("/api/insar/scenes");
    d = await readJson(r);
  } catch (e) { return; }
  insarScenes = d.scenes || [];
  insarPairs = d.pairs || [];
  renderInsarScenes();
  renderInsarPairs();
  renderSbasScenes();
}

function renderInsarScenes() {
  const box = $("#insar-scenes");
  const selM = $("#insar-master"), selS = $("#insar-slave");
  if (!insarScenes.length) {
    box.innerHTML = `<span class="hint">还没有 SAR 场景：请先在上面导入 LT-1 产品 ZIP
      或通过本地路径导入已下载的产品。</span>`;
    selM.innerHTML = selS.innerHTML = "";
    return;
  }
  const sorted = insarScenes.slice().sort((a, b) => (a.date || "").localeCompare(b.date || ""));
  box.innerHTML = sorted.map((s) => `
    <label class="scene-pick" title="${escH(s.scene_id)}">
      <span>${escH(s.date || "?")} · ${escH(s.satellite || "")} · ${escH(s.beam || "?")} · ${escH((s.pol || []).join("/"))}
        · ${s.mode === "BIST" ? "双星" : "单星"}</span>
    </label>`).join("");
  const opts = sorted.map((s) =>
    `<option value="${escH(s.scene_id)}">${escH(s.date || "?")} · ${escH(s.satellite || "")} · ${escH((s.pol || []).join("/"))}
      · ${escH(s.beam || "")}</option>`).join("");
  const prevM = selM.value, prevS = selS.value;
  selM.innerHTML = opts;
  selS.innerHTML = opts;
  if (sorted.length > 1) {
    selM.value = prevM && sorted.some((s) => s.scene_id === prevM) ? prevM : sorted[0].scene_id;
    selS.value = prevS && sorted.some((s) => s.scene_id === prevS) ? prevS : sorted[sorted.length - 1].scene_id;
  } else if (sorted.length === 1) {
    selM.value = selS.value = sorted[0].scene_id;
  }
}

let sbasChecked = new Set();

function renderSbasScenes() {
  const box = $("#sbas-scenes");
  if (!box) return;
  if (!insarScenes.length) {
    box.innerHTML = `<span class="hint">还没有 SAR 场景：请先导入 LT-1 产品 ZIP。</span>`;
    return;
  }
  const sorted = insarScenes.slice().sort((a, b) => (a.date || "").localeCompare(b.date || ""));
  box.innerHTML = sorted.map((s) => `
    <label class="scene-pick">
      <input type="checkbox" class="sbas-pick" value="${escH(s.scene_id)}"${sbasChecked.has(s.scene_id) ? " checked" : ""}>
      <span title="${escH(s.scene_id)}">${escH(s.date || "?")} · ${escH(s.satellite || "")} · ${escH(s.beam || "?")} · ${escH((s.pol || []).join("/"))}${s.mode === "BIST" ? " · 双星" : ""}</span>
    </label>`).join("");
  $$("#sbas-scenes .sbas-pick").forEach((el) =>
    el.addEventListener("change", () => {
      if (el.checked) sbasChecked.add(el.value); else sbasChecked.delete(el.value);
    }));
}

function renderInsarPairs() {
  const box = $("#insar-pairs");
  if (!insarPairs.length) {
    box.innerHTML = "";
    return;
  }
  const selM = $("#insar-master").value, selS = $("#insar-slave").value;
  const rows = insarPairs.slice(0, 6).map((p) => {
    const cur = p.master.scene_id === selM && p.slave.scene_id === selS;
    return `<label class="scene-pick pair-pick" data-m="${escH(p.master.scene_id)}" data-s="${escH(p.slave.scene_id)}"
      style="cursor:pointer${cur ? ";font-weight:700" : ""}">
      <span>推荐对：${escH(p.master.date)} × ${escH(p.slave.date)} · 基线 ${escH(p.days)} 天
        ${p.bistatic ? "· 双星伴飞 ✓" : ""} · ${escH(p.master.beam || "")}</span></label>`;
  }).join("");
  box.innerHTML = `<div class="hint tight">推荐干涉对（点击直接选用）：</div>${rows}`;
  $$("#insar-pairs .pair-pick").forEach((lb) => {
    lb.addEventListener("click", () => {
      $("#insar-master").value = lb.dataset.m;
      $("#insar-slave").value = lb.dataset.s;
      renderInsarPairs();
    });
  });
}

async function insarImportPath() {
  const path = $("#insar-path").value.trim();
  if (!path) return insarStatus("请填写本地 ZIP 或解压目录路径", true);
  insarStatus("导入中…");
  try {
    const r = await apiFetch("/api/insar/import", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path }),
    });
    const d = await readJson(r);
    if (!r.ok) throw new Error(d.detail || r.statusText);
    insarStatus(`已注册 ${d.scene_id}（极化 ${(d.sar?.slc ? Object.keys(d.sar.slc) : []).join("/")}）`);
    await loadInsarScenes();
  } catch (e) { insarStatus("导入失败: " + e.message, true); }
}

async function uploadInsarFiles(files) {
  if (!files.length) return;
  const mb = files.reduce((s, f) => s + f.size, 0) / 1e6;
  insarStatus(`上传 ${files.length} 个产品包（共 ${mb.toFixed(0)} MB）…`);
  try {
    const r = await apiFetch("/api/insar/upload/batch", { method: "POST", body: filesToForm(files, "files") });
    const d = await readJson(r);
    if (!r.ok) throw new Error(d.detail || r.statusText);
    const { msg, hasFail } = summarizeBatch(d, "景 SLC");
    insarStatus(msg, hasFail);
    await loadInsarScenes();
  } catch (e) { insarStatus("上传失败: " + e.message, true); }
}

async function insarUploadZip() {
  await uploadInsarFiles(filesOf($("#insar-file")));
  $("#insar-file").value = "";
}

// InSAR 文件夹自动检索：递归收集所有产品包（.zip/.tar/.tar.gz/.tgz）
$("#insar-folder").addEventListener("change", async (e) => {
  const all = filesOf(e.target);
  e.target.value = "";
  if (!all.length) return;
  const pkgs = all.filter(DATA_EXT.insar);
  const skipped = all.length - pkgs.length;
  if (!pkgs.length) {
    insarStatus("文件夹中未发现支持的产品包（.zip/.tar/.tar.gz/.tgz）", true);
    toast("文件夹中未发现支持的 InSAR 产品包");
    return;
  }
  toast(`检索到 ${pkgs.length} 个产品包，跳过 ${skipped} 个其他文件`);
  await uploadInsarFiles(pkgs);
});

async function insarRun() {
  const st = $("#insar-run-status");
  st.classList.remove("err");
  const m = $("#insar-master").value, s = $("#insar-slave").value;
  if (!m || !s) { st.textContent = "请先导入至少两景 SLC"; st.classList.add("err"); return; }
  if (m === s) { st.textContent = "主从影像不能相同"; st.classList.add("err"); return; }
  st.textContent = "InSAR 处理中…";
  const body = {
    master: m, slave: s,
    options: {
      filter_alpha: (() => { const v = parseFloat($("#insar-alpha").value); return Number.isFinite(v) ? v : 0.5; })(),
      coh_min: (() => { const v = parseFloat($("#insar-cohmin").value); return Number.isFinite(v) ? v : 0.35; })(),
      detrend: $("#insar-detrend").checked,
    },
  };
  try {
    const r = await apiFetch("/api/insar/run", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const d = await readJson(r);
    if (!r.ok) throw new Error(d.detail || r.statusText);
    pollTasks();
  } catch (e) {
    st.textContent = "启动失败: " + e.message;
    st.classList.add("err");
  }
}

async function sbasRun() {
  const st = $("#sbas-run-status");
  st.classList.remove("err");
  const ids = [...$$("#sbas-scenes .sbas-pick:checked")].map((el) => el.value);
  if (ids.length < 3) { st.textContent = "SBAS 至少需要勾选 3 景 SLC"; st.classList.add("err"); return; }
  st.textContent = `SBAS 处理中（${ids.length} 景）…`;
  const numOrNull = (sel) => {
    const el = $(sel); if (!el) return null;
    const v = el.value.trim(); return v === "" ? null : parseFloat(v);
  };
  const body = {
    scene_ids: ids,
    options: {
      t_base_max: numOrNull("#sbas-tbase") || 365,
      bperp_max: numOrNull("#sbas-bperp"),
      closure_thr: numOrNull("#sbas-closure") || 1.5,
      coh_min: numOrNull("#sbas-cohmin") || 0.35,
    },
  };
  try {
    const r = await apiFetch("/api/insar/sbas/run", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const d = await readJson(r);
    if (!r.ok) throw new Error(d.detail || r.statusText);
    pollTasks();
  } catch (e) {
    st.textContent = "启动失败: " + e.message;
    st.classList.add("err");
  }
}

function renderSbasReport(rep) {
  const box = $("#sbas-report");
  if (!box || !rep) return;
  const rid = encodeURIComponent(rep.run_id || "");
  const imgs = (rep.outputs?.previews || []).filter((f) => typeof f === "string" && f.endsWith(".png"))
    .map((f) => {
      // 速率图可点选像元查时序；其余预览图保持只读
      const pick = f === "velocity_preview.png" ? ' data-sbas-pick="1" title="点击任意位置查看该像元形变时序"' : "";
      return `
      <figure class="r-fig">
        <img src="${escH(`/api/insar/sbas/image/${rid}/${encodeURIComponent(f)}`)}" alt="${escH(f)}" loading="lazy"${pick}>
        <figcaption>${escH(SBAS_IMG_CN[f.replace(".png", "")] || f)}</figcaption>
      </figure>`;
    }).join("");
  const netSrc = rep.outputs?.network_plot
    ? `<figure class="r-fig"><img src="${escH(`/api/insar/sbas/image/${rid}/${encodeURIComponent(rep.outputs.network_plot)}`)}" alt="基线网络" loading="lazy"><figcaption>基线网络（红=闭环剔坏对）</figcaption></figure>` : "";
  const v = rep.velocity || {};
  const fmt = (x, n = 2) => (x == null || Number.isNaN(x) ? "-" : Number(x).toFixed(n));
  box.innerHTML = `
    <div class="pp-6s-box">
      <div class="pp-6s-head"><b>SBAS 小基线集时序</b>
        <span class="r-tag clip">${escH(rep.scene_count)} 景</span>
        <span class="hint inline">参考日期 ${escH(rep.reference_date || "-")}</span>
      </div>
      <div class="hint tight">
        干涉对 ${escH(rep.pair_count)}（使用 ${escH(rep.pairs_used)}，闭环剔坏 ${escH(rep.pairs_removed_by_closure)}）·
        时间基线 ≤ ${escH(rep.network?.t_base_max_days ?? "?")} 天 ·
        波长 λ=${escH(fmt(rep.wavelength_m, 4))} m · 反演残差 RMS ${escH(fmt(rep.inversion_residual_rms_mean, 4))}
      </div>
      <div class="hint tight">
        平均 LOS 速率 均值 ${fmt(v.velocity_mean_mm_per_year)} mm/年，
        范围 ${fmt(v.velocity_min_mm_per_year)} ~ ${fmt(v.velocity_max_mm_per_year)} mm/年，
        时间相干性 ${fmt(v.temporal_coherence_mean, 3)}（有效像元 ${escH(v.valid_px || 0)}）
      </div>
      <div class="insar-imgs">${netSrc}${imgs}</div>
      <div id="sbas-series" class="sbas-series">
        <div class="hint tight">点击上方「平均 LOS 速率」图中的任意位置，查看该像元的逐期形变曲线。</div>
      </div>
      <details class="pg"><summary>方法说明与适用范围</summary><div class="pg-body">
        ${((rep.notes || []).map((n) => `<p class="hint">${escH(n)}</p>`).join(""))}
      </div></details>
      <div class="hint tight">生成时间 ${escH(rep.generated || "-")}</div>
    </div>`;
  const pick = box.querySelector("[data-sbas-pick]");
  if (pick) pick.addEventListener("click", (ev) => onSbasPick(ev, rid));
}

/* 点速度图取像元时序：用归一化坐标，避免预览 PNG 与栅格尺寸不一致导致错位 */
async function onSbasPick(ev, rid) {
  const img = ev.currentTarget;
  const rect = img.getBoundingClientRect();
  const u = (ev.clientX - rect.left) / rect.width;
  const v = (ev.clientY - rect.top) / rect.height;
  if (!(u >= 0 && u <= 1 && v >= 0 && v <= 1)) return;
  const box = $("#sbas-series");
  if (!box) return;
  box.textContent = "读取该像元时序…";
  try {
    const r = await apiFetch(
      `/api/insar/sbas/series/${rid}?u=${u.toFixed(5)}&v=${v.toFixed(5)}`);
    const d = await readJson(r);
    if (!r.ok) throw new Error(d.detail || r.statusText);
    drawSbasSeries(d, box);
  } catch (e) {
    box.innerHTML = `<div class="hint tight err">时序读取失败：${escH(e.message || e)}</div>`;
  }
}

function drawSbasSeries(d, box) {
  const vals = d.disp_mm || [];
  const pts = vals.map((y, i) => [i, y]).filter(([, y]) => y !== null);
  if (pts.length < 2) {
    box.innerHTML = `<div class="hint tight">该像元有效期数仅 ${pts.length} 期，`
      + `无法成曲线（可能位于水域、失相干区或边界外）。</div>`;
    return;
  }
  const W = 640, H = 170, padL = 46, padR = 12, padT = 14, padB = 26;
  const ys = pts.map(([, y]) => y);
  let lo = Math.min(...ys, 0), hi = Math.max(...ys, 0);
  if (hi - lo < 1e-6) { hi += 1; lo -= 1; }
  const sx = (i) => padL + (W - padL - padR) * (i / Math.max(vals.length - 1, 1));
  const sy = (y) => padT + (H - padT - padB) * (1 - (y - lo) / (hi - lo));
  const line = pts.map(([i, y]) => `${sx(i).toFixed(1)},${sy(y).toFixed(1)}`).join(" ");
  const dots = pts.map(([i, y]) =>
    `<circle cx="${sx(i).toFixed(1)}" cy="${sy(y).toFixed(1)}" r="2.6" fill="#38bdf8"/>`).join("");
  const zero = `<line x1="${padL}" y1="${sy(0).toFixed(1)}" x2="${W - padR}" y2="${sy(0).toFixed(1)}"
     stroke="currentColor" stroke-opacity="0.25" stroke-dasharray="3 3"/>`;
  box.innerHTML = `
    <div class="hint tight">
      像元 row=${escH(d.row)} col=${escH(d.col)}（栅格 ${escH(d.width)}×${escH(d.height)}）·
      有效 ${escH(d.valid_periods)}/${escH(d.n_periods)} 期 ·
      范围 ${escH((d.range_mm || []).map((x) => x.toFixed(1)).join(" ~ "))} mm
    </div>
    <svg class="sbas-chart" viewBox="0 0 ${W} ${H}" role="img"
         aria-label="该像元逐期累积形变曲线">
      ${zero}
      <polyline points="${line}" fill="none" stroke="#22d3ee" stroke-width="1.8"/>
      ${dots}
      <text x="${padL - 6}" y="${padT + 4}" text-anchor="end" font-size="10" fill="currentColor">${hi.toFixed(1)}</text>
      <text x="${padL - 6}" y="${H - padB}" text-anchor="end" font-size="10" fill="currentColor">${lo.toFixed(1)}</text>
      <text x="${padL}" y="${H - 8}" font-size="10" fill="currentColor">${escH(d.dates[0] || "")}</text>
      <text x="${W - padR}" y="${H - 8}" font-size="10" fill="currentColor" text-anchor="end">${escH(d.dates[d.dates.length - 1] || "")}</text>
      <text x="${padL - 6}" y="${sy(0).toFixed(1)}" text-anchor="end" font-size="9" fill="currentColor" opacity="0.6">0</text>
    </svg>
    <div class="hint tight">纵轴为相对参考日期的累积 LOS 位移（mm），负值表示远离卫星（沉降）。</div>`;
}

const SBAS_IMG_CN = {
  velocity_preview: "平均 LOS 速率（mm/年）",
  temporal_coherence_preview: "时间相干性",
  cumulative_final_preview: "末期累积形变（mm）",
};

const INSAR_IMG_CN = {
  phase_preview: "干涉相位（Goldstein 滤波）",
  coherence_preview: "相干性",
  displacement_preview: "LOS 形变（去趋势，mm）",
  amplitude_preview: "主影像幅度",
};

function renderInsarReport(rep) {
  const box = $("#insar-report");
  if (!rep) { box.innerHTML = ""; return; }
  const pid = encodeURIComponent(rep.pair_id || "");
  const imgs = (rep.outputs?.previews || []).filter((f) => typeof f === "string" && f.endsWith(".png"))
    .map((f) => `
      <figure class="r-fig">
        <img src="${escH(`/api/insar/image/${pid}/${encodeURIComponent(f)}`)}" alt="${escH(f)}" loading="lazy">
        <figcaption>${escH(INSAR_IMG_CN[f.replace(".png", "")] || f)}</figcaption>
      </figure>`).join("");
  const c = rep.coreg || {}, co = rep.coherence || {}, dp = rep.displacement || {};
  const fmt = (v, n = 2) => (v == null || Number.isNaN(v) ? "-" : Number(v).toFixed(n));
  box.innerHTML = `
    <div class="pp-6s-box">
      <div class="pp-6s-head"><b>InSAR 干涉对</b>
        <span class="r-tag clip">LT-1 L 波段</span>
        <span class="hint inline">${escH(rep.master?.name || "")} × ${escH(rep.slave?.name || "")}</span>
      </div>
      <div class="hint tight">
        波长 λ = ${escH(fmt(rep.wavelength_m, 4))} m · 时间基线 ${escH(rep.temporal_baseline_days ?? "?")} 天 ·
        多视 ${escH(rep.looks?.rg ?? 1)}×${escH(rep.looks?.az ?? 1)} ·
        配准残差 ${fmt(c.residual_px, 3)} px（互相关 ${fmt(c.ncc_median, 2)}，
        偏移 az/rg ${fmt(c.mean_drow, 1)}/${fmt(c.mean_dcol, 1)} px）
      </div>
      <div class="hint tight">
        相干性均值 ${fmt(co.mean, 3)}（高相干像元 ${fmt(co.high_pct, 1)}%）·
        LOS 形变 ${dp.valid_px ? `均值 ${fmt(dp.mean_mm)} mm，
        范围 ${fmt(dp.min_mm)} ~ ${fmt(dp.max_mm)} mm，
        P95|Δ| ${fmt(dp.p95_abs_mm)} mm（相干 ≥ ${fmt(dp.coh_min, 2)}）` : "无有效像元"}
      </div>
      <div class="insar-imgs">${imgs}</div>
      <details class="pg"><summary>方法说明与适用范围</summary><div class="pg-body">
        ${((rep.notes || []).map((n) => `<p class="hint">${escH(n)}</p>`).join(""))}
        <p class="hint">LOS 形变 = λ/(4π)·φ<sub>解缠</sub>，λ 为 L 波段波长；滤波采用
        Goldstein &amp; Werner (1998) α=${escH(fmt(rep.filter?.alpha, 1))}；
        解缠为最小二乘法（DCT，Ghiglia &amp; Romero 1994）。</p>
      </div></details>
      <div class="hint tight">生成时间 ${escH(rep.generated || "-")}</div>
    </div>`;
}

/* ==================== 矿山环境监测专题 ==================== */
/* 数字格式化（矿山专题用；其它模块如需也可复用） */
function fmt(v, digits = 2) {
  if (v == null || !isFinite(v)) return "-";
  return Number(v).toFixed(digits);
}

let miningInit = false;

async function initMining() {
  await loadScenes();
  const box = $("#mt-scenes");
  const optical = visibleScenes().slice()
    .sort((a, b) => (a.date || "").localeCompare(b.date || ""));
  if (!optical.length) {
    box.innerHTML = `<span class="hint">暂无已下载场景，请先在检索下载页下载或上传影像</span>`;
    return;
  }
  // 切回页签重建列表时保留已勾选场景
  const prevChecked = new Set([...$$("#mt-scenes .mt-pick:checked")].map((el) => el.value));
  box.innerHTML = optical.map((s) => `
    <label class="scene-pick"><input type="checkbox" class="mt-pick" value="${escH(s.scene_id)}"${prevChecked.has(s.scene_id) ? " checked" : ""}>
      <span title="${escH(sceneLabel(s))}">${escH(s.date || "?")} · ${escH(s.source)}${s.has_thermal ? " · 温度" : ""}</span>
    </label>`).join("");
  miningInit = true;
}

/* 矿山专题范围：检索页矩形 AOI + 上传边界（上传边界为逐像元精确裁剪，可单独或叠加矩形） */
let miningClipAoi = null;      // {id, name, area_km2, vertices, parts, bbox, preview}

function setMiningBoundaryState() {
  const has = !!miningClipAoi;
  $("#btn-mt-boundary-preview").disabled = !has;
  $("#btn-mt-boundary-clear").disabled = !has;
  const el = $("#mt-boundary-info");
  el.classList.remove("err");
  if (!has) {
    el.textContent = "未选择边界文件；不勾选则按矩形/整景计算";
    return;
  }
  el.innerHTML = `已加载 <b>${escH(miningClipAoi.name)}</b> · 面积 ${escH(miningClipAoi.area_km2)} km²`
    + ` · ${escH(miningClipAoi.vertices)} 个顶点`
    + (miningClipAoi.parts > 1 ? ` · ${escH(miningClipAoi.parts)} 个面` : "")
    + ` · ${$("#mt-boundary").checked ? "已启用" : "未启用（勾选后生效）"}`
    + ` · <span class="tmp-tag">临时边界，不保存</span>`;
}

/* 矿山范围解析：矩形 bbox 与上传边界 clip 各自独立，可同时给出（后端 _mining_scope 求交，clip 逐像元） */
function miningBbox(statusEl) {
  let bbox = null, clip = null;
  if ($("#mt-clip").checked) {
    const b = ["w-x1", "w-y1", "w-x2", "w-y2"].map((i) => parseFloat($("#" + i).value));
    const bad = validateBbox(b);
    if (bad) {
      $("#mt-clip").checked = false;
      markBboxValidity(true);
      if (statusEl) {
        statusEl.classList.remove("err");
        statusEl.textContent = "检索页未设置有效 AOI（" + bad + "），已改用上传边界/整景";
      }
    } else {
      markBboxValidity(false);
      bbox = b;
    }
  }
  if (!$("#mt-clip").checked && statusEl && !$("#mt-boundary").checked) markBboxValidity(false);
  if ($("#mt-boundary").checked) {
    if (!miningClipAoi) {
      if (statusEl) {
        statusEl.textContent = "已勾选边界裁剪但尚未上传边界文件，请先上传（或取消勾选）";
        statusEl.classList.add("err");
      }
      return { bbox: null, clip: null, error: "已勾选边界裁剪但尚未上传边界文件" };
    }
    clip = { aoi_id: miningClipAoi.id };
  }
  return { bbox, clip };
}

$("#mt-boundary-file").addEventListener("change", async (e) => {
  const f = e.target.files[0];
  if (!f) return;
  const el = $("#mt-boundary-info");
  const oldAoi = miningClipAoi;         // 暂存旧边界，成功后再释放（失败时保留）
  el.classList.remove("err");
  el.textContent = "解析边界中…";
  try {
    const aoi = await uploadClipFile(f);
    if (oldAoi) releaseAoi(oldAoi);     // 仅在成功后释放旧边界
    miningClipAoi = aoi;
    $("#mt-boundary").checked = true;   // 上传即启用
  } catch (err) {
    if (oldAoi) miningClipAoi = oldAoi;
    el.textContent = "边界解析失败: " + (err && err.message ? err.message : err);
    el.classList.add("err");
    e.target.value = "";
    return;                              // 不调用 setState，保留错误提示
  }
  setMiningBoundaryState();
  e.target.value = "";
});

$("#mt-boundary").addEventListener("change", () => { if (miningClipAoi) setMiningBoundaryState(); });

$("#btn-mt-boundary-clear").addEventListener("click", () => {
  releaseAoi(miningClipAoi);
  miningClipAoi = null;
  $("#mt-boundary").checked = false;
  setMiningBoundaryState();
});

$("#btn-mt-boundary-preview").addEventListener("click", () => showClipPreview(miningClipAoi));

$("#mt-q").addEventListener("input", () => {
  const q = $("#mt-q").value.trim().toLowerCase();
  $$("#mt-scenes .scene-pick").forEach((lb) => {
    lb.style.display = (!q || lb.textContent.toLowerCase().includes(q)) ? "" : "none";
  });
});

function mtCheckedIds() {
  return [...$$(".mt-pick:checked")].map((c) => c.value).sort((a, b) => {
    const da = sceneIndex.get(a)?.date || "", db = sceneIndex.get(b)?.date || "";
    return da.localeCompare(db);
  });
}

/* 面积表（分级/变化共用） */
function classTableHtml(classes, pixelKm2) {
  return `<table class="mini-table"><thead><tr><th>类别</th><th>面积 km²</th><th>占比%</th></tr></thead><tbody>` +
    classes.map((c) => `<tr><td>${escH(c.label)}</td><td>${fmt(c.area_km2, 3)}</td><td>${fmt(c.pct, 1)}</td></tr>`).join("") +
    `</tbody></table>` + (pixelKm2 ? `<div class="hint tight">像元 ${fmt(pixelKm2 * 1e6, 0)} m²</div>` : "");
}

/* 尾矿库/积水面积时序 */
$("#btn-mt-water").addEventListener("click", async () => {
  const st = $("#mt-water-status");
  st.classList.remove("err");
  const ids = mtCheckedIds();
  if (ids.length < 2) { st.textContent = "请至少勾选 2 景场景"; st.classList.add("err"); return; }
  if (st.dataset.busy) return;
  st.dataset.busy = "1";
  const scope = miningBbox(st);
  if (scope.error) { delete st.dataset.busy; return; }
  const { bbox, clip } = scope;
  let active = null;
  try {
    active = requestWithProgress("/api/mining/tailings-series", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        scene_ids: ids, bbox, clip,
        water_th: parseFloat($("#mt-water-th").value) || 0,
        formula: $("#mt-water-formula").value,
      }),
    }, { statusEl: st, label: `正在计算 ${ids.length} 景水体面积` });
    attachCancel(st, active);
    const d = await active;
    if (!d || !d.records) throw new Error("服务端返回格式异常");
    const s = d.summary;
    st.textContent = `完成：${s.n_valid}/${s.n_total} 景有效`
      + ((bbox || clip) ? " · 已按范围统计" : "");
    drawWaterAreaChart(d.records);
    let html = "";
    if (s.change) {
      const c = s.change;
      html += `<div class="callout ${c.delta_km2 > 0 ? "warn" : "ok"}">首末对比 ${escH(c.first.date)} → ${escH(c.last.date)}：
        <b>${c.delta_km2 > 0 ? "+" : ""}${fmt(c.delta_km2, 3)} km²（${c.direction}${c.delta_pct != null ? " " + fmt(c.delta_pct, 1) + "%" : ""}）</b></div>`;
    }
    if (s.max) html += `<div class="hint">最大水面 ${fmt(s.max.area_km2, 3)} km²（${escH(s.max.date)}）</div>`;
    html += `<table class="mini-table"><thead><tr><th>日期</th><th>面积 km²</th><th>有效%</th><th>提示</th></tr></thead><tbody>` +
      d.records.map((r) => `<tr><td>${escH(r.date)}</td><td>${r.area_km2 != null ? fmt(r.area_km2, 3) : "-"}</td>
        <td>${r.valid_pct != null ? fmt(r.valid_pct, 1) : "-"}</td>
        <td class="hint tight">${escH(r.error || r.quality_warning || "")}</td></tr>`).join("") +
      `</tbody></table>`;
    if (s.csv) html += `<div class="hint tight">报表已保存：${escH(s.csv)}</div>`;
    $("#mt-water-result").innerHTML = html;
  } catch (err) {
    st.textContent = operationError(err, active || {}, "水体面积时序计算失败");
    st.classList.add("err");
  } finally { delete st.dataset.busy; }
});

function drawWaterAreaChart(records) {
  const box = $("#mt-water-chart");
  const pts = records.filter((r) => typeof r.area_km2 === "number");
  if (pts.length < 2) { box.innerHTML = `<span class="hint">有效期数不足，无法绘制曲线</span>`; return; }
  const W = 720, H = 300, pad = { l: 60, r: 16, t: 20, b: 46 };
  const ys = pts.map((p) => p.area_km2);
  let lo = Math.min(...ys), hi = Math.max(...ys);
  if (hi - lo < 1e-6) { lo -= 0.5; hi += 0.5; }
  const span = hi - lo; lo -= span * 0.1; hi += span * 0.1;
  const x = (i) => pad.l + (i * (W - pad.l - pad.r)) / (pts.length - 1);
  const y = (v) => pad.t + (1 - (v - lo) / (hi - lo)) * (H - pad.t - pad.b);
  let g = "";
  for (let k = 0; k <= 4; k++) {
    const v = lo + ((hi - lo) * k) / 4;
    g += `<line x1="${pad.l}" y1="${y(v)}" x2="${W - pad.r}" y2="${y(v)}" stroke="var(--chart-grid)"/>
          <text x="${pad.l - 8}" y="${y(v) + 4}" text-anchor="end" class="ax">${v.toFixed(2)}</text>`;
  }
  const path = pts.map((p, i) => `${i ? "L" : "M"}${x(i)},${y(p.area_km2)}`).join("");
  const dots = pts.map((p, i) => `<circle cx="${x(i)}" cy="${y(p.area_km2)}" r="3.5" fill="var(--accent)"/>
    <text x="${x(i)}" y="${y(p.area_km2) - 9}" text-anchor="middle" class="ax">${p.area_km2.toFixed(2)}</text>`).join("");
  const labels = pts.map((p, i) => `<text x="${x(i)}" y="${H - 12}" text-anchor="middle" class="ax">${escH((p.date || "").slice(0, 7))}</text>`).join("");
  box.innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="img">${g}<path d="${path}" fill="none" stroke="var(--accent)" stroke-width="2"/>${dots}${labels}</svg>`;
}

/* 采坑/排土场裸土分级（取勾选的第一景） */
$("#btn-mt-bare").addEventListener("click", async () => {
  const st = $("#mt-bare-status");
  st.classList.remove("err");
  const ids = mtCheckedIds();
  if (!ids.length) { st.textContent = "请先勾选 1 景场景"; st.classList.add("err"); return; }
  if (st.dataset.busy) return;
  st.dataset.busy = "1";
  const scope = miningBbox(st);
  if (scope.error) { delete st.dataset.busy; return; }
  const { bbox, clip } = scope;
  let active = null;
  try {
    active = requestWithProgress("/api/mining/bare-grade", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ scene_id: ids[0], bbox, clip }),
    }, { statusEl: st, label: "正在计算裸土分级" });
    attachCancel(st, active);
    const d = await active;
    if (!d || !d.classes) throw new Error("服务端返回格式异常");
    st.textContent = `完成：${escH(d.scene_id.slice(0, 30))} · 中重度裸露 ${fmt(d.severe_pct, 1)}%`;
    $("#mt-classes").innerHTML =
      `<div class="callout ${d.severe_pct > 30 ? "warn" : "ok"}">中重度裸露合计 <b>${fmt(d.severe_pct, 1)}%</b>（有效像元 ${fmt(d.valid_pct, 1)}%）</div>` +
      classTableHtml(d.classes, d.pixel_km2) +
      `<div class="hint tight">${escH(d.note)}${d.csv ? " · 报表：" + escH(d.csv) : ""}</div>`;
  } catch (err) {
    st.textContent = operationError(err, active || {}, "裸土分级计算失败");
    st.classList.add("err");
  } finally { delete st.dataset.busy; }
});

/* 排土场变化 / 复垦检测（取勾选的最早与最晚景） */
$("#btn-mt-dump").addEventListener("click", async () => {
  const st = $("#mt-dump-status");
  st.classList.remove("err");
  const ids = mtCheckedIds();
  if (ids.length < 2) { st.textContent = "请至少勾选 2 景（取最早与最晚对比）"; st.classList.add("err"); return; }
  if (st.dataset.busy) return;
  st.dataset.busy = "1";
  const scope = miningBbox(st);
  if (scope.error) { delete st.dataset.busy; return; }
  const { bbox, clip } = scope;
  let active = null;
  try {
    active = requestWithProgress("/api/mining/dump-change", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        scene_a: ids[0], scene_b: ids[ids.length - 1], bbox, clip,
        th: parseFloat($("#mt-dump-th").value) || 0.03,
        cross_check: $("#mt-dump-cross").checked,
      }),
    }, { statusEl: st, label: "正在计算两期变化" });
    attachCancel(st, active);
    const d = await active;
    if (!d || !d.classes) throw new Error("服务端返回格式异常");
    const [expand, stable, reclaim] = d.classes;
    st.textContent = `完成：扩张 ${fmt(expand.pct, 1)}% · 复垦 ${fmt(reclaim.pct, 1)}%`;
    $("#mt-classes").innerHTML =
      `<div class="hint tight">对比 ${escH(d.scene_a.slice(0, 24))} → ${escH(d.scene_b.slice(0, 24))}（有效像元 ${fmt(d.valid_pct, 1)}%）</div>` +
      classTableHtml(d.classes, d.pixel_km2) +
      (d.warnings || []).map((w) => `<div class="callout warn">⚠ ${escH(w)}</div>`).join("") +
      `<div class="hint tight">${escH(d.note)}${d.csv ? " · 报表：" + escH(d.csv) : ""}</div>`;
  } catch (err) {
    st.textContent = operationError(err, active || {}, "变化检测失败");
    st.classList.add("err");
  } finally { delete st.dataset.busy; }
});

/* ============================================================
   SHP × 边界 空间匹配（自动匹配表单）
   前端用 shpjs 读取 SHP/ZIP 转 GeoJSON，只传几何给后端，不上传原文件。
   遵守滚动可用性加固：file input 由全局捕获 blur 覆盖；number 滚轮由 main 委托；
   本模块不再新增任何 focus / wheel 监听，结果表容器自带内滚不嵌套面板。
   ============================================================ */
(function spatialMatchModule() {
  const shpFile = $("#match-shp-file");
  const bndFile = $("#match-boundary-file");
  const srcSel = $("#match-boundary-source");
  const statusEl = $("#match-status");
  if (!shpFile || !statusEl) return;   // 页面结构缺失时静默跳过

  let shpFeatures = null;              // 最近一次读取的 SHP FeatureCollection
  let matchResult = null;              // 最近一次匹配结果（含 match_id）
  let matchSortKey = null, matchSortDir = 1;
  let matchLayer = L.layerGroup().addTo(map);
  let boundaryGeoJson = null;          // 上传边界的完整 GeoJSON（供内联提交）

  function setStatus(msg, err) {
    statusEl.textContent = msg || "";
    statusEl.classList.toggle("err", !!err);
  }

  /* 读取 SHP / ZIP / GeoJSON -> FeatureCollection（内存，不上传原文件） */
  async function readShp(file) {
    const ext = file.name.toLowerCase().split(".").pop();
    let gj;
    if (ext === "zip" || ext === "shp") {
      if (typeof shp !== "function") throw new Error("shpjs 未加载，无法解析 SHP/ZIP");
      gj = await shp(await file.arrayBuffer());
    } else {
      gj = JSON.parse(await file.text());
    }
    // shpjs 多图层返回数组，展平全部要素
    const feats = Array.isArray(gj)
      ? gj.flatMap((g) => (g.features || []))
      : (gj.type === "FeatureCollection" ? (gj.features || []) : [gj]);
    if (!feats.length) throw new Error("矢量文件中未找到要素");
    return { type: "FeatureCollection", features: feats };
  }

  shpFile.addEventListener("change", async (e) => {
    const f = e.target.files[0];
    if (!f) return;
    setStatus("正在读取 SHP 要素…");
    try {
      shpFeatures = await readShp(f);
      const n = shpFeatures.features.length;
      $("#match-shp-info").textContent =
        `已载入 ${escH(f.name)} · ${n} 个要素（浏览器本地读取，未上传原文件）`;
      setStatus(`SHP 读取完成：${n} 个要素，请选择边界并开始匹配`);
    } catch (err) {
      shpFeatures = null;
      $("#match-shp-info").textContent = "尚未载入 SHP 要素。";
      setStatus("SHP 读取失败：" + err.message, true);
    }
    e.target.value = "";
  });

  /* 边界来源切换：仅 file 模式显示上传控件 */
  function syncBoundarySource() {
    const v = srcSel.value;
    $("#match-boundary-label").style.display = (v === "file") ? "" : "none";
  }
  srcSel.addEventListener("change", syncBoundarySource);
  syncBoundarySource();

  bndFile.addEventListener("change", async (e) => {
    const f = e.target.files[0];
    if (!f) return;
    setStatus("正在读取边界文件…");
    try {
      boundaryGeoJson = await readShp(f);
      setStatus(`边界已载入：${boundaryGeoJson.features.length} 个面要素`);
    } catch (err) {
      boundaryGeoJson = null;
      setStatus("边界读取失败：" + err.message, true);
    }
    e.target.value = "";
  });

  /* 构造 clip 请求参数：file=内联 geojson / rect=检索页矩形 / clip=已上传 aoi_id */
  function buildClip() {
    const v = srcSel.value;
    if (v === "file") {
      if (!boundaryGeoJson) throw new Error("请先上传检索边界文件");
      // 复用后端 _resolve_clip 的 inline geojson 分支；先本地合并要素为 FeatureCollection
      return { geojson: boundaryGeoJson, name: "上传边界" };
    }
    if (v === "rect") {
      const b = ["w-x1", "w-y1", "w-x2", "w-y2"].map((i) => parseFloat($("#" + i).value));
      const bad = validateBbox(b);
      if (bad) throw new Error(bad + "（请先在检索页框选或输入坐标）");
      return { geojson: {
        type: "Polygon",
        coordinates: [[[b[0], b[1]], [b[2], b[1]], [b[2], b[3]], [b[0], b[3]], [b[0], b[1]]]],
      }, name: "检索框选矩形" };
    }
    if (v === "clip") {
      if (!clipAoi || !clipAoi.id) throw new Error("检索页尚无已加载的裁剪边界，请先在「指数处理」页上传边界");
      return { aoi_id: clipAoi.id, name: clipAoi.name || "裁剪边界" };
    }
    throw new Error("未知边界来源");
  }

  $("#btn-match").addEventListener("click", async () => {
    if (!shpFeatures) { setStatus("请先载入 SHP 要素", true); return; }
    const btn = $("#btn-match");
    if (btn.dataset.busy) return;
    btn.dataset.busy = "1";
    btn.disabled = true;
    setStatus("正在匹配…");
    try {
      const clip = buildClip();
      const r = await apiFetch("/api/spatial-match", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          features: shpFeatures, clip,
          basis: $("#match-basis").value,
          min_coverage: parseFloat($("#match-min-coverage").value) || 0,
          limit: 200,
        }),
      });
      const d = await readJson(r);
      if (!r.ok) throw new Error(d.detail || r.statusText);
      matchResult = d;
      renderMatchResult(d);
      setStatus(`匹配完成：${d.matched}/${d.total} 个要素命中`);
    } catch (err) {
      setStatus("空间匹配失败：" + err.message, true);
    } finally {
      delete btn.dataset.busy;
      btn.disabled = false;
    }
  });

  function covOf(it) {
    return $("#match-basis").value === "boundary"
      ? (it.aoi_coverage ?? 0) : (it.coverage ?? 0);
  }
  function otherCovOf(it) {
    return $("#match-basis").value === "boundary"
      ? (it.coverage ?? 0) : (it.aoi_coverage ?? "—");
  }

  function renderMatchResult(d) {
    $("#match-summary").style.display = "";
    $("#match-table-wrap").style.display = "";
    $("#match-tools").style.display = "";
    const basisName = d.basis === "boundary" ? "边界被要素覆盖" : "要素被边界覆盖";
    const warn = (d.warnings || []).length
      ? `<span class="ms-warn">⚠ ${escH(d.warnings.length)} 条提示（详见表格下方状态）</span>` : "";
    $("#match-summary").innerHTML =
      `<span>边界：<b>${escH(d.boundary.name || "检索边界")}</b></span>` +
      `<span>命中 <b class="ms-good">${d.matched}</b> / ${d.total} 要素</span>` +
      `<span>未命中 <b>${d.unmatched}</b></span>` +
      (d.skipped ? `<span>跳过 <b>${d.skipped}</b></span>` : "") +
      `<span>阈值 <b>${d.threshold}%</b>（${escH(basisName)}）</span>` +
      `<span>面积 ${escH(d.boundary.area_km2)} km²</span>` +
      (d.truncated ? `<span class="ms-warn">仅显示前 ${d.items.length} 条</span>` : "") + warn;
    drawMatchTable();
  }

  function sortedItems() {
    const arr = (matchResult?.items || []).slice();
    if (!matchSortKey) return arr;
    return arr.sort((a, b) => {
      const val = (it) => matchSortKey === "area" ? (it.area_km2 || 0)
        : matchSortKey === "cov" ? covOf(it)
        : matchSortKey === "cov2" ? (typeof otherCovOf(it) === "number" ? otherCovOf(it) : -1)
        : 0;
      const x = val(a), y = val(b);
      return (x < y ? -1 : x > y ? 1 : 0) * matchSortDir;
    });
  }

  function drawMatchTable() {
    const tb = $("#match-table tbody");
    tb.innerHTML = sortedItems().map((it) => {
      const name = `${it.id}${it.name && it.name !== it.id ? " · " + it.name : ""}`;
      const cov = covOf(it), other = otherCovOf(it);
      return `<tr class="${it.matched ? "" : "unmatched"}">
        <td>${it.idx + 1}</td>
        <td title="${escH(name)}">${escH(name)}</td>
        <td>${escH(it.geom_type)}</td>
        <td>${it.area_km2}</td>
        <td class="cell-cov">${cov}%</td>
        <td>${typeof other === "number" ? other + "%" : escH(other)}</td>
        <td><span class="pill ${it.matched ? "yes" : "no"}">${it.matched ? "匹配" : "未命中"}</span></td>
        <td><button class="lnk" data-locate="${it.idx}">定位</button></td>
      </tr>`;
    }).join("");
    tb.querySelectorAll("button[data-locate]").forEach((b) => {
      b.addEventListener("click", () => {
        const idx = parseInt(b.getAttribute("data-locate"), 10);
        const it = (matchResult?.items || []).find((x) => x.idx === idx);
        if (!it || !it.geometry) return;
        matchLayer.clearLayers();
        L.geoJSON(it.geometry, {
          style: { color: it.matched ? "#34d399" : "#f59e0b", weight: 2, fillOpacity: .25 },
        }).addTo(matchLayer);
        const bbox = it.bbox;
        if (bbox && bbox.length === 4)
          map.fitBounds([[bbox[1], bbox[0]], [bbox[3], bbox[2]]], { padding: [40, 40], maxZoom: 17 });
      });
    });
  }

  $$("#match-table th.sortable").forEach((th) => {
    th.addEventListener("click", () => {
      const k = th.getAttribute("data-sort");
      if (matchSortKey === k) matchSortDir *= -1;
      else { matchSortKey = k; matchSortDir = -1; }
      $$("#match-table th.sortable i").forEach((i) => (i.textContent = ""));
      th.querySelector("i").textContent = matchSortDir > 0 ? "▲" : "▼";
      drawMatchTable();
    });
  });

  function download(url, filename) {
    const a = document.createElement("a");
    a.href = url; a.download = filename; document.body.appendChild(a); a.click();
    setTimeout(() => a.remove(), 0);
  }
  function exportUrl(fmt) {
    const mid = matchResult?.match_id;
    return mid ? `/api/spatial-match/export?match_id=${encodeURIComponent(mid)}&format=${fmt}` : null;
  }
  $("#match-csv").addEventListener("click", () => {
    const u = exportUrl("csv"); if (u) download(u, "spatial_match.csv");
  });
  $("#match-geojson").addEventListener("click", () => {
    const u = exportUrl("geojson"); if (u) download(u, "spatial_match.geojson");
  });
  $("#match-hl").addEventListener("click", () => {
    if (!matchResult) return;
    matchLayer.clearLayers();
    const items = matchResult.items.filter((it) => it.matched && it.geometry);
    L.geoJSON({ type: "FeatureCollection", features: items.map((it) => ({
      type: "Feature", geometry: it.geometry,
      properties: { name: it.name, coverage: covOf(it) },
    })) }, {
      style: { color: "#34d399", weight: 1.5, fillOpacity: .2 },
      onEachFeature: (f, layer) => {
        layer.bindTooltip(`${escH(f.properties.name)} · ${f.properties.coverage}%`);
      },
    }).addTo(matchLayer);
    setStatus(`已在地图高亮 ${items.length} 个匹配要素`);
  });
  $("#match-clear").addEventListener("click", () => {
    matchLayer.clearLayers(); setStatus("已清除匹配高亮");
  });
})();

/* ============================================================
   陆探一号检索助手（独立模块 #tab-lutan）
   - 独立地图 #lt-map + 独立 AOI 坐标/上传 + 生成官网检索引导
   - 复用 /api/lutan/assist 与 #lutan-modal、runLutanAssist()
   - 边界仅取 bbox 用于检索条件，aoi_id 用完即释放（不常驻）
   ============================================================ */
(function lutanModule() {
  if (!$("#tab-lutan")) return;
  const LT_COORDS = ["lt-x1", "lt-y1", "lt-x2", "lt-y2"];
  let ltMap = null, ltRect = null, ltDrawCleanup = null;
  let ltAoi = null;                       // 上传矢量得到的临时 aoi（仅取 bbox）

  function ltStatus(msg, err) {
    const el = $("#lt-status");
    if (!el) return;
    el.textContent = msg || "";
    el.classList.toggle("err", !!err);
  }
  function ltReadBbox() {
    return LT_COORDS.map((id) => parseFloat($("#" + id)?.value));
  }
  function ltSetBbox(b) {
    LT_COORDS.forEach((id, i) => { $("#" + id).value = Number(b[i]).toFixed(4); });
    if (ltMap && ltRect) ltMap.removeLayer(ltRect);
    if (ltMap) {
      ltRect = L.rectangle([[b[1], b[0]], [b[3], b[2]]],
        { color: "#38bdf8", weight: 2, fillOpacity: 0.08 }).addTo(ltMap);
      ltMap.fitBounds(ltRect.getBounds(), { padding: [20, 20] });
    }
    LT_COORDS.forEach((id) => $("#" + id).classList.remove("invalid"));
  }
  function ltInitMap() {
    if (ltMap) { setTimeout(() => ltMap.invalidateSize(), 60); return; }
    ltMap = L.map("lt-map", { zoomControl: true }).setView([38.26, 109.49], 10);
    L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png",
      { maxZoom: 18, attribution: "© OpenStreetMap" }).addTo(ltMap);
    setTimeout(() => ltMap.invalidateSize(), 80);
  }
  // 懒加载瓦片：离线环境下瓦片失败不影响交互，兜底背景由 CSS 提供
  window.initLutan = function initLutan() {
    ltInitMap();
  };

  function ltOpenDraw() {
    if (!ltMap) ltInitMap();
    if (ltDrawCleanup) ltDrawCleanup(true);
    ltStatus("请在地图上拖拽矩形框选区域（按 Esc 取消）");
    ltMap.dragging.disable();
    let start = null, done = false;
    function finish(cancelled) {
      if (done) return;
      done = true;
      ltMap.off("mousedown", onDown);
      document.removeEventListener("pointerup", onDocUp);
      document.removeEventListener("keydown", onKey);
      ltMap.dragging.enable();
      ltDrawCleanup = null;
      if (cancelled) ltStatus("已取消框选");
    }
    function onDown(e) { start = e.latlng; ltMap.off("mousedown", onDown); }
    function onDocUp(e) {
      if (!start) return;
      try {
        if (ltMap.getContainer().contains(e.target)) {
          const end = ltMap.mouseEventToLatLng(e);
          ltSetBbox([
            Math.min(start.lng, end.lng), Math.min(start.lat, end.lat),
            Math.max(start.lng, end.lng), Math.max(start.lat, end.lat),
          ]);
          ltStatus("已设置 AOI");
        } else {
          ltStatus("已取消框选（鼠标在地图外释放）");
        }
      } finally { finish(false); }
    }
    function onKey(e) { if (e.key === "Escape") { ltStatus("已取消框选"); finish(true); } }
    ltMap.on("mousedown", onDown);
    document.addEventListener("pointerup", onDocUp);
    document.addEventListener("keydown", onKey);
    ltDrawCleanup = finish;
  }
  $("#btn-lt-rect")?.addEventListener("click", ltOpenDraw);
  $("#btn-lt-clear")?.addEventListener("click", () => {
    if (ltRect && ltMap) { ltMap.removeLayer(ltRect); ltRect = null; }
    if (ltAoi) { releaseAoi(ltAoi); ltAoi = null; }
    LT_COORDS.forEach((id) => { $("#" + id).value = ""; });
    $("#lt-aoi-info").textContent = "";
    ltStatus("已清除范围");
  });
  LT_COORDS.forEach((id) =>
    $("#" + id)?.addEventListener("change", () => {
      const b = ltReadBbox();
      const bad = validateBbox(b);
      LT_COORDS.forEach((x) => $("#" + x).classList.toggle("invalid", !!bad));
      if (bad) { ltStatus(bad, true); return; }
      ltStatus("");
      if (ltRect && ltMap) { ltMap.removeLayer(ltRect); ltRect = null; }
    }));

  $("#lt-aoi-file")?.addEventListener("change", async (e) => {
    const f = e.target.files[0];
    if (!f) return;
    const el = $("#lt-aoi-info");
    el.classList.remove("err");
    el.textContent = "解析边界中…";
    try {
      const aoi = await uploadClipFile(f);
      if (ltAoi) releaseAoi(ltAoi);        // 成功后释放旧 aoi
      ltAoi = aoi;
      if (aoi.bbox) ltSetBbox(aoi.bbox);   // 取 bbox 落入检索条件
      el.textContent = `已加载 ${escH(aoi.name || "矢量边界")} · ${
        Number(aoi.area_km2 || 0).toFixed(2)} km²（用于检索范围参考）`;
      ltStatus("已从矢量文件读取范围");
    } catch (err) {
      el.textContent = "边界解析失败: " + (err && err.message ? err.message : err);
      el.classList.add("err");
      ltStatus("矢量解析失败，请检查文件", true);
    }
    e.target.value = "";
  });

  $("#btn-lutan-assist")?.addEventListener("click", async () => {
    const bbox = ltReadBbox();
    const bad = validateBbox(bbox);
    if (bad) { LT_COORDS.forEach((x) => $("#" + x).classList.toggle("invalid", true)); ltStatus(bad, true); return; }
    const start = $("#lt-start")?.value, end = $("#lt-end")?.value;
    if (!start || !end) { ltStatus("请选择开始与结束日期", true); return; }
    if (start > end) { ltStatus("开始日期不能晚于结束日期", true); return; }
    const mc = parseFloat($("#lt-min-coverage")?.value);
    await runLutanAssist({
      bbox, start, end,
      max_cloud: 20,
      min_coverage: Number.isFinite(mc) ? Math.min(100, Math.max(0, mc)) : 100,
    }, $("#lt-status"));
  });
})();

/* ============================================================
   数据看板（本地资产驾驶舱）
   数据源（全部现成接口，无需后端改动）：
   /api/history -> {items, stats{total,download,process,running,failed,bytes}}
   /api/tasks   -> 内存任务数组（status: running/cancelling/done/failed/...）
   /api/scenes  -> 场景数组
   /api/storage -> disk{free,total}, results_disk{free,total}
   /api/schedules -> 定时任务数组
   ============================================================ */
let dashLoading = false;
async function initDashboard() {
  if (dashLoading) return;
  dashLoading = true;
  const errEl = $("#dash-error");
  if (errEl) { errEl.textContent = "正在汇总本机数据…"; errEl.classList.remove("err"); }
  try {
    const [histRes, tasksRes, scenesRes, storageRes, schedRes] = await Promise.all([
      apiFetch("/api/history?limit=500"),
      apiFetch("/api/tasks"),
      apiFetch("/api/scenes"),
      apiFetch("/api/storage"),
      apiFetch("/api/schedules"),
    ]);
    const [hist, tasks, scenes, storage, schedules] = await Promise.all([
      readJson(histRes), readJson(tasksRes), readJson(scenesRes),
      readJson(storageRes), readJson(schedRes),
    ]);
    if (!histRes.ok) throw new Error(hist.detail || "历史数据读取失败");
    const items = Array.isArray(hist.items) ? hist.items : [];
    const stats = hist.stats || {};
    const taskList = Array.isArray(tasks) ? tasks : [];
    const sceneList = Array.isArray(scenes) ? scenes : [];
    const schedList = Array.isArray(schedules) ? schedules : [];
    const running = taskList.filter((t) => ["running", "cancelling"].includes(t.status)).length;

    // KPI
    setText("#kpi-scenes", String(sceneList.length));
    const optical = sceneList.filter((s) => s.kind !== "sar").length;
    const sar = sceneList.length - optical;
    setText("#kpi-scenes-sub", `光学 ${optical} · SAR ${sar}`);
    const total = Number(stats.total || items.length || 0);
    setText("#kpi-history", String(total));
    setText("#kpi-history-sub", `下载 ${stats.download || 0} / 处理 ${stats.process || 0}`);
    setText("#kpi-running", String(running));
    setText("#kpi-running-sub", schedList.length ? `定时任务 ${schedList.length}` : "实时队列");
    const today = new Date().toISOString().slice(0, 10);
    const todayCount = items.filter((e) => String(e.created_at || "").slice(0, 10) === today).length;
    setText("#kpi-today", String(todayCount));
    const done = total - Number(stats.failed || 0) - Number(stats.running || 0);
    const successRate = total > 0 ? Math.max(0, Math.min(100, (done / total) * 100)) : 0;
    setText("#kpi-success", successRate.toFixed(0) + "%");
    setText("#kpi-success-sub", `失败 ${stats.failed || 0} · 累计 ${fmtBytes(stats.bytes || 0)}`);

    // 磁盘（下载根目录：/api/storage 的 free/total 在顶层，兼容 disk 子对象写法）
    const disk = (storage.disk || storage);
    const free = Number(disk.free || 0), totalB = Number(disk.total || 0);
    setText("#kpi-disk", totalB ? fmtBytes(free) : "—");
    setText("#kpi-disk-sub", totalB ? `总容量 ${fmtBytes(totalB)}` : "不可用");

    // 任务构成环形：下载 / 处理 / 失败
    const dCount = Number(stats.download || 0), pCount = Number(stats.process || 0);
    const fCount = Number(stats.failed || 0);
    const segs = [
      { label: "下载任务", value: dCount, color: "var(--c-mean)" },
      { label: "处理任务", value: pCount, color: "var(--c-median)" },
      { label: "失败任务", value: fCount, color: "var(--danger)" },
    ];
    renderDonut("donut-tasks", "donut-tasks-label", "legend-tasks", segs,
      total ? `${total}` : "0");

    // 存储占用环形：已用 / 可用
    const usedB = Math.max(0, totalB - free);
    const diskSegs = totalB ? [
      { label: "已用", value: usedB, color: "var(--warn)" },
      { label: "可用", value: free, color: "var(--accent2)" },
    ] : [];
    renderDonut("donut-disk", "donut-disk-label", "legend-disk", diskSegs,
      totalB ? `${((usedB / totalB) * 100).toFixed(0)}%` : "—",
      (v) => fmtBytes(v));

    // 近 7 日趋势（按 created_at 计数）
    renderSpark(items);

    // 进行中任务
    renderRunning(taskList.filter((t) => ["running", "cancelling"].includes(t.status)));

    // 最近活动
    renderRecent(items.slice(0, 8));

    if (errEl) errEl.textContent = "";
  } catch (err) {
    if (errEl) { errEl.textContent = "看板数据汇总失败: " + (err && err.message ? err.message : err); errEl.classList.add("err"); }
  } finally {
    dashLoading = false;
  }
}
function setText(sel, v) { const el = $(sel); if (el) el.textContent = v; }
function renderDonut(donutId, labelId, legendId, segs, centerLabel, fmt) {
  const donut = $("#" + donutId), legend = $("#" + legendId);
  if (!donut) return;
  const sum = segs.reduce((a, s) => a + s.value, 0);
  if (sum <= 0) {
    donut.style.background = "conic-gradient(var(--panel3) 0 100%)";
    setText("#" + labelId, centerLabel);
    if (legend) legend.innerHTML = '<li><span class="dot" style="background:var(--panel3)"></span>暂无数据</li>';
    return;
  }
  let acc = 0;
  const parts = segs.map((s) => {
    const from = (acc / sum) * 100;
    acc += s.value;
    const to = (acc / sum) * 100;
    return `${s.color} ${from.toFixed(2)}% ${to.toFixed(2)}%`;
  });
  donut.style.background = `conic-gradient(${parts.join(",")})`;
  setText("#" + labelId, centerLabel);
  if (legend) legend.innerHTML = segs.map((s) =>
    `<li><span class="dot" style="background:${s.color}"></span>${escH(s.label)} <b>${
      fmt ? fmt(s.value) : s.value}</b></li>`).join("");
}
function renderSpark(items) {
  const svg = $("#spark-trend");
  const axis = $("#spark-axis");
  if (!svg) return;
  // 近 7 天（含今日）
  const days = [];
  const now = new Date();
  for (let i = 6; i >= 0; i--) {
    const d = new Date(now); d.setDate(now.getDate() - i);
    days.push({ key: d.toISOString().slice(0, 10), label: `${d.getMonth() + 1}/${d.getDate()}`, count: 0 });
  }
  items.forEach((e) => {
    const k = String(e.created_at || "").slice(0, 10);
    const hit = days.find((d) => d.key === k);
    if (hit) hit.count++;
  });
  const W = 600, H = 120, pad = 10;
  const max = Math.max(1, ...days.map((d) => d.count));
  const x = (i) => pad + (i * (W - 2 * pad)) / (days.length - 1);
  const y = (c) => H - pad - (c / max) * (H - 2 * pad);
  const pts = days.map((d, i) => `${x(i).toFixed(1)},${y(d.count).toFixed(1)}`).join(" ");
  const area = `M ${pad},${H - pad} L ${pts.split(" ").join(" L ")} L ${W - pad},${H - pad} Z`;
  svg.innerHTML =
    `<defs><linearGradient id="sparkFill" x1="0" y1="0" x2="0" y2="1">` +
    `<stop offset="0%" stop-color="var(--accent)" stop-opacity="0.35"/>` +
    `<stop offset="100%" stop-color="var(--accent)" stop-opacity="0"/></linearGradient></defs>` +
    `<polyline points="${pts}" fill="none" stroke="var(--c-mean)" stroke-width="2.5" ` +
    `stroke-linejoin="round" stroke-linecap="round"/>` +
    `<path d="${area}" fill="url(#sparkFill)" stroke="none"/>` +
    days.map((d, i) => `<circle cx="${x(i).toFixed(1)}" cy="${y(d.count).toFixed(1)}" r="3" ` +
      `fill="var(--accent)"><title>${escH(d.label)}: ${d.count} 条</title></circle>`).join("");
  if (axis) axis.innerHTML = days.map((d) => `<span>${escH(d.label)}</span>`).join("");
}
function renderRunning(list) {
  const box = $("#dash-running");
  if (!box) return;
  if (!list.length) { box.innerHTML = '<div class="hint">暂无运行中的任务</div>'; return; }
  box.innerHTML = list.slice(0, 6).map((t) => {
    const p = Number(t.progress || 0);
    const pct = p <= 1 ? Math.round(p * 100) : Math.round(p);
    return `<div class="dash-run-item"><div class="dash-run-top"><span>${escH(t.title || t.kind || "任务")}</span>` +
      `<b>${Math.max(0, Math.min(100, pct))}%</b></div>` +
      `<div class="bar"><span style="width:${Math.max(0, Math.min(100, pct))}%"></span></div>` +
      `<div class="hint tight">${escH((t.message || t.status || "").slice(0, 80))}</div></div>`;
  }).join("");
}
function renderRecent(items) {
  const box = $("#dash-recent");
  if (!box) return;
  if (!items.length) { box.innerHTML = '<div class="hint">暂无历史记录</div>'; return; }
  const statusCls = (s) => s === "done" ? "pill ok" : s === "failed" ? "pill err" : "pill";
  box.innerHTML = '<table class="dash-recent-table"><tbody>' + items.map((e) =>
    `<tr><td class="rc-date">${escH(String(e.created_at || "").slice(5, 16))}</td>` +
    `<td class="rc-title" title="${escH(e.title || "")}">${escH((e.title || e.kind || "").slice(0, 42))}</td>` +
    `<td><span class="${statusCls(e.status)}">${escH(e.status || "")}</span></td></tr>`
  ).join("") + "</tbody></table>";
}

$("#btn-dash-refresh")?.addEventListener("click", initDashboard);
document.querySelectorAll(".dash-quick [data-goto]").forEach((b) =>
  b.addEventListener("click", () => {
    const t = document.querySelector(`.tab[data-tab="${b.dataset.goto}"]`);
    if (t) t.click();
  }));

// 默认首屏为数据看板：进入页面即加载一次
if ($("#tab-dashboard")) initDashboard();

// 参数说明：注入静态参数「?」入口 + 绑定弹层关闭按钮
injectStaticDocButtons();
$("#doc-close")?.addEventListener("click", () => closeModal($("#doc-modal")));
$("#doc-ok")?.addEventListener("click", () => closeModal($("#doc-modal")));

/* ==================== 建筑提取（SAM 出几何 + 光谱出语义 → SHP） ==================== */
/* 三条设计约束，都是踩过的坑：
   1. 本页地图必须独立于「检索下载」页的 #map。Leaflet 图层实例不能同时挂在两张
      地图上（会从原地图上被摘走），且在 display:none 容器里量到的尺寸是 0，
      所以这里自建底图、切换页签时 invalidateSize。
   2. 先查分辨率再允许提交。10m/30m 影像做单体建筑是伪成果——后端会拒绝，
      但等到提交后才报错是浪费用户时间，所以选场景时就先探一次。
   3. 提取是长任务（CPU 上每块 20~60s），走任务轮询；失败时把后端 error
      原样显示，因为文案里已经写明了怎么补救。 */
let bdMap = null, bdRect = null, bdLayer = null, bdCleanup = null;
let bdBbox = null, bdSceneId = null, bdPolling = false, bdInfo = null;

function bdStatus(msg, kind) {
  const el = $("#bd-status");
  if (!el) return;
  el.classList.remove("err", "ok");
  if (kind) el.classList.add(kind);
  el.textContent = msg || "";
}

function bdInitMap() {
  if (bdMap) {
    setTimeout(() => { try { bdMap.invalidateSize(); } catch {} }, 60);
    return;
  }
  const seed = ["w-x1", "w-y1", "w-x2", "w-y2"].map((i) => $("#" + i) ? parseFloat($("#" + i).value) : NaN);
  const ok = !validateBbox(seed);
  const center = ok ? [(seed[1] + seed[3]) / 2, (seed[0] + seed[2]) / 2] : [38.26, 109.49];
  bdMap = L.map("bd-map", { zoomControl: true }).setView(center, ok ? 14 : 10);
  // 独立图层实例：复用 BASE_LAYERS 里的对象会把图层从主地图上摘走
  const sat = L.tileLayer(
    "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
    { attribution: "© ESRI World Imagery", maxZoom: 18 }).addTo(bdMap);
  const osm = L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png",
    { attribution: "© OpenStreetMap", maxZoom: 18 });
  L.control.layers({ "卫星影像 ESRI": sat, "OpenStreetMap": osm }, null,
    { position: "topright", collapsed: true }).addTo(bdMap);
  bdLayer = L.layerGroup().addTo(bdMap);
  setTimeout(() => { try { bdMap.invalidateSize(); } catch {} }, 80);
  // 页签从 display:none 切回来时容器尺寸才定下来，固定延时（60/80ms）经常抢在
  // 布局完成之前，Leaflet 会按旧尺寸渲染，表现为地图只占容器上半部分。
  // 用 ResizeObserver 跟随真实尺寸变化，是 Leaflet 官方推荐的解法。
  if (typeof ResizeObserver !== "undefined") {
    try {
      new ResizeObserver(() => { try { bdMap.invalidateSize(); } catch {} })
        .observe(bdMap.getContainer());
    } catch {}
  }
}

function bdSetBbox(b) {
  bdBbox = b;
  if (bdMap) {
    if (bdRect) bdMap.removeLayer(bdRect);
    bdRect = L.rectangle([[b[1], b[0]], [b[3], b[2]]],
      { color: "#f59e0b", weight: 2, fillOpacity: 0.06 }).addTo(bdMap);
  }
  const km = Math.round(Math.abs((b[2] - b[0]) * 111.32 *
    Math.cos(((b[1] + b[3]) / 2) * Math.PI / 180) * (b[3] - b[1]) * 110.54));
  $("#bd-bbox-text").innerHTML = `框选：${b[0].toFixed(4)}, ${b[1].toFixed(4)} → `
    + `${b[2].toFixed(4)}, ${b[3].toFixed(4)} · 约 ${escH(km)} km²`;
  $("#btn-bd-clear").disabled = false;
}

function bdClearBbox() {
  bdBbox = null;
  if (bdMap && bdRect) { bdMap.removeLayer(bdRect); bdRect = null; }
  $("#bd-bbox-text").textContent = "未选择范围；请在地图上拖框，或勾选「使用检索页 AOI 矩形」";
  $("#btn-bd-clear").disabled = true;
}

function bdDraw() {
  bdInitMap();
  if (bdCleanup) bdCleanup(true);
  bdStatus("请在地图上拖拽矩形框选范围（按 Esc 取消）");
  bdMap.dragging.disable();
  let start = null, done = false;
  function finish(cancelled) {
    if (done) return;
    done = true;
    bdMap.off("mousedown", onDown);
    document.removeEventListener("pointerup", onDocUp);
    document.removeEventListener("keydown", onKey);
    bdMap.dragging.enable();
    bdCleanup = null;
    if (cancelled) bdStatus("已取消框选");
  }
  function onDown(e) { start = e.latlng; bdMap.off("mousedown", onDown); }
  function onDocUp(e) {
    if (!start) return;
    try {
      if (bdMap.getContainer().contains(e.target)) {
        const end = bdMap.mouseEventToLatLng(e);
        const b = [Math.min(start.lng, end.lng), Math.min(start.lat, end.lat),
                   Math.max(start.lng, end.lng), Math.max(start.lat, end.lat)];
        if (b[2] - b[0] <= 0 || b[3] - b[1] <= 0) {
          bdStatus("框选面积过小，请重新拖拽", "err");
        } else {
          bdSetBbox(b);
          bdStatus("已设置提取范围");
        }
      } else {
        bdStatus("已取消框选（鼠标在地图外释放）");
      }
    } finally { finish(false); }
  }
  function onKey(e) { if (e.key === "Escape") { bdStatus("已取消框选"); finish(true); } }
  bdMap.on("mousedown", onDown);
  document.addEventListener("pointerup", onDocUp);
  document.addEventListener("keydown", onKey);
  bdCleanup = finish;
}

function bdParams() {
  const num = (id, dflt) => {
    const v = parseFloat($(id) ? $(id).value : "");
    return Number.isFinite(v) ? v : dflt;
  };
  return {
    area_min: num("#bd-area-min", 20),
    area_max: num("#bd-area-max", 20000),
    ndvi_max: num("#bd-ndvi-max", 0.30),
    bright_min: num("#bd-bright-min", 0.04),
    rect_snap: num("#bd-rect", 0.82),
    max_tiles: Math.round(num("#bd-max-tiles", 16)),
    allow_coarse: !!($("#bd-coarse") && $("#bd-coarse").checked),
  };
}

function bdEffBbox() {
  if (bdBBox) return bdBBox;
  if ($("#bd-use-aoi") && $("#bd-use-aoi").checked) {
    const b = ["w-x1", "w-y1", "w-x2", "w-y2"].map((i) => parseFloat($("#" + i).value));
    if (!validateBbox(b)) return b;
  }
  return null;
}

async function bdCheckScene() {
  if (!bdSceneId) {
    $("#bd-gsd-hint").textContent = "请先选择一景";
    return null;
  }
  try {
    const r = await apiFetch("/api/buildings/scene-info/" + encodeURIComponent(bdSceneId));
    if (!r.ok) throw new Error("查询失败");
    const info = await r.json();
    const el = $("#bd-gsd-hint");
    el.classList.remove("err");
    if (info.quality === "coarse") el.classList.add("err");
    el.textContent = info.message;
    return info;
  } catch (e) {
    $("#bd-gsd-hint").textContent = "分辨率预检失败：" + e.message;
    return null;
  }
}

function bdRenderResult(info) {
  bdInfo = info;
  const box = $("#bd-result");
  if (!info) {
    box.innerHTML = "还没有提取结果";
    $("#btn-bd-download").disabled = true;
    // 地图上的多边形也必须一起清掉：只清文字会让旧轮廓留在影像上，
    // 用户对着卫星图看会觉得「明明还有成果」，比文字残留更容易误导。
    if (bdMap && bdLayer) bdLayer.clearLayers();
    return;
  }
  const s = info.stats || {};
  const warns = (info.warnings || []).map((w) => `<div class="err">${escH(w)}</div>`).join("");
  box.innerHTML = `<div><b>${escH(s.count || 0)}</b> 个建筑多边形 · `
    + `总面积 ${escH(fmt(s.area_m2_total, 1))} m² · 均面积 ${escH(fmt(s.area_m2_mean, 1))} m²</div>`
    + `<div>地面分辨率 ${escH(info.gsd_m)} m · 质量 <b>${escH(info.quality)}</b>`
    + ` · 直角化 ${escH(s.regularized || 0)} 个 · ${escH(info.generated_at || "")}</div>`
    + warns;
  $("#btn-bd-download").disabled = false;
  // 叠加到地图
  if (bdMap && bdLayer) {
    bdLayer.clearLayers();
    const feats = info.features || [];
    if (feats.length) {
      const gj = L.geoJSON({ type: "FeatureCollection", features: feats }, {
        style: { color: "#38bdf8", weight: 1.5, fillOpacity: 0.15 },
        onEachFeature: (f, layer) => {
          const p = f.properties || {};
          layer.bindTooltip(`BID ${p.BID} · ${fmt(p.AREA_M2, 1)} m² · NDVI ${p.NDVI_MEAN ?? "-"}`,
            { sticky: true });
        },
      }).addTo(bdLayer);
      try { bdMap.fitBounds(gj.getBounds(), { padding: [20, 20] }); } catch {}
    }
  }
}

async function bdRun() {
  if (bdPolling) return;
  if (!bdSceneId) { bdStatus("请先选择一景", "err"); return; }
  const bbox = bdEffBbox();
  if (!bbox) { bdStatus("请在地图上框选范围，或勾选「使用检索页 AOI 矩形」", "err"); return; }
  const btn = $("#btn-bd-run");
  btn.disabled = true;
  bdPolling = true;
  bdStatus("提交任务…");
  try {
    const r = await apiFetch("/api/buildings/extract", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ scene_id: bdSceneId, bbox, params: bdParams() }),
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.detail || ("提交失败 HTTP " + r.status));
    const tid = data.task_id;
    let lastMsg = "";
    for (;;) {
      await new Promise((res) => setTimeout(res, 1500));
      const tr = await apiFetch("/api/tasks/" + tid);
      if (!tr.ok) { bdStatus("任务状态查询失败", "err"); break; }
      const t = await tr.json();
      if (t.message && t.message !== lastMsg) { lastMsg = t.message; }
      bdStatus(`${Math.round((t.progress || 0) * 100)}% ${t.message || ""}`);
      if (t.status === "done") {
        bdRenderResult(t.result);
        bdStatus(`完成：${(t.result?.stats?.count) || 0} 个多边形`, "ok");
        break;
      }
      if (t.status === "failed" || t.status === "interrupted") {
        bdStatus("提取失败：" + (t.error || t.status), "err");
        break;
      }
      if (t.status === "cancelling" || t.status === "cancelled") {
        bdStatus("任务已取消");
        break;
      }
    }
  } catch (e) {
    bdStatus("提取失败：" + e.message, "err");
  } finally {
    btn.disabled = false;
    bdPolling = false;
  }
}

async function initBuildings() {
  bdInitMap();
  const box = $("#bd-scenes");
  const keyword = ($("#bd-q") && $("#bd-q").value || "").trim().toLowerCase();
  try { await loadScenes(); } catch {}
  let list = visibleScenes().slice().sort((a, b) => (b.date || "").localeCompare(a.date || ""));
  if (keyword) {
    list = list.filter((s) => `${s.date || ""} ${s.source || ""} ${sceneLabel(s)}`
      .toLowerCase().includes(keyword));
  }
  if (!list.length) {
    box.innerHTML = `<span class="hint">暂无匹配场景；请先在「检索下载」页下载，或上传影像 ZIP</span>`;
  } else {
    box.innerHTML = list.map((s) => `
      <label class="scene-pick"><input type="radio" class="bd-pick" name="bd-scene"
        value="${escH(s.scene_id)}"${s.scene_id === bdSceneId ? " checked" : ""}>
        <span title="${escH(sceneLabel(s))}">${escH(s.date || "?")} · ${escH(s.source || "")}</span>
      </label>`).join("");
    $$("#bd-scenes .bd-pick").forEach((el) => el.addEventListener("change", async () => {
      bdSceneId = el.value;
      // 先清空：切景后旧成果必须立刻消失，否则会被误认为当前景的成果
      bdRenderResult(null);
      if (bdMap && bdLayer) bdLayer.clearLayers();
      await bdCheckScene();
      await bdLoadResult();
    }));
    if (!bdSceneId) {
      const first = $("#bd-scenes .bd-pick");
      if (first) { first.checked = true; bdSceneId = first.value; }
    }
  }
  await bdCheckScene();
  // 已有成果：直接回显，省得重跑一遍。
  // 新场景没有成果时由 bdLoadResult 显式清空 —— 否则上一个场景的「3 个多边形」
  // 会留在面板上，用户会把它当成当前场景的结果（下载按钮还会指向旧成果）。
  if (bdSceneId) await bdLoadResult();
}

/* 读取当前场景的既有成果并渲染；没有成果就清空面板。
   抽成独立函数是因为「切换场景」与「首次进入页面」两处都需要同一语义。 */
async function bdLoadResult() {
  if (!bdSceneId) { bdRenderResult(null); return; }
  let shown = false;
  try {
    const r = await apiFetch("/api/buildings/result/" + encodeURIComponent(bdSceneId));
    if (r.ok) {
      const d = await r.json();
      if (d.result) { bdRenderResult(d.result); shown = true; }
    }
  } catch {}
  if (!shown) bdRenderResult(null);
}

$("#btn-bd-draw")?.addEventListener("click", bdDraw);
$("#btn-bd-clear")?.addEventListener("click", bdClearBbox);
$("#btn-bd-run")?.addEventListener("click", bdRun);
$("#bd-q")?.addEventListener("input", () => { initBuildings(); });
$("#btn-bd-fit")?.addEventListener("click", () => {
  if (!bdMap) return;
  if (bdRect) { try { bdMap.fitBounds(bdRect.getBounds(), { padding: [20, 20] }); } catch {} }
});
$("#btn-bd-download")?.addEventListener("click", () => {
  if (!bdSceneId) return;
  window.location = "/api/buildings/download/" + encodeURIComponent(bdSceneId);
});

/* ---------- 高分影像导入（GF-2 PMS / 无人机正射，单文件多波段 GeoTIFF） ----------
   为什么要单独一条通道：既有「检索下载」页的上传要求一波段一文件、且靠文件名
   推断波段，而多波段 GeoTIFF 的文件名里没有波段标记，走那条路必然注册失败。
   流程刻意分两步：先探测波段 → 用户确认顺序 → 再导入。因为顺序猜错会让红蓝
   互换、NDVI 完全失真，而影像动辄上 GB，传错了重传代价太高。 */
let bdUpToken = null, bdUpProbe = null, bdUpBusy = false;

function bdUpStatus(msg, kind) {
  const el = $("#bd-up-status");
  if (!el) return;
  el.classList.remove("err", "ok");
  if (kind) el.classList.add(kind);
  el.textContent = msg || "";
}

function bdUpReset() {
  bdUpToken = null;
  bdUpProbe = null;
  const box = $("#bd-up-confirm");
  if (box) box.hidden = true;
  const info = $("#bd-up-info");
  if (info) info.textContent = "未上传。系统会拆分波段并注册为可处理场景；波段顺序需你确认后再导入。";
}

function bdUpRenderProbe(d) {
  bdUpProbe = d.probe;
  const sel = $("#bd-up-order");
  const orders = d.probe.orders || {};
  sel.innerHTML = Object.entries(orders).map(([k, label]) =>
    `<option value="${escH(k)}"${k === d.probe.suggest_order ? " selected" : ""}>${escH(label)}</option>`
  ).join("");
  const rows = (d.probe.bands || []).map((b) => {
    const flag = b.unique_2 ? " · 疑似 alpha" : "";
    return `第 ${b.index} 波段：${b.min} ~ ${b.max}（均值 ${b.mean}）${flag}`;
  });
  const gsd = d.probe.gsd_m;
  const quality = gsd == null ? "无法读取分辨率"
    : gsd <= 1 ? `${gsd.toFixed(2)} m（可做单体建筑）`
    : gsd <= 4 ? `${gsd.toFixed(2)} m（仅较大建筑可靠）`
    : `${gsd.toFixed(2)} m（不足，只能出场地范围）`;
  $("#bd-up-bands").innerHTML = `${escH(d.filename)} · ${d.probe.count} 波段 · `
    + `${d.probe.width}×${d.probe.height} · ${escH(d.probe.dtype)}<br>`
    + `地面分辨率 ${escH(quality)}<br>`
    + rows.map(escH).join("<br>");
  $("#bd-up-confirm").hidden = false;
  bdUpStatus("请确认波段顺序后点「确认导入」（共 " + d.probe.count + " 波段）");
}

async function bdUpUpload(file) {
  if (!file || bdUpBusy) return;
  bdUpBusy = true;
  bdUpReset();
  bdUpStatus("上传中…（大影像按体积可能需要数分钟）");
  try {
    const fd = new FormData();
    fd.append("file", file);
    const r = await apiFetch("/api/buildings/probe-tif", { method: "POST", body: fd });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.detail || ("上传失败 HTTP " + r.status));
    bdUpToken = data.token;
    bdUpRenderProbe(data);
    $("#bd-up-info").textContent = "已上传到临时目录。确认顺序后才会正式拆波段并注册场景。";
  } catch (e) {
    bdUpStatus("上传失败：" + e.message, "err");
  } finally {
    bdUpBusy = false;
  }
}

async function bdUpImport() {
  if (!bdUpToken || bdUpBusy) { bdUpStatus("请先上传影像", "err"); return; }
  bdUpBusy = true;
  const btn = $("#btn-bd-up-import");
  btn.disabled = true;
  bdUpStatus("拆波段并注册场景…");
  try {
    const r = await apiFetch("/api/buildings/import-tif", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        token: bdUpToken,
        band_order: $("#bd-up-order").value,
        name: ($("#bd-up-info").dataset.name || "").trim() || undefined,
      }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || ("导入失败 HTTP " + r.status));
    const warns = (d.warnings || []).join("；");
    let msg = `导入成功：场景 «${d.scene_id}»（${d.order_label}）`;
    if (warns) msg += "。注意：" + warns;
    bdUpStatus(msg, warns ? undefined : "ok");
    $("#bd-up-info").innerHTML = (d.preview_url
      ? `<a href="${escH(d.preview_url)}" target="_blank" rel="noopener">查看真彩色预览（核对颜色）</a> · `
      : "") + `波段：${escH(Object.values(d.bands).join(", "))}`;
    $("#bd-up-confirm").hidden = true;
    // 地图定位到新影像范围：否则底图仍停在别处，用户不知道影像落在哪，没法框选
    const bw = d.probe && d.probe.bounds_wgs84;
    if (bw && bdMap) {
      try {
        bdMap.fitBounds([[bw[1], bw[0]], [bw[3], bw[2]]], { padding: [24, 24] });
      } catch {}
    }
    // 新场景直接选中并做分辨率预检，省去用户再去列表里找
    bdSceneId = d.scene_id;
    bdBbox = bdBbox || null;
    await initBuildings();
  } catch (e) {
    bdUpStatus("导入失败：" + e.message, "err");
  } finally {
    btn.disabled = false;
    bdUpBusy = false;
  }
}

$("#bd-up-file")?.addEventListener("change", (e) => {
  const f = e.target.files && e.target.files[0];
  if (f) {
    const info = $("#bd-up-info");
    if (info) info.dataset.name = f.name.replace(/\.tiff?$/i, "");
    bdUpUpload(f);
  }
  e.target.value = "";   // 允许重复选同一文件（改顺序重导时要用）
});
$("#btn-bd-up-import")?.addEventListener("click", bdUpImport);

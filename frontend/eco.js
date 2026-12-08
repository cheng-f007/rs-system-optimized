/* RS-System 生态监测页（二期：六大生态系统分类与宏观生态监测）
   依赖 app.js 的全局函数：$, $$, escH, fmt, requestWithProgress,
   attachCancel, operationError, loadScenes, visibleScenes, sceneIndex,
   sceneLabel, validateBbox, markBboxValidity。 */

let ecoRules = null;
let ecoInit = false;

async function initEco() {
  await loadScenes();
  const box = $("#ec-scenes");
  const optical = visibleScenes().slice()
    .sort((a, b) => (a.date || "").localeCompare(b.date || ""));
  // 切页签会重复调用：先记住已勾选场景，重建后恢复，否则跨期分析多选被静默清空
  const checked = new Set(Array.from($$(".ec-pick:checked")).map((el) => el.value));
  if (!optical.length) {
    box.innerHTML = `<span class="hint">暂无已下载场景，请先在检索下载页下载或上传影像</span>`;
    return;
  }
  box.innerHTML = optical.map((s) => `
    <label class="scene-pick"><input type="checkbox" class="ec-pick" value="${escH(s.scene_id)}"${checked.has(s.scene_id) ? " checked" : ""}>
      <span title="${escH(sceneLabel(s))}">${escH(s.date || "?")} · ${escH(s.source)}${s.has_thermal ? " · 温度" : ""}</span>
    </label>`).join("");
  if (!ecoInit) {
    ecoInit = true;
    loadEcoRules();
  }
}

async function loadEcoRules() {
  const box = $("#ec-rules");
  try {
    const r = await apiFetch("/api/eco/rules");
    ecoRules = await readJson(r);
    const params = ecoRules.params || {};
    const rows = Object.entries(params).map(([k, v]) => {
      if (v.type !== "number") return "";
      const docKey = "eco." + k;
      const dBtn = typeof docBtn === "function"
        ? docBtn(docKey, v.label) : "";
      return `<label class="eco-rule-row"><span title="${escH(v.label)}">${escH(v.label)}</span>${dBtn}
        <input type="number" data-rule-key="${escH(k)}" value="${escH(v.default)}"
               min="${escH(v.min)}" max="${escH(v.max)}" step="${escH(v.step)}"></label>`;
    }).join("");
    box.innerHTML = `<div class="hint tight">按优先级短路判定；阈值经验值待实地标定</div>
      <div class="eco-rules-grid">${rows}</div>`;
  } catch (err) {
    box.innerHTML = `<div class="callout warn">规则加载失败：${escH(err.message || err)}</div>`;
  }
}

function ecoOverrides() {
  const out = {};
  $$("#ec-rules input[data-rule-key]").forEach((el) => {
    const v = parseFloat(el.value);
    if (isFinite(v)) out[el.dataset.ruleKey] = v;
  });
  return out;
}

$("#ec-q").addEventListener("input", () => {
  const q = $("#ec-q").value.trim().toLowerCase();
  $$("#ec-scenes .scene-pick").forEach((lb) => {
    lb.style.display = (!q || lb.textContent.toLowerCase().includes(q)) ? "" : "none";
  });
});

function ecCheckedIds() {
  return [...$$(".ec-pick:checked")].map((c) => c.value).sort((a, b) => {
    const da = sceneIndex.get(a)?.date || "", db = sceneIndex.get(b)?.date || "";
    return da.localeCompare(db);
  });
}

/* 生态页范围：检索页矩形 AOI + 上传边界（上传边界逐像元裁剪，可单独或叠加矩形） */
let ecoClipAoi = null;         // {id, name, area_km2, vertices, parts, bbox, preview}

function setEcoBoundaryState() {
  const has = !!ecoClipAoi;
  $("#btn-ec-boundary-preview").disabled = !has;
  $("#btn-ec-boundary-clear").disabled = !has;
  const el = $("#ec-boundary-info");
  el.classList.remove("err");
  if (!has) {
    el.textContent = "未选择边界文件；不勾选则按矩形/整景计算";
    return;
  }
  el.innerHTML = `已加载 <b>${escH(ecoClipAoi.name)}</b> · 面积 ${escH(ecoClipAoi.area_km2)} km²`
    + ` · ${escH(ecoClipAoi.vertices)} 个顶点`
    + (ecoClipAoi.parts > 1 ? ` · ${escH(ecoClipAoi.parts)} 个面` : "")
    + ` · ${$("#ec-boundary").checked ? "已启用" : "未启用（勾选后生效）"}`
    + ` · <span class="tmp-tag">临时边界，不保存</span>`;
}

/* 生态范围解析：返回 {bbox, clip, error}；clip 上传边界逐像元，bbox 矩形可叠加求交 */
function ecoScope(statusEl) {
  let bbox = null, clip = null;
  if ($("#ec-clip").checked) {
    const b = ["w-x1", "w-y1", "w-x2", "w-y2"].map((i) => parseFloat($("#" + i).value));
    const bad = validateBbox(b);
    if (bad) {
      $("#ec-clip").checked = false;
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
  if (!$("#ec-clip").checked && statusEl && !$("#ec-boundary").checked) markBboxValidity(false);
  if ($("#ec-boundary").checked) {
    if (!ecoClipAoi) {
      if (statusEl) {
        statusEl.textContent = "已勾选边界裁剪但尚未上传边界文件，请先上传（或取消勾选）";
        statusEl.classList.add("err");
      }
      return { bbox: null, clip: null, error: "已勾选边界裁剪但尚未上传边界文件" };
    }
    clip = { aoi_id: ecoClipAoi.id };
  }
  return { bbox, clip };
}
/* 兼容旧调用：只取 bbox */
function ecoBbox(statusEl) { return ecoScope(statusEl); }

$("#ec-boundary-file").addEventListener("change", async (e) => {
  const f = e.target.files[0];
  if (!f) return;
  const el = $("#ec-boundary-info");
  const oldAoi = ecoClipAoi;            // 暂存旧边界，成功后再释放（失败时保留）
  el.classList.remove("err");
  el.textContent = "解析边界中…";
  try {
    const aoi = await uploadClipFile(f);
    if (oldAoi) releaseAoi(oldAoi);     // 仅在成功后释放旧边界
    ecoClipAoi = aoi;
    $("#ec-boundary").checked = true;   // 上传即启用
  } catch (err) {
    // 失败：保留旧边界与错误提示，绝不调用 setState（它会清掉 .err 与错误文案）
    if (oldAoi) ecoClipAoi = oldAoi;
    el.textContent = "边界解析失败: " + (err && err.message ? err.message : err);
    el.classList.add("err");
    e.target.value = "";                // 允许重新选择同一文件
    return;
  }
  setEcoBoundaryState();
  e.target.value = "";
});

$("#ec-boundary").addEventListener("change", () => { if (ecoClipAoi) setEcoBoundaryState(); });

$("#btn-ec-boundary-clear").addEventListener("click", () => {
  releaseAoi(ecoClipAoi);
  ecoClipAoi = null;
  $("#ec-boundary").checked = false;
  setEcoBoundaryState();
});

$("#btn-ec-boundary-preview").addEventListener("click", () => showClipPreview(ecoClipAoi));

function ecoClassTableHtml(classes, colors) {
  if (!classes || !classes.length) return `<span class="hint">无有效分类像元</span>`;
  return `<table class="mini-table"><thead><tr><th>类别</th><th>色标</th><th>面积 km²</th><th>占比%</th></tr></thead><tbody>` +
    classes.map((c) => {
      const hex = colors && colors[c.code] ? safeColor(colors[c.code]) : "#888";
      return `<tr><td>${escH(c.label)}</td>
        <td><span class="eco-swatch" style="background:${hex}"></span></td>
        <td>${fmt(c.area_km2, 4)}</td><td>${fmt(c.pct, 2)}</td></tr>`;
    }).join("") + `</tbody></table>`;
}

/* 单景生态系统分类 */
$("#btn-ec-classify").addEventListener("click", async () => {
  const st = $("#ec-classify-status");
  st.classList.remove("err");
  const ids = ecCheckedIds();
  if (!ids.length) { st.textContent = "请先勾选 1 景场景"; st.classList.add("err"); return; }
  if (st.dataset.busy) return;
  st.dataset.busy = "1";
  const scope = ecoScope(st);
  if (scope.error) { delete st.dataset.busy; return; }
  const { bbox, clip } = scope;
  let active = null;
  try {
    active = requestWithProgress("/api/eco/classify", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        scene_id: ids[0], bbox, clip, overrides: ecoOverrides(),
      }),
    }, { statusEl: st, label: "正在做生态系统分类" });
    attachCancel(st, active);
    const d = await active;
    if (!d || !d.classes) throw new Error("服务端返回格式异常");
    const colors = ecoRules ? ecoRules.colors : null;
    st.textContent = `完成：${escH(ids[0].slice(0, 24))} · 有效像元 ${fmt(d.stats.valid_pct, 1)}%`;
    const img = d.class_preview ? safeUrl(d.class_preview) : "";
    $("#ec-map").innerHTML = img
      ? `<img class="eco-map-img" src="${escH(img)}" alt="生态系统分类专题图">`
      : `<span class="hint">专题图预览不可用</span>`;
    $("#ec-classes").innerHTML =
      `<div class="callout ok">有效分类面积 ${fmt(d.stats.valid_area_km2, 4)} km²（未分类 ${fmt(d.stats.invalid_pixels, 0)} 像元不计入分母）</div>` +
      ecoClassTableHtml(d.classes, colors) +
      (d.quality && d.quality.warnings || []).map((w) => `<div class="callout warn">⚠ ${escH(w)}</div>`).join("") +
      `<div class="hint tight">${escH(d.note || "")}</div>`;
  } catch (err) {
    st.textContent = operationError(err, active || {}, "生态分类失败");
    st.classList.add("err");
  } finally { delete st.dataset.busy; }
});

/* 植被长势动态折线（均值 + 距平双轴简化：同一归一化视图标注数值） */
function drawGrowthChart(records) {
  const box = $("#ec-growth-chart");
  const pts = records.filter((r) => typeof r.mean === "number");
  if (pts.length < 2) { box.innerHTML = `<span class="hint">有效期数不足，无法绘制曲线</span>`; return; }
  const W = 720, H = 300, pad = { l: 56, r: 16, t: 20, b: 46 };
  const ys = pts.map((p) => p.mean);
  let lo = Math.min(...ys), hi = Math.max(...ys);
  if (hi - lo < 1e-6) { lo -= 0.1; hi += 0.1; }
  const span = hi - lo; lo -= span * 0.12; hi += span * 0.12;
  const x = (i) => pad.l + (i * (W - pad.l - pad.r)) / (pts.length - 1);
  const y = (v) => pad.t + (1 - (v - lo) / (hi - lo)) * (H - pad.t - pad.b);
  let g = "";
  for (let k = 0; k <= 4; k++) {
    const v = lo + ((hi - lo) * k) / 4;
    g += `<line x1="${pad.l}" y1="${y(v)}" x2="${W - pad.r}" y2="${y(v)}" stroke="var(--chart-grid)"/>
          <text x="${pad.l - 8}" y="${y(v) + 4}" text-anchor="end" class="ax">${v.toFixed(2)}</text>`;
  }
  const path = pts.map((p, i) => `${i ? "L" : "M"}${x(i)},${y(p.mean)}`).join("");
  const dots = pts.map((p, i) => {
    const col = typeof p.anomaly === "number" && p.anomaly < 0 ? "var(--danger)"
      : (typeof p.anomaly === "number" && p.anomaly > 0 ? "var(--accent2)" : "var(--accent)");
    return `<circle cx="${x(i)}" cy="${y(p.mean)}" r="4" fill="${col}"/>
      <text x="${x(i)}" y="${y(p.mean) - 10}" text-anchor="middle" class="ax">${p.mean.toFixed(3)}</text>`;
  }).join("");
  const labels = pts.map((p, i) => `<text x="${x(i)}" y="${H - 12}" text-anchor="middle" class="ax">${escH((p.date || "").slice(0, 7))}</text>`).join("");
  box.innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="img">${g}<path d="${path}" fill="none" stroke="var(--accent)" stroke-width="2"/>${dots}${labels}</svg>`;
}

/* 全域植被长势动态 */
$("#btn-ec-growth").addEventListener("click", async () => {
  const st = $("#ec-growth-status");
  st.classList.remove("err");
  const ids = ecCheckedIds();
  if (!ids.length) { st.textContent = "请先勾选至少 1 景场景"; st.classList.add("err"); return; }
  if (st.dataset.busy) return;
  st.dataset.busy = "1";
  const scope = ecoScope(st);
  if (scope.error) { delete st.dataset.busy; return; }
  const { bbox, clip } = scope;
  let active = null;
  try {
    active = requestWithProgress("/api/eco/growth", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        scene_ids: ids, bbox, clip, base_idx: $("#ec-growth-idx").value,
      }),
    }, { statusEl: st, label: "正在计算植被长势动态" });
    attachCancel(st, active);
    const d = await active;
    if (!d || !d.records) throw new Error("服务端返回格式异常");
    const trend = d.summary.trend || {};
    st.textContent = `完成：${d.summary.n} 景有效` +
      (trend.direction ? ` · 趋势 ${trend.direction}${trend.significant ? "（显著）" : ""}` : "");
    drawGrowthChart(d.records);
    let html = `<table class="mini-table"><thead><tr><th>日期</th><th>指数均值</th><th>中位</th><th>区域距平</th><th>有效%</th></tr></thead><tbody>`;
    html += d.records.map((r) => `<tr><td>${escH(r.date)}</td>
      <td>${r.mean != null ? fmt(r.mean, 4) : "-"}</td>
      <td>${r.p50 != null ? fmt(r.p50, 4) : "-"}</td>
      <td>${r.anomaly != null ? (r.anomaly >= 0 ? "+" : "") + fmt(r.anomaly, 4) : "-"}</td>
      <td>${r.valid_pct != null ? fmt(r.valid_pct, 1) : "-"}</td></tr>`).join("");
    html += `</tbody></table>`;
    if (trend.tau != null) {
      html += `<div class="hint tight">Mann-Kendall：τ=${fmt(trend.tau, 3)} · p=${fmt(trend.p, 4)} · ${escH(trend.direction)}${trend.significant ? "（p&lt;0.05 显著）" : ""}</div>`;
    }
    html += `<div class="callout warn">⚠ ${escH(d.summary.note || d.note || "")}</div>`;
    $("#ec-growth-result").innerHTML = html;
  } catch (err) {
    st.textContent = operationError(err, active || {}, "长势动态分析失败");
    st.classList.add("err");
  } finally { delete st.dataset.busy; }
});

/* ============================================================
   三期 / 四期：格局演变 · 城镇 · 水域 · 退化 · 耕地
   ============================================================ */

/* 二级子面板切换（侧边栏控制区 + 结果区同步） */
$$(".eco-subtab").forEach((btn) => {
  btn.addEventListener("click", () => {
    const sub = btn.dataset.ecoSub;
    $$(".eco-subtab").forEach((b) => b.classList.toggle("active", b === btn));
    $$(".eco-sub-ctrl").forEach((el) => { el.hidden = el.dataset.ecoSub !== sub; });
    $$(".eco-sub-panel").forEach((el) => { el.hidden = el.dataset.ecoSub !== sub; });
  });
});

/* 通用跨期 POST：勾选场景 + 进度 + 错误处理 */
function ecoSeriesPost(path, body, statusEl, label) {
  statusEl.classList.remove("err");
  const ids = ecCheckedIds();
  if (ids.length < 2 && body._min2 !== false) {
    statusEl.textContent = "请勾选至少 2 景已分类场景";
    statusEl.classList.add("err");
    return null;
  }
  if (statusEl.dataset.busy) return null;
  statusEl.dataset.busy = "1";
  delete body._min2;
  body.scene_ids = ids;
  let active = null;
  const done = (async () => {
    try {
      active = requestWithProgress(path, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      }, { statusEl, label });
      attachCancel(statusEl, active);
      return await active;
    } catch (err) {
      statusEl.textContent = operationError(err, active || {}, label + "失败");
      statusEl.classList.add("err");
      return null;
    } finally { delete statusEl.dataset.busy; }
  })();
  return done;
}

/* 一致性 quality 渲染 */
function ecoQualityHtml(q) {
  if (!q) return `<span class="hint">无预检结果</span>`;
  const lv = q.level || "?";
  const badge = lv === "OK" ? "ok" : (lv === "WARN" ? "warn" : "warn");
  let html = `<div class="callout ${badge}">一致性等级：<b>${escH(lv)}</b>` +
    ` · 有效交集 ${fmt(q.overlap_pct, 1)}% · 规则版本 ${escH(q.rules_version || "-")}` +
    ` · 分辨率 ${escH((q.resolutions || []).join(" / "))} m</div>`;
  if ((q.reasons || []).length) {
    html += `<div class="callout warn"><b>BLOCK（阻止跨期）：</b><ul>` +
      q.reasons.map((r) => `<li>${escH(r)}</li>`).join("") + `</ul></div>`;
  }
  if ((q.warnings || []).length) {
    html += `<div class="callout warn"><b>WARN（注意）：</b><ul>` +
      q.warnings.map((r) => `<li>${escH(r)}</li>`).join("") + `</ul></div>`;
  }
  if ((q.missing || []).length) {
    html += `<div class="hint">未就绪（请先单景分类）：${escH(q.missing.join(", "))}</div>`;
  }
  return html;
}

/* btn: 跨期预检 */
$("#btn-ec-quality").addEventListener("click", async () => {
  const st = $("#ec-quality-status");
  st.classList.remove("err");
  const ids = ecCheckedIds();
  if (ids.length < 2) { st.textContent = "请勾选至少 2 景场景"; st.classList.add("err"); return; }
  if (st.dataset.busy) return;
  st.dataset.busy = "1";
  let active = null;
  try {
    const url = "/api/eco/stack/quality?scene_ids=" + encodeURIComponent(ids.join(","));
    active = requestWithProgress(url, {}, { statusEl: st, label: "正在预检跨期一致性" });
    const d = await active;
    $("#ec-quality-result").innerHTML = ecoQualityHtml(d.quality) +
      `<div class="hint tight">就绪场景 ${d.n_scenes} 景</div>`;
    st.textContent = d.ok ? "预检通过（可跨期分析）" : "预检未通过（详见结果）";
    if (!d.ok) st.classList.add("err");
  } catch (err) {
    st.textContent = operationError(err, active || {}, "预检失败");
    st.classList.add("err");
  } finally { delete st.dataset.busy; }
});

/* 通用 SVG 折线（跨期指标） */
function ecoLineChart(box, labels, values, title) {
  const pts = values.filter((v) => typeof v === "number" && isFinite(v));
  if (pts.length < 2) { box.innerHTML = `<span class="hint">有效期数不足，无法绘图</span>`; return; }
  const W = 720, H = 260, pad = { l: 54, r: 16, t: 24, b: 44 };
  let lo = Math.min(...pts), hi = Math.max(...pts);
  if (hi - lo < 1e-6) { lo -= 0.5; hi += 0.5; }
  const span = hi - lo; lo -= span * 0.12; hi += span * 0.12;
  const x = (i) => pad.l + (i * (W - pad.l - pad.r)) / Math.max(values.length - 1, 1);
  const y = (v) => pad.t + (1 - (v - lo) / (hi - lo)) * (H - pad.t - pad.b);
  let g = "";
  for (let k = 0; k <= 4; k++) {
    const v = lo + ((hi - lo) * k) / 4;
    g += `<line x1="${pad.l}" y1="${y(v)}" x2="${W - pad.r}" y2="${y(v)}" stroke="var(--chart-grid)"/>` +
      `<text x="${pad.l - 8}" y="${y(v) + 4}" text-anchor="end" class="ax">${v.toFixed(2)}</text>`;
  }
  const valid = values.map((v, i) => ({ v, i })).filter((p) => typeof p.v === "number" && isFinite(p.v));
  const path = valid.map((p, k) => `${k ? "L" : "M"}${x(p.i)},${y(p.v)}`).join("");
  const dots = valid.map((p) => `<circle cx="${x(p.i)}" cy="${y(p.v)}" r="4" fill="var(--accent)"/>` +
    `<text x="${x(p.i)}" y="${y(p.v) - 9}" text-anchor="middle" class="ax">${p.v.toFixed(2)}</text>`).join("");
  const labs = labels.map((lb, i) => `<text x="${x(i)}" y="${H - 10}" text-anchor="middle" class="ax">${escH(lb)}</text>`).join("");
  box.innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="img">${g}` +
    `<text x="${pad.l}" y="14" class="ax">${escH(title)}</text>` +
    `<path d="${path}" fill="none" stroke="var(--accent)" stroke-width="2"/>${dots}${labs}</svg>`;
}

/* 转移矩阵热力图（SVG） */
function ecoMatrixSvg(matrix, labels, maxN = 7) {
  const codeNames = ["无效", "森林", "灌丛", "草地", "水体", "农田", "城镇"];
  const M = matrix.slice(0, maxN).map((row) => row.slice(0, maxN));
  let mx = 0; M.forEach((r) => r.forEach((v) => { if (v > mx) mx = v; }));
  if (!mx) return `<span class="hint">无转移</span>`;
  const cell = 46, pad = 92, W = pad + maxN * cell + 12, H = pad + maxN * cell + 12;
  let s = `<svg viewBox="0 0 ${W} ${H}" role="img">`;
  for (let j = 0; j < maxN; j++) s += `<text x="${pad + j * cell + cell / 2}" y="${pad - 8}" text-anchor="middle" class="ax">${escH(codeNames[j])}</text>`;
  for (let i = 0; i < maxN; i++) {
    s += `<text x="${pad - 8}" y="${pad + i * cell + cell / 2 + 4}" text-anchor="end" class="ax">${escH(codeNames[i])}</text>`;
    for (let j = 0; j < maxN; j++) {
      const v = M[i][j];
      const a = mx ? Math.max(0.05, v / mx) : 0.05;
      const col = i === j ? `rgba(100,120,140,${(0.15 + a * 0.5).toFixed(2)})` : `rgba(239,83,80,${a.toFixed(2)})`;
      s += `<rect x="${pad + j * cell}" y="${pad + i * cell}" width="${cell - 2}" height="${cell - 2}" fill="${col}" rx="3"/>`;
      if (v > 0) s += `<text x="${pad + j * cell + cell / 2 - 1}" y="${pad + i * cell + cell / 2 + 4}" text-anchor="middle" class="ax">${v}</text>`;
    }
  }
  return s + `</svg>`;
}

/* btn: 格局演变 */
$("#btn-ec-transition").addEventListener("click", async () => {
  const st = $("#ec-transition-status");
  const d = await ecoSeriesPost("/api/eco/transition", {
    connectivity: parseInt($("#ec-trans-conn").value, 10), strict: true,
  }, st, "正在计算格局演变");
  if (!d) return;
  st.textContent = `完成：${d.summary.periods} 期 · 一致性 ${d.summary.consistency}`;
  const ms = d.metrics || [];
  ecoLineChart($("#ec-transition-chart"), ms.map((m) => m.np != null ? "P" + (ms.indexOf(m) + 1) : "?"),
    ms.map((m) => m.shdi), "SHDI 多样性指数演变");
  let html = `<div class="callout ok">首→末期格局变化：NP ${fmt(d.delta.np, 0)} · PD ${fmt(d.delta.pd, 2)} · ED ${fmt(d.delta.ed, 2)} · SHDI ${fmt(d.delta.shdi, 3)}</div>`;
  html += `<table class="mini-table"><thead><tr><th>期次</th><th>日期</th><th>NP</th><th>PD</th><th>LPI%</th><th>ED</th><th>SPLIT</th><th>AI</th><th>SHDI</th></tr></thead><tbody>`;
  html += ms.map((m, i) => `<tr><td>P${i + 1}</td><td>${escH((d.summary.dates || [])[i] || "-")}</td>` +
    `<td>${m.np}</td><td>${fmt(m.pd, 2)}</td><td>${fmt(m.lpi, 2)}</td><td>${fmt(m.ed, 2)}</td>` +
    `<td>${fmt(m.split, 2)}</td><td>${fmt(m.ai, 1)}</td><td>${fmt(m.shdi, 3)}</td></tr>`).join("");
  html += `</tbody></table>`;
  html += `<h4 class="tight">6×6 土地利用转移矩阵（像元数，行=初期 / 列=末期）</h4>`;
  html += `<div class="chart-box">${ecoMatrixSvg(d.transition.matrix)}</div>`;
  const top = d.transition.top || [];
  if (top.length) {
    html += `<table class="mini-table"><thead><tr><th>转移方向</th><th>面积 km²</th></tr></thead><tbody>` +
      top.map((t) => `<tr><td>${escH(t.from)} → ${escH(t.to)}</td><td>${fmt(t.area_km2, 4)}</td></tr>`).join("") +
      `</tbody></table>`;
  }
  // 边界变迁
  const bd = d.boundary || {};
  const bdRows = Object.entries(bd).filter(([, v]) => v && v.area_a_km2 != null);
  if (bdRows.length) {
    html += `<h4 class="tight">生态边界变迁</h4><table class="mini-table"><thead><tr><th>类别</th><th>扩张 km²</th><th>收缩 km²</th><th>边界位移中位 km</th></tr></thead><tbody>` +
      bdRows.map(([k, v]) => `<tr><td>${escH(k)}</td><td>${fmt(v.gain_km2, 4)}</td><td>${fmt(v.loss_km2, 4)}</td><td>${v.disp_median_km != null ? fmt(v.disp_median_km, 4) : "-"}</td></tr>`).join("") +
      `</tbody></table>`;
  }
  html += (d.quality.warnings || []).map((w) => `<div class="callout warn">⚠ ${escH(w)}</div>`).join("");
  html += `<div class="hint tight">${escH(d.note || "")} · <a href="${safeUrl(d.csv_url)}" download>下载 CSV</a></div>`;
  $("#ec-transition-result").innerHTML = html;
});

/* btn: 城镇扩张 */
$("#btn-ec-urban").addEventListener("click", async () => {
  const st = $("#ec-urban-status");
  const d = await ecoSeriesPost("/api/eco/urban", {
    strict: true, with_green: $("#ec-urban-green").checked,
  }, st, "正在计算城镇扩张");
  if (!d) return;
  const s = d.summary;
  st.textContent = `完成：${s.periods} 期 · 城镇 ${fmt(s.area_a_km2, 4)}→${fmt(s.area_b_km2, 4)} km²`;
  let html = `<div class="callout ok">净变化 ${fmt(s.net_km2, 4)} km² · 扩张 ${fmt(s.gain_km2, 4)} · 收缩 ${fmt(s.loss_km2, 4)} · 稳定 ${fmt(s.stable_km2, 4)} km²` +
    (s.ueii_pct_per_year != null ? ` · 年扩张强度 ${fmt(s.ueii_pct_per_year, 2)}%/年` : "") + `</div>`;
  if (s.centroid_shift) html += `<div class="hint">重心迁移 ${fmt(s.centroid_shift.distance_km, 4)} km，方位角 ${fmt(s.centroid_shift.bearing, 1)}°</div>`;
  html += `<table class="mini-table"><thead><tr><th>形态指标</th><th>初期</th><th>末期</th></tr></thead><tbody>`;
  const fa = d.form.a, fb = d.form.b;
  [["斑块数 NP", "np"], ["紧凑度", "compactness"], ["形状指数", "shape_index"], ["分形维数", "fractal_dim"]].forEach(([lb, k]) => {
    html += `<tr><td>${lb}</td><td>${fa[k] != null ? fmt(fa[k], 3) : "-"}</td><td>${fb[k] != null ? fmt(fb[k], 3) : "-"}</td></tr>`;
  });
  html += `</tbody></table>`;
  if (d.green) {
    html += `<div class="callout ok">城镇绿化覆盖 UGC ${fmt(d.green.ugc_pct, 2)}%（城镇绿量像元 / 城镇像元）</div>`;
  }
  html += (d.quality.warnings || []).map((w) => `<div class="callout warn">⚠ ${escH(w)}</div>`).join("");
  $("#ec-urban-result").innerHTML = html;
});

/* btn: 水域动态 */
$("#btn-ec-water").addEventListener("click", async () => {
  const st = $("#ec-water-status");
  const d = await ecoSeriesPost("/api/eco/water", { strict: true }, st, "正在计算水域动态");
  if (!d) return;
  const s = d.summary;
  st.textContent = `完成：${s.periods} 期 · 面积变化 ${s.area_change.delta_pct != null ? fmt(s.area_change.delta_pct, 2) + "%" : "-"}`;
  ecoLineChart($("#ec-water-chart"), (d.records || []).map((r) => (r.date || "").slice(0, 7)),
    (d.records || []).map((r) => r.area_km2), "水域面积 km²");
  const f = s.frequency;
  let html = `<div class="callout ok">面积趋势：${escH(s.area_change.direction)}（首末期 ${fmt(s.area_change.delta_pct, 2)}%）` +
    (s.trend && s.trend.direction ? ` · Mann-Kendall ${escH(s.trend.direction)}` : "") + `</div>`;
  html += `<div class="hint">频次法：永久水体 ${fmt(f.permanent_km2, 4)} km² · 季节水体 ${fmt(f.seasonal_km2, 4)} km²（永久阈值 ${f.permanent_th}）</div>`;
  html += `<table class="mini-table"><thead><tr><th>日期</th><th>水域面积 km²</th><th>斑块数</th><th>连通性</th><th>岸线 km</th></tr></thead><tbody>`;
  html += (d.records || []).map((r) => `<tr><td>${escH(r.date)}</td><td>${fmt(r.area_km2, 4)}</td>` +
    `<td>${r.pattern ? r.pattern.n : "-"}</td><td>${r.pattern && r.pattern.connectivity != null ? fmt(r.pattern.connectivity, 3) : "-"}</td>` +
    `<td>${r.pattern ? fmt(r.pattern.shoreline_km, 2) : "-"}</td></tr>`).join("");
  html += `</tbody></table>`;
  html += (d.quality.warnings || []).map((w) => `<div class="callout warn">⚠ ${escH(w)}</div>`).join("");
  html += `<div class="hint tight">${escH(d.note || "")} · <a href="${safeUrl(d.csv_url)}" download>下载 CSV</a></div>`;
  $("#ec-water-result").innerHTML = html;
});

/* btn: 退化评估（单景） */
$("#btn-ec-degradation").addEventListener("click", async () => {
  const st = $("#ec-degradation-status");
  st.classList.remove("err");
  const ids = ecCheckedIds();
  if (!ids.length) { st.textContent = "请勾选 1 景场景"; st.classList.add("err"); return; }
  if (st.dataset.busy) return;
  st.dataset.busy = "1";
  const inds = [];
  if ($("#ec-deg-sand").checked) inds.push("sand");
  if ($("#ec-deg-salt").checked) inds.push("salt");
  if ($("#ec-deg-erosion").checked) inds.push("erosion");
  if (!inds.length) { st.textContent = "请至少选择 1 个指标"; st.classList.add("err"); delete st.dataset.busy; return; }
  const scope = ecoScope(st);
  if (scope.error) { delete st.dataset.busy; return; }
  const { bbox, clip } = scope;
  let active = null;
  try {
    active = requestWithProgress("/api/eco/degradation", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ scene_id: ids[0], indicators: inds, bbox, clip, use_eco_mask: $("#ec-deg-mask").checked }),
    }, { statusEl: st, label: "正在评估退化风险" });
    attachCancel(st, active);
    const d = await active;
    st.textContent = `完成：${escH(ids[0].slice(0, 20))} · ${d.sensor_mode} 传感器`;
    let html = `<div class="callout warn">⚠ 均为表观/风险代理，非实测非反演；阈值经验值待实地标定。传感器模式：${escH(d.sensor_mode)}</div>`;
    for (const [name, v] of Object.entries(d.indicators)) {
      const label = ({ sand: "沙化", salt: "盐渍化", erosion: "侵蚀" })[name] || name;
      html += `<h4 class="tight">${escH(label)}风险分级</h4>`;
      html += ecoClassTableHtml(v.classes, null);
      html += `<div class="hint tight">${escH(v.boundary.statement)} · ${escH(v.boundary.limitation)}</div>`;
      if (v.csv_url) html += `<div class="hint tight"><a href="${safeUrl(v.csv_url)}" download>下载分级 CSV</a></div>`;
    }
    if ((d.missing || []).length) {
      html += `<div class="callout warn">未完成指标：${d.missing.map((m) => escH(m.indicator) + "(" + escH(m.reason) + ")").join("、")}</div>`;
    }
    $("#ec-degradation-result").innerHTML = html;
  } catch (err) {
    st.textContent = operationError(err, active || {}, "退化评估失败");
    st.classList.add("err");
  } finally { delete st.dataset.busy; }
});

/* btn: 耕地变化 */
$("#btn-ec-farmland").addEventListener("click", async () => {
  const st = $("#ec-farmland-status");
  const d = await ecoSeriesPost("/api/eco/farmland", { strict: $("#ec-farm-strict").checked }, st, "正在计算耕地变化");
  if (!d) return;
  if (d.summary.rejected) {
    st.textContent = "已拒绝出数（季相不一致）";
    $("#ec-farmland-result").innerHTML = ecoQualityHtml(d.quality);
    return;
  }
  const t = d.transitions;
  st.textContent = `完成：${d.summary.periods} 期 · 净变化 ${fmt(t.net_km2, 4)} km²`;
  let html = `<div class="callout ok">稳定 ${fmt(t.stable_km2, 4)} · 转入 ${fmt(t.gain_km2, 4)} · 转出 ${fmt(t.loss_km2, 4)} · 净变化 ${fmt(t.net_km2, 4)} km²` +
    (t.k_net_pct_per_year != null ? ` · 年净动态度 ${fmt(t.k_net_pct_per_year, 2)}%` : "") + `</div>`;
  html += `<table class="mini-table"><thead><tr><th>变化方向</th><th>面积 km²</th></tr></thead><tbody>` +
    [["退耕还林（耕地→森林）", t.afforest_km2], ["耕地→草地", t.grass_km2],
     ["建设占用（耕地→城镇）", t.urban_occupy_km2], ["开垦（森林→耕地）", t.from_forest_km2]]
      .map(([lb, v]) => `<tr><td>${lb}</td><td>${fmt(v, 4)}</td></tr>`).join("") + `</tbody></table>`;
  html += (d.quality.warnings || []).map((w) => `<div class="callout warn">⚠ ${escH(w)}</div>`).join("");
  html += `<div class="hint tight">${escH(d.note || "")} · <a href="${safeUrl(d.csv_url)}" download>下载 CSV</a></div>`;
  $("#ec-farmland-result").innerHTML = html;
});

/* btn: 碎片化 */
$("#btn-ec-fragmentation").addEventListener("click", async () => {
  const st = $("#ec-fragmentation-status");
  const d = await ecoSeriesPost("/api/eco/fragmentation", {
    connectivity: parseInt($("#ec-frag-conn").value, 10), strict: true,
  }, st, "正在计算碎片化");
  if (!d) return;
  const fi = d.index.FI || [];
  st.textContent = `完成：${d.periods.length} 期 · FI ${fi.map((v) => fmt(v, 2)).join(" → ")}`;
  ecoLineChart($("#ec-fragmentation-chart"), d.periods.map((_, i) => "P" + (i + 1)), fi, "FI 碎片化综合指数（首期=1）");
  let html = `<table class="mini-table"><thead><tr><th>期次</th><th>NP</th><th>平均斑块 km²</th><th>PD</th><th>ED</th><th>DIV</th><th>AI</th><th>LSI</th><th>FI</th></tr></thead><tbody>`;
  html += d.periods.map((p, i) => `<tr><td>P${i + 1}</td><td>${p.np}</td><td>${p.mpa_km2 != null ? fmt(p.mpa_km2, 4) : "-"}</td>` +
    `<td>${p.pd != null ? fmt(p.pd, 2) : "-"}</td><td>${p.ed != null ? fmt(p.ed, 2) : "-"}</td>` +
    `<td>${fmt(p.div, 3)}</td><td>${p.ai != null ? fmt(p.ai, 1) : "-"}</td><td>${p.lsi != null ? fmt(p.lsi, 2) : "-"}</td>` +
    `<td>${fi[i] != null ? fmt(fi[i], 3) : "-"}</td></tr>`).join("");
  html += `</tbody></table><div class="hint tight">${escH(d.note || "")} · <a href="${safeUrl(d.csv_url)}" download>下载 CSV</a></div>`;
  $("#ec-fragmentation-result").innerHTML = html;
});

/* ==================== 五期：机器学习分类 ==================== */
function mlAccTable(acc, title) {
  if (!acc) return `<span class="hint">无精度数据</span>`;
  const matrix = acc.matrix || [];
  const per = acc.per_class || [];
  let html = `<div class="eco-rules-grid" style="grid-template-columns:repeat(auto-fit,minmax(110px,1fr))">
    <div class="callout ok">OA <b>${fmt(acc.OA, 4)}</b></div>
    <div class="callout">Kappa <b>${fmt(acc.Kappa, 4)}</b></div>
    <div class="callout">mF1 <b>${fmt(acc.mF1, 4)}</b></div>
    <div class="callout">AWA <b>${fmt(acc.AWA, 4)}</b></div></div>`;
  html += `<table class="mini-table"><thead><tr><th>类别</th><th>support</th><th>PA(召回)</th><th>UA(查准)</th><th>F1</th></tr></thead><tbody>`;
  html += per.map((p) => `<tr><td>${escH(p.name)}</td><td>${p.support}</td>` +
    `<td>${fmt(p.PA, 3)}</td><td>${fmt(p.UA, 3)}</td><td>${fmt(p.F1, 3)}</td></tr>`).join("");
  html += `</tbody></table>`;
  if (matrix.length) {
    html += `<div class="hint tight">混淆矩阵（行=参考，列=预测）：<pre style="font-size:11px;overflow:auto">` +
      escH(matrix.map((row) => row.map((v) => String(v).padStart(4)).join(" ")).join("\n")) + `</pre></div>`;
  }
  return html;
}

/* 轻量轮询异步任务（训练），独立于全局任务面板 */
function waitMlTask(taskId, statusEl, label) {
  return new Promise((resolve, reject) => {
    let stopped = false;
    let timer = null;
    const finish = (fn, val) => { if (stopped) return; stopped = true; clearTimeout(timer); fn(val); };
    // 硬超时：即使后端挂起、poll 永远拿不到响应，也在 10 分钟后强制结束
    timer = setTimeout(() => {
      finish(reject, new Error("训练超时（10 分钟，后端无响应）"));
      statusEl.classList.add("err");
      statusEl.textContent = label + "超时：后端长时间无响应";
    }, 600000);
    const poll = async () => {
      if (stopped) return;
      try {
        const r = await apiFetch("/api/tasks/" + encodeURIComponent(taskId));
        if (!r.ok) throw new Error("任务状态查询失败 HTTP " + r.status);
        const t = await readJson(r);
        if (t.status === "done") { finish(resolve, t.result); statusEl.textContent = label + "完成"; return; }
        if (t.status === "failed" || t.status === "cancelled") {
          statusEl.classList.add("err");
          finish(reject, new Error(t.error || "已取消"));
          statusEl.textContent = label + "失败：" + (t.error || "已取消"); return;
        }
        statusEl.textContent = `${label}… ${Math.round((t.progress || 0) * 100)}% ${t.message || ""}`;
        setTimeout(poll, 800);
      } catch (e) { if (!stopped) { finish(reject, e); } }
    };
    poll();
  });
}

async function loadMlStatus() {
  const box = $("#ec-ml-status");
  try {
    const r = await apiFetch("/api/eco/ml/status");
    const d = await readJson(r);
    if (!d.available) {
      box.innerHTML = `<div class="callout warn">${escH(d.reason || "ML 不可用")}</div>`;
      return;
    }
    box.innerHTML = `<div class="callout ok">LightGBM ${escH(d.lightgbm_version || "")} 就绪</div>
      <div class="hint tight">激活模型：<b>${escH(d.active_model || "无（请先训练）")}</b> · 模型数 ${d.model_count} · 特征 ${d.feature_order.length} 维</div>`;
  } catch (err) {
    box.innerHTML = `<div class="callout warn">状态加载失败：${escH(err.message || err)}</div>`;
  }
}

async function loadMlModels() {
  const box = $("#ec-ml-models");
  try {
    const r = await apiFetch("/api/eco/ml/models");
    const d = await readJson(r);
    if (!d.models.length) { box.innerHTML = `<span class="hint">暂无模型，请先训练</span>`; return; }
    const active = d.active;
    box.innerHTML = d.models.map((m) => {
      const a = m.accuracy || {};
      const tag = m.version === active ? `<span class="eco-swatch" style="background:#2E7D32;display:inline-block"></span> 已激活 ` : "";
      return `<div class="eco-rule-row">${tag}<b>${escH(m.version)}</b> · ${escH(m.created || "")} · 样本 ${m.n_samples || 0} · OA ${fmt(a.OA, 3)}</div>`;
    }).join("");
  } catch (err) {
    box.innerHTML = `<div class="callout warn">模型列表加载失败：${escH(err.message || err)}</div>`;
  }
}

/* 切换来源显隐标签路径 */
$("#ec-ml-source").addEventListener("change", () => {
  $("#ec-ml-label-wrap").hidden = $("#ec-ml-source").value !== "local";
});

/* 训练 */
$("#btn-ec-ml-train").addEventListener("click", async () => {
  const st = $("#ec-ml-train-status");
  st.classList.remove("err");
  if (st.dataset.busy) return;
  const ids = ecCheckedIds();
  if (!ids.length) { st.textContent = "请勾选至少 1 景场景作训练样本"; st.classList.add("err"); return; }
  const source = $("#ec-ml-source").value;
  const body = {
    scene_ids: ids, source,
    num_boost_round: parseInt($("#ec-ml-rounds").value, 10) || 300,
    min_conf: parseFloat($("#ec-ml-minconf").value) || 0.7,
    max_per_class: 20000,
  };
  if (source === "local") body.label_path = $("#ec-ml-label-path").value.trim() || null;
  st.dataset.busy = "1";
  try {
    const r = await apiFetch("/api/eco/ml/train", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    const d = await readJson(r);
    if (!r.ok) throw new Error(d.detail || "训练提交失败");
    st.textContent = "训练任务已提交…";
    const result = await waitMlTask(d.task_id, st, "模型训练");
    if (result) {
      $("#ec-ml-train-result").innerHTML =
        `<div class="callout ok">模型 <b>${escH(result.version || "")}</b> 已训练并保存</div>` +
        mlAccTable(result.accuracy, "验证集精度") +
        `<div class="hint tight">${escH(result.note || "")}</div>`;
      loadMlModels(); loadMlStatus();
    }
  } catch (err) {
    st.textContent = operationError(err, {}, "训练失败");
    st.classList.add("err");
  } finally { delete st.dataset.busy; }
});

/* 刷新模型列表 */
$("#btn-ec-ml-refresh").addEventListener("click", () => { loadMlModels(); loadMlStatus(); });

/* 激活版本 */
$("#btn-ec-ml-activate").addEventListener("click", async () => {
  const st = $("#ec-ml-activate-status");
  st.classList.remove("err");
  const version = $("#ec-ml-version").value.trim();
  if (!version) { st.textContent = "请填写要激活的版本号"; st.classList.add("err"); return; }
  try {
    const r = await apiFetch("/api/eco/ml/activate", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ version }),
    });
    const d = await readJson(r);
    if (!r.ok) throw new Error(d.detail || "激活失败");
    st.textContent = "已激活：" + d.version;
    loadMlModels(); loadMlStatus();
  } catch (err) {
    st.textContent = operationError(err, {}, "激活失败");
    st.classList.add("err");
  }
});

/* ML 分类（对勾选首景） */
$("#btn-ec-ml-predict").addEventListener("click", async () => {
  const st = $("#ec-ml-predict-status");
  st.classList.remove("err");
  const ids = ecCheckedIds();
  if (!ids.length) { st.textContent = "请勾选至少 1 景场景"; st.classList.add("err"); return; }
  const scope = ecoScope(st);
  if (scope.error) { delete st.dataset.busy; return; }
  const version = $("#ec-ml-version").value.trim() || null;
  let active = null;
  try {
    active = requestWithProgress("/api/eco/ml/predict", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ scene_id: ids[0], version, bbox: scope.bbox, clip: scope.clip }),
    }, { statusEl: st, label: "ML 分类推理中" });
    const d = await active;
    $("#ec-ml-result").innerHTML =
      `<div class="callout ok">ML 分类完成 · 模型 ${escH(d.stats ? (d.note || "") : "")}</div>` +
      ecoClassTableHtml(d.classes, null) +
      `<div class="hint tight">结果写入独立目录 ECO_ML/，未覆盖决策树结果</div>`;
    st.textContent = "ML 分类完成（" + (d.stats?.valid_pct ?? "-") + "% 有效）";
  } catch (err) {
    st.textContent = operationError(err, active || {}, "ML 分类失败");
    st.classList.add("err");
  }
});

/* 与决策树对比 */
$("#btn-ec-ml-compare").addEventListener("click", async () => {
  const st = $("#ec-ml-predict-status");
  st.classList.remove("err");
  const ids = ecCheckedIds();
  if (!ids.length) { st.textContent = "请勾选场景"; st.classList.add("err"); return; }
  const version = $("#ec-ml-version").value.trim() || null;
  let active = null;
  try {
    active = requestWithProgress("/api/eco/ml/compare", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ scene_id: ids[0], version }),
    }, { statusEl: st, label: "对比计算中" });
    const d = await active;
    let html = `<div class="callout ok">参与对比像元 ${d.agree_pixels} · 一致性 OA ${fmt(d.accuracy?.OA, 4)} · Kappa ${fmt(d.accuracy?.Kappa, 4)}</div>`;
    html += `<table class="mini-table"><thead><tr><th>类别</th><th>决策树 km²</th><th>ML km²</th><th>差值 km²</th></tr></thead><tbody>`;
    html += (d.area || []).map((a) => `<tr><td>${escH(a.label)}</td><td>${fmt(a.tree_km2, 3)}</td>` +
      `<td>${fmt(a.ml_km2, 3)}</td><td>${fmt(a.delta_km2, 3)}</td></tr>`).join("");
    html += `</tbody></table><div class="hint tight">${escH(d.note || "")}</div>`;
    $("#ec-ml-compare-result").innerHTML = html;
    st.textContent = "对比完成";
  } catch (err) {
    st.textContent = operationError(err, active || {}, "对比失败");
    st.classList.add("err");
  }
});

/* 首次进入生态页时加载 ML 状态（延迟到子面板切换时刷新） */
$$(".eco-subtab").forEach((btn) => {
  if (btn.dataset.ecoSub === "ml") {
    btn.addEventListener("click", () => { loadMlStatus(); loadMlModels(); });
  }
});
